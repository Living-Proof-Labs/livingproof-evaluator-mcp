# SPDX-License-Identifier: Apache-2.0
"""Build the G1 hallway history from successful main-branch dispatch artifacts."""

import argparse
import json
import re
import shutil
import subprocess
from hashlib import sha256
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory

RUN_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
PREFIX = "g1-hallway-site-"
HISTORY_LIMIT = 20
ARCHIVE = re.compile(rf"{PREFIX}({RUN_ID.pattern})(?:-r([1-9][0-9]*))?")


def gh(*args):
    return subprocess.check_output(["gh", *args], text=True)


def collect(repo, stage):
    workflows = json.loads(gh("api", f"repos/{repo}/actions/workflows", "--paginate", "--slurp"))
    workflow = next(
        (
            flow["id"]
            for page in workflows
            for flow in page["workflows"]
            if flow["path"] == ".github/workflows/g1-hallway.yml"
        ),
        None,
    )
    if workflow is None:
        return
    runs = json.loads(
        gh(
            "run",
            "list",
            "--repo",
            repo,
            "--workflow",
            str(workflow),
            "--branch",
            "main",
            "--event",
            "workflow_dispatch",
            "--status",
            "success",
            "--limit",
            str(HISTORY_LIMIT),
            "--json",
            "databaseId",
        )
    )
    for run in runs:
        run_id = str(run["databaseId"])
        pages = json.loads(
            gh("api", f"repos/{repo}/actions/runs/{run_id}/artifacts", "--paginate", "--slurp")
        )
        archives = [
            item["name"]
            for page in pages
            for item in page["artifacts"]
            if not item["expired"]
            and ARCHIVE.fullmatch(item["name"])
        ]
        for archive in archives:
            target = stage / archive
            if target.exists():
                raise ValueError(f"Duplicate report archive: {archive}")
            gh("run", "download", run_id, "--repo", repo, "--name", archive, "--dir", str(target))


def select_reports(stage, verify=None):
    """Choose one accepted snapshot per UUID; legacy bundles are revision one."""
    candidates = {}
    for archive in sorted(stage.iterdir()):
        if not archive.name.startswith(PREFIX):
            continue
        match = ARCHIVE.fullmatch(archive.name)
        if match is None:
            raise ValueError(f"Invalid report archive: {archive.name}")
        run_id, expected_revision = match.groups()
        folder = archive / run_id
        if not (folder / "index.html").is_file():
            raise ValueError(f"Invalid report archive: {archive.name}")
        if not (folder / "run" / run_id / "index.html").is_file():
            raise ValueError(f"Missing static review page: {run_id}")
        if any(path.is_symlink() for path in folder.rglob("*")):
            raise ValueError(f"Unsafe report archive: {archive.name}")
        saved = folder / "runs" / run_id
        data = (saved / "run.json").read_bytes()
        manifest = json.loads(data)
        if verify is not None:
            verify(saved)
        revision = manifest.get("revision", 1)
        if (
            manifest["id"] != run_id
            or type(revision) is not int
            or revision != int(expected_revision or 1)
        ):
            raise ValueError(f"Archive and run manifest disagree: {archive.name}")
        by_revision = candidates.setdefault(run_id, {})
        digest = sha256(data).hexdigest()
        previous = by_revision.setdefault(revision, (digest, folder, manifest))
        if previous[0] != digest:
            raise ValueError(f"Conflicting manifests for {run_id} revision {revision}")
    return [versions[max(versions)][1:] for versions in candidates.values()]


def render_report(selected, output):
    from livingproof_reporter.assemble import assemble as render
    from livingproof_results import rebuild_index

    with TemporaryDirectory() as directory:
        stage = Path(directory)
        for folder, manifest in selected:
            run_id = manifest["id"]
            shutil.copytree(folder / "runs" / run_id, stage / "runs" / run_id)
        rebuild_index(stage)
        render(stage, output)


def assemble(stage, output, *, renderer=None, verify=None):
    output.mkdir(parents=True, exist_ok=True)
    entries = []
    selected = select_reports(stage, verify=verify)
    for folder, manifest in selected:
        run_id = manifest["id"]
        shutil.copytree(folder, output / run_id)
        entries.append((manifest["started_at"], run_id, manifest["verdict"]))

    comparison = ""
    if renderer is not None and selected:
        renderer(selected, output / "compare")
        comparison = '<p><a href="compare/">Open Reporter history and comparison</a></p>'

    items = "\n".join(
        f'<li><a href="{run_id}/">{escape(date)} · {escape(verdict)} · {run_id}</a></li>'
        for date, run_id, verdict in sorted(entries, reverse=True)
    )
    body = f"<ul>{items}</ul>" if items else "<p>No G1 hallway runs published yet.</p>"
    (output / "index.html").write_text(
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        "<title>G1 MuJoCo hallway history</title><main>"
        "<h1>G1 MuJoCo hallway history</h1>"
        "<p>Runs are generated on demand. The most recent retained runs appear below.</p>"
        f"{comparison}{body}</main></html>\n",
        encoding="utf-8",
    )


def main():
    from livingproof_results import verify_run

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--site", type=Path, required=True)
    args = parser.parse_args()
    with TemporaryDirectory() as directory:
        staging = Path(directory)
        collect(args.repo, staging)
        assemble(
            staging,
            args.site / "reports" / "g1-hallway",
            renderer=render_report,
            verify=verify_run,
        )


if __name__ == "__main__":
    main()
