# SPDX-License-Identifier: Apache-2.0
"""Build immutable review snapshots from authenticated CI artifacts."""

import argparse
import json
import os
import re
import shutil
import subprocess
from hashlib import file_digest, sha256
from pathlib import Path

from livingproof_results import RunSnapshot, select_latest_snapshot, verify_run

from livingproof_evaluator_mcp.gitlab_ci import (
    GITLAB_DEFAULT_INTAKE_JOB,
    GITLAB_DEFAULT_PRODUCER_JOB,
    GITLAB_DEFAULT_SERVER,
    PROVIDER_GITHUB,
    PROVIDER_GITLAB,
    PROVIDERS,
    GitLabStore,
    _positive_int,
    gitlab_retained_site_dir,
    gitlab_review_artifact_roots,
    gitlab_submission_url,
    require_provider,
    safe_extract_zip,
)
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
            and run["conclusion"] == "success"
        )

    def artifacts(self, name=None):
        endpoint = f"repos/{self.repo}/actions/artifacts?per_page=100"
        if name:
            endpoint += f"&name={name}"
        for page in json.loads(gh("api", endpoint, "--paginate", "--slurp")):
            yield from page["artifacts"]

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
            safe_extract_zip(archive, target)
        finally:
            archive.unlink()


def snapshot(run_folder):
    run = verify_run(run_folder)
    digest = sha256((run_folder / "run.json").read_bytes()).hexdigest()
    return RunSnapshot.from_manifest(run.manifest, manifest_sha256=digest)


def candidates(
    store,
    run_id,
    artifacts,
    *,
    original_workflow=ORIGINAL,
    receiver_workflow=RECEIVER,
    site_prefix=SITE,
):
    pattern = re.compile(rf"{RESULTS}{re.escape(run_id)}-r([1-9][0-9]*)")
    paired = {(a["workflow_run"]["id"], a["name"]): a for a in artifacts if a["workflow_run"]}
    found = []
    for artifact in artifacts:
        match = pattern.fullmatch(artifact["name"])
        if not match or not artifact["workflow_run"]:
            continue
        rank = int(match[1])
        workflow_run = artifact["workflow_run"]["id"]
        if not store.trusted(workflow_run, original_workflow if rank == 1 else receiver_workflow):
            continue
        if artifact["expired"]:
            continue
        site = paired.get((workflow_run, f"{site_prefix}{run_id}-r{rank}"))
        if rank > 1 and (site is None or site["expired"]):
            raise ValueError("Accepted snapshot has no retained report.")
        found.append((rank, artifact, site))
    return found


def receipt_identity(path, *, intake_job=None):
    del intake_job
    payload = validated_review(
        {"inputs": json.loads((path / "submitted-payload.json").read_bytes())}
    )
    meta = json.loads((path / "accepted-review.json").read_bytes())
    payload.pop("dry_run", None)
    provider = meta.get("provider", PROVIDER_GITHUB)
    server_url = meta.get("server_url", "")
    return payload["request_id"], (payload, provider, server_url, meta["actor_id"])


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


def _submission_workflow_for_store(store, *, gitlab_server_url=None):
    if getattr(store, "provider", PROVIDER_GITHUB) == PROVIDER_GITLAB:
        origin = gitlab_server_url or getattr(store, "server_url", GITLAB_DEFAULT_SERVER)
        return gitlab_submission_url(store.repo, server_url=origin)
    return f"https://github.com/{store.repo}/actions/workflows/submit-review.yml"


