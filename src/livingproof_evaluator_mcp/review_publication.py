# SPDX-License-Identifier: Apache-2.0
"""Build immutable review snapshots from authenticated GitHub Actions artifacts."""

import argparse
import json
import os
import re
import shutil
import subprocess
from hashlib import file_digest, sha256
from pathlib import Path
from zipfile import ZipFile

from livingproof_results import RunSnapshot, select_latest_snapshot, verify_run

from livingproof_evaluator_mcp.review_report import build
from livingproof_evaluator_mcp.submit_review import validated_review

RECEIVER = ".github/workflows/submit-review.yml"
ORIGINAL = ".github/workflows/verify-and-report.yml"
SITE = "livingproof-report-site-"
RESULTS = "livingproof-results-"
REPORT_LAYOUTS = ("per-run", "shared")


def gh(*args):
    return subprocess.check_output(["gh", *args], text=True)


class Store:
    def __init__(self, repo, *, default_branch=None):
        self.repo = repo
        self.runs = {}
        self._default_branch = default_branch

    def default_branch(self):
        if self._default_branch is None:
            info = json.loads(gh("api", f"repos/{self.repo}"))
            branch = info.get("default_branch")
            if not isinstance(branch, str) or not branch:
                raise ValueError(f"Could not determine default branch for {self.repo}.")
            self._default_branch = branch
        return self._default_branch

    def trusted(self, run_id, workflow):
        if run_id not in self.runs:
            self.runs[run_id] = json.loads(gh("api", f"repos/{self.repo}/actions/runs/{run_id}"))
        run = self.runs[run_id]
        branch = self._default_branch or (run.get("repository") or {}).get("default_branch")
        if not isinstance(branch, str) or not branch:
            branch = self.default_branch()
        allowed_events = (
            ("workflow_dispatch",) if workflow == RECEIVER else ("push", "workflow_dispatch")
        )
        return (
            run["path"] == workflow
            and run["event"] in allowed_events
            and run["head_branch"] == branch
            and (run.get("head_repository") or {}).get("full_name", "").casefold()
            == self.repo.casefold()
            and run.get("status") == "completed"
            and run["conclusion"] == "success"
        )

    def artifacts(self, name=None):
        endpoint = f"repos/{self.repo}/actions/artifacts?per_page=100"
        if name:
            endpoint += f"&name={name}"
        for page in json.loads(gh("api", endpoint, "--paginate", "--slurp")):
            yield from page["artifacts"]

    def fetch_zip(self, artifact) -> bytes:
        """Download raw zip bytes for one exact numeric artifact ID."""
        raw_id = artifact["id"]
        if isinstance(raw_id, bool) or not isinstance(raw_id, int) or raw_id < 1:
            raise ValueError("Invalid artifact download ID.")
        return subprocess.check_output(
            ["gh", "api", f"repos/{self.repo}/actions/artifacts/{raw_id}/zip"]
        )

    def fetch(self, artifact, target):
        # Exact numeric ID; never resolve an archive from its display name alone.
        number = int(artifact["id"])
        if number < 1 or target.exists():
            raise ValueError("Invalid or duplicate artifact download.")
        target.mkdir(parents=True)
        archive = target.parent / f"{number}.zip"
        with archive.open("xb") as handle:
            subprocess.run(
                ["gh", "api", f"repos/{self.repo}/actions/artifacts/{number}/zip"],
                stdout=handle,
                check=True,
            )
        try:
            if expected := artifact.get("digest"):
                with archive.open("rb") as handle:
                    actual = "sha256:" + file_digest(handle, "sha256").hexdigest()
                if actual != expected:
                    raise ValueError("Downloaded artifact does not match its GitHub digest.")
            with ZipFile(archive) as payload:
                names = payload.namelist()
                for info in payload.infolist():
                    relative = info.filename.rstrip("/")
                    if (
                        not relative
                        or "\\" in relative
                        or ":" in relative
                        or any(p in {"", ".", ".."} for p in relative.split("/"))
                        or (info.external_attr >> 16) & 0o170000 == 0o120000
                    ):
                        raise ValueError("Unsafe results archive member.")
                if len(names) != len(set(names)):
                    raise ValueError("Duplicate results archive member.")
                payload.extractall(target)
        finally:
            archive.unlink()


def snapshot(run_folder):
    run = verify_run(run_folder)
    digest = sha256((run_folder / "run.json").read_bytes()).hexdigest()
    return RunSnapshot.from_manifest(run.manifest, manifest_sha256=digest)


def candidates(store, run_id, artifacts, *, original_workflow=ORIGINAL, site_prefix=SITE):
    pattern = re.compile(rf"{RESULTS}{re.escape(run_id)}-r([1-9][0-9]*)")
    paired = {(a["workflow_run"]["id"], a["name"]): a for a in artifacts if a["workflow_run"]}
    found = []
    for artifact in artifacts:
        match = pattern.fullmatch(artifact["name"])
        if not match or not artifact["workflow_run"]:
            continue
        rank = int(match[1])
        workflow_run = artifact["workflow_run"]["id"]
        if not store.trusted(workflow_run, original_workflow if rank == 1 else RECEIVER):
            continue
        if artifact["expired"]:
            continue
        site = paired.get((workflow_run, f"{site_prefix}{run_id}-r{rank}"))
        if rank > 1 and (site is None or site["expired"]):
            raise ValueError("Accepted snapshot has no retained report.")
        found.append((rank, artifact, site))
    return found