def _collect_gitlab_snapshots(
    store,
    run_id,
    output,
    *,
    original_job,
    intake_job,
    site_prefix,
):
    if original_job == intake_job:
        raise ValueError("GitLab producer and intake jobs must have distinct names.")
    pattern = re.compile(rf"{RESULTS}{re.escape(run_id)}-r([1-9][0-9]*)")
    verified = []
    for artifact in store.artifacts():
        if artifact.get("expired"):
            continue
        job_name = artifact.get("job_name") or artifact.get("name")
        if job_name not in (original_job, intake_job):
            continue
        artifact_id = _positive_int(artifact.get("id"))
        run_meta = artifact.get("workflow_run") or {}
        run_job_id = _positive_int(run_meta.get("id")) if "id" in run_meta else artifact_id
        if artifact_id is None or run_job_id != artifact_id:
            raise ValueError("GitLab artifact ID does not match its workflow_run ID.")
        if not store.trusted(artifact_id, job_name):
            continue
        folder = output / "downloads" / str(artifact_id)
        store.fetch(artifact, folder)
        candidates_in_job = []
        r1_locations = (
            folder / "runs" / run_id,
            folder / "staged-results" / "runs" / run_id,
            folder / "results" / "runs" / run_id,
        )
        root_matches = (
            [loc for loc in r1_locations if (loc / "run.json").is_file()]
            if job_name == original_job
            else []
        )
        if len(root_matches) > 1:
            raise ValueError("Duplicate revision 1 snapshot in GitLab job archive.")
        root_present = bool(root_matches)
        named_r1_present = False
        if root_present:
            candidates_in_job.append((1, root_matches[0], None))
        for root in gitlab_review_artifact_roots(folder):
            for child in sorted(root.iterdir()):
                if not child.is_dir():
                    continue
                match = pattern.fullmatch(child.name)
                if not match:
                    continue
                rank = int(match[1])
                expected_job = original_job if rank == 1 else intake_job
                if job_name != expected_job:
                    continue
                saved = child / "runs" / run_id
                if not (saved / "run.json").is_file():
                    continue
                if rank == 1:
                    if root_present or named_r1_present:
                        raise ValueError("Duplicate revision 1 snapshot in GitLab job archive.")
                    named_r1_present = True
                site_dir = gitlab_retained_site_dir(root, run_id, rank, site_prefix)
                if site_dir is None:
                    site_dir = root / f"{site_prefix}{run_id}-r{rank}"
                if rank > 1 and not site_dir.is_dir():
                    raise ValueError("Accepted snapshot has no retained report.")
                candidates_in_job.append((rank, saved, site_dir if site_dir.is_dir() else None))
        for rank, saved, site_dir in candidates_in_job:
            state = snapshot(saved)
            if (state.run_id, state.revision) != (run_id, rank):
                raise ValueError("Artifact name does not match its verified Results manifest.")
            verified.append((state, saved, site_dir))
    return verified


def prepare(
    store,
    receipt,
    output,
    public_root="",
    *,
    original_workflow=ORIGINAL,
    receiver_workflow=None,
    site_prefix=SITE,
    report_layout="per-run",
    gitlab_server_url=None,
):
    if report_layout not in REPORT_LAYOUTS:
        raise ValueError(f"Unsupported report layout: {report_layout!r}")
    is_gitlab = getattr(store, "provider", PROVIDER_GITHUB) == PROVIDER_GITLAB
    incoming = validated_review(
        {"inputs": json.loads((receipt / "submitted-payload.json").read_bytes())}
    )
    run_id = incoming["run_id"]
    resolved_original = (
        original_workflow
        if original_workflow and not (is_gitlab and original_workflow == ORIGINAL)
        else (
            getattr(store, "producer_job", GITLAB_DEFAULT_PRODUCER_JOB) if is_gitlab else ORIGINAL
        )
    )
    resolved_receiver = receiver_workflow or (
        getattr(store, "intake_job", GITLAB_DEFAULT_INTAKE_JOB) if is_gitlab else RECEIVER
    )
    resolved_site_prefix = site_prefix or SITE
    if is_gitlab:
        verified = _collect_gitlab_snapshots(
            store,
            run_id,
            output,
            original_job=resolved_original,
            intake_job=resolved_receiver,
            site_prefix=resolved_site_prefix,
        )
        if not any(state.revision == 1 for state, _, _ in verified):
            return None
    else:
        revision_one = f"{RESULTS}{run_id}-r1"
        settings = {
            "original_workflow": resolved_original,
            "receiver_workflow": resolved_receiver,
            "site_prefix": resolved_site_prefix,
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
        if isinstance(site, Path):
            folder = site
        else:
            folder = output / "downloads" / "previous-report"
            store.fetch(site, folder)
        if snapshot(folder / run_id / "runs" / run_id) != current:
            raise ValueError("Published report does not match the accepted Results snapshot.")
        prior = folder / "_receipts"
        if prior.is_symlink() or not prior.is_dir():
            raise ValueError("Unsafe review chain.")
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
    submission_workflow = _submission_workflow_for_store(store, gitlab_server_url=gitlab_server_url)
    resolved_server = (
        gitlab_server_url or getattr(store, "server_url", GITLAB_DEFAULT_SERVER)
        if is_gitlab
        else None
    )
    build(
        original.parent.parent,
        output / "site" / run_id,
        public_report_root=public_report_root_for(public_root, run_id, report_layout=report_layout),
        submission_workflow=submission_workflow,
        allow_any_verdict=True,
        receipts=[copy],
        previous_run=previous_run,
        revision=index,
        results_output=output / "results",
        gitlab_server_url=resolved_server,
        intake_job=resolved_receiver if is_gitlab else None,
    )
    return f"{run_id}-r{index}"


def stage_gitlab_review_artifacts(
    output: Path,
    snapshot_name: str,
    destination: Path,
    *,
    results_prefix: str = RESULTS,
    site_prefix: str = SITE,
) -> tuple[Path, Path]:
    """Copy prepared GitLab review results and site into named artifact subdirectories."""
    destination.mkdir(parents=True, exist_ok=True)
    results_dest = destination / f"{results_prefix}{snapshot_name}"
    site_dest = destination / f"{site_prefix}{snapshot_name}"
    if results_dest.exists() or site_dest.exists():
        raise ValueError("Staged GitLab review artifact directory already exists.")
    shutil.copytree(output / "results", results_dest)
    shutil.copytree(output / "site", site_dest)
    return results_dest, site_dest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--receipt", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--public-root", default="")
    parser.add_argument("--original-workflow", default=ORIGINAL)
    parser.add_argument("--site-prefix", default=SITE)
    parser.add_argument("--report-layout", choices=REPORT_LAYOUTS, default="per-run")
    parser.add_argument("--provider", choices=PROVIDERS, default=PROVIDER_GITHUB)
    parser.add_argument("--gitlab-server-url", default=GITLAB_DEFAULT_SERVER)
    parser.add_argument("--api-v4-url", default="")
    parser.add_argument("--project-id", default="")
    parser.add_argument("--default-branch", default="")
    parser.add_argument("--intake-job", default=GITLAB_DEFAULT_INTAKE_JOB)
    parser.add_argument("--producer-job", default=GITLAB_DEFAULT_PRODUCER_JOB)
    parser.add_argument("--stage-artifacts-dir", type=Path, default=None)
    args = parser.parse_args()
    provider = require_provider(args.provider)
    if provider == PROVIDER_GITLAB:
        store = GitLabStore(
            args.repo,
            server_url=args.gitlab_server_url,
            api_v4_url=args.api_v4_url or None,
            project_id=args.project_id or None,
            default_branch=args.default_branch or None,
            intake_job=args.intake_job,
            producer_job=args.producer_job,
        )
        name = prepare(
            store,
            args.receipt,
            args.output,
            args.public_root,
            original_workflow=args.producer_job,
            receiver_workflow=args.intake_job,
            site_prefix=args.site_prefix,
            report_layout=args.report_layout,
            gitlab_server_url=args.gitlab_server_url,
        )
    else:
        name = prepare(
            Store(args.repo),
            args.receipt,
            args.output,
            args.public_root,
            original_workflow=args.original_workflow,
            site_prefix=args.site_prefix,
            report_layout=args.report_layout,
        )
    output_file = (
        os.environ.get("REVIEW_OUTPUT") or os.environ.get("GITHUB_OUTPUT")
        if provider == PROVIDER_GITLAB
        else os.environ.get("GITHUB_OUTPUT")
    )
    if name and provider == PROVIDER_GITLAB and args.stage_artifacts_dir is not None:
        stage_gitlab_review_artifacts(
            args.output, name, args.stage_artifacts_dir, site_prefix=args.site_prefix
        )
    if name and output_file:
        with Path(output_file).open("a", encoding="utf-8") as handle:
            handle.write(f"snapshot={name}\n")


if __name__ == "__main__":
    main()