def receipt_identity(path):
    payload = validated_review(
        {"inputs": json.loads((path / "submitted-payload.json").read_bytes())}
    )
    meta = json.loads((path / "accepted-review.json").read_bytes())
    payload.pop("dry_run", None)
    return payload["request_id"], (payload, meta["actor_id"])


def is_replay(previous, request, content):
    if request not in previous:
        return False
    if previous[request] != content:
        raise ValueError("A different review already claims that request ID.")
    return True


def public_report_root_for(public_root: str, run_id: str, *, report_layout: str = "per-run") -> str:
    if report_layout not in REPORT_LAYOUTS:
        raise ValueError(f"Unsupported report layout: {report_layout!r}")
    root = public_root.rstrip("/")
    if not root:
        return ""
    if report_layout == "shared":
        return root
    return f"{root}/{run_id}"


def prepare(
    store,
    receipt,
    output,
    public_root="",
    *,
    original_workflow=ORIGINAL,
    site_prefix=SITE,
    report_layout="per-run",
):
    if report_layout not in REPORT_LAYOUTS:
        raise ValueError(f"Unsupported report layout: {report_layout!r}")
    incoming = validated_review(
        {"inputs": json.loads((receipt / "submitted-payload.json").read_bytes())}
    )
    run_id = incoming["run_id"]
    revision_one = f"{RESULTS}{run_id}-r1"
    settings = {
        "original_workflow": original_workflow or ORIGINAL,
        "site_prefix": site_prefix or SITE,
    }
    originals = candidates(store, run_id, list(store.artifacts(revision_one)), **settings)
    if not originals:
        return None  # A receiver can accept receipts for separately published reports.
    matches = candidates(store, run_id, list(store.artifacts()), **settings)
    verified = []
    for rank, artifact, site in matches:
        folder = output / "downloads" / str(artifact["id"])
        store.fetch(artifact, folder)
        saved = folder / "runs" / run_id
        state = snapshot(saved)
        if (state.run_id, state.revision) != (run_id, rank):
            raise ValueError("Artifact name does not match its verified Results manifest.")
        verified.append((state, saved, site))
    first = select_latest_snapshot(
        run_id, (state for state, _, _ in verified if state.revision == 1)
    )
    current = select_latest_snapshot(run_id, (state for state, _, _ in verified))
    original = next(saved for state, saved, _ in verified if state == first)
    previous_run = None
    receipts = output / "site" / "_receipts"
    if current.revision > 1:
        previous_run, site = next(
            (saved, site) for state, saved, site in verified if state == current
        )
        folder = output / "downloads" / "previous-report"
        store.fetch(site, folder)
        if snapshot(folder / run_id / "runs" / run_id) != current:
            raise ValueError("Published report does not match the accepted Results snapshot.")
        prior = folder / "_receipts"
        if any(path.is_symlink() for path in prior.rglob("*")):
            raise ValueError("Unsafe review chain.")
        shutil.copytree(prior, receipts)
    else:
        receipts.mkdir(parents=True)
    previous = dict(receipt_identity(path) for path in sorted(receipts.iterdir()))
    if len(previous) != current.revision - 1:
        raise ValueError("Accepted snapshot and retained review chain disagree.")
    request, content = receipt_identity(receipt)
    if is_replay(previous, request, content):
        return None
    index = current.revision + 1
    copy = receipts / f"{index:06d}"
    copy.mkdir()
    for name in ("accepted-review.json", "submitted-payload.json"):
        shutil.copyfile(receipt / name, copy / name)
    build(
        original.parent.parent,
        output / "site" / run_id,
        public_report_root=public_report_root_for(public_root, run_id, report_layout=report_layout),
        submission_workflow=f"https://github.com/{store.repo}/actions/workflows/submit-review.yml",
        allow_any_verdict=True,
        receipts=[copy],
        previous_run=previous_run,
        revision=index,
        results_output=output / "results",
    )
    return f"{run_id}-r{index}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--receipt", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--public-root", default="")
    parser.add_argument("--original-workflow", default=ORIGINAL)
    parser.add_argument("--site-prefix", default=SITE)
    parser.add_argument("--report-layout", choices=REPORT_LAYOUTS, default="per-run")
    args = parser.parse_args()
    name = prepare(
        Store(args.repo),
        args.receipt,
        args.output,
        args.public_root,
        original_workflow=args.original_workflow,
        site_prefix=args.site_prefix,
        report_layout=args.report_layout,
    )
    if name:
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as handle:
            handle.write(f"snapshot={name}\n")


if __name__ == "__main__":
    main()
