# SPDX-License-Identifier: Apache-2.0
"""Build the G1 hallway history from successful main-branch dispatch artifacts."""

import argparse
import json
import re
import shutil
import subprocess
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory

from livingproof_results import select_latest_snapshot

from livingproof_evaluator_mcp.g1_reviews import Store, candidates, snapshot
from livingproof_evaluator_mcp.review_report import write_run_page

RUN_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
PREFIX = "g1-hallway-site-"
HISTORY_LIMIT = 20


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
            gh(
                "api",
                f"repos/{repo}/actions/runs/{run_id}/artifacts",
                "--paginate",
                "--slurp",
            )
        )
        archives = [
            item["name"]
            for page in pages
            for item in page["artifacts"]
            if not item["expired"]
            and item["name"].startswith(PREFIX)
            and RUN_ID.fullmatch(item["name"][len(PREFIX) :])
        ]
        for archive in archives:
            target = stage / archive
            if target.exists():
                raise ValueError(f"Duplicate report archive: {archive}")
            gh(
                "run",
                "download",
                run_id,
                "--repo",
                repo,
                "--name",
                archive,
                "--dir",
                str(target),
            )


def overlay_reviews(repo, stage):
    originals = tuple(stage.iterdir())
    if not originals:
        return
    store = Store(repo)
    artifacts = list(store.artifacts())
    for archive in originals:
        run_id = archive.name.removeprefix(PREFIX)
        target = archive / run_id
        baseline = snapshot(target / "runs" / run_id)
        choices = [(baseline, target)]
        for rank, _, site in candidates(
            store,
            run_id,
            artifacts,
            original_workflow=".github/workflows/g1-hallway.yml",
            site_prefix=PREFIX,
        ):
            if rank == 1:
                continue
            with TemporaryDirectory() as directory:
                folder = Path(directory) / "report"
                store.fetch(site, folder)
                candidate = folder / run_id
                state = snapshot(candidate / "runs" / run_id)
                if state.revision != rank or state.run_id != run_id:
                    raise ValueError("The reviewed report does not match its revision.")
                retained = archive / f"r{rank}-{site['id']}"
                shutil.copytree(candidate, retained)
                choices.append((state, retained))
        latest = select_latest_snapshot(run_id, (state for state, _ in choices))
        if latest != baseline:
            saved = next(path for state, path in choices if state == latest)
            shutil.rmtree(target)
            saved.rename(target)


def render_report(selected, output):
    from livingproof_reporter.assemble import assemble as render
    from livingproof_results import rebuild_index, verify_run

    with TemporaryDirectory() as directory:
        stage = Path(directory)
        for folder, run_id in selected:
            source = folder / "runs" / run_id
            verify_run(source)
            shutil.copytree(source, stage / "runs" / run_id)
        rebuild_index(stage)
        render(stage, output)
        for _, run_id in selected:
            shown = json.loads((output / "runs" / run_id / "run.json").read_bytes())
            write_run_page(output, run_id, shown["verdict"], shown.get("automated_verdict"))


def assemble(stage, output, *, renderer=None):
    output.mkdir(parents=True, exist_ok=True)
    entries = []
    selected = []
    for archive in sorted(stage.iterdir()):
        if not archive.name.startswith(PREFIX):
            continue
        run_id = archive.name[len(PREFIX) :]
        folder = archive / run_id
        if not RUN_ID.fullmatch(run_id) or not (folder / "index.html").is_file():
            raise ValueError(f"Invalid report archive: {archive.name}")
        if not (folder / "run" / run_id / "index.html").is_file():
            raise ValueError(f"Missing static review page: {run_id}")
        manifest = json.loads((folder / "runs" / run_id / "run.json").read_bytes())
        if manifest["id"] != run_id:
            raise ValueError(f"Archive and run manifest disagree: {run_id}")
        if any(path.is_symlink() for path in folder.rglob("*")):
            raise ValueError(f"Unsafe report archive: {archive.name}")
        shutil.copytree(folder, output / run_id)
        entries.append((manifest["started_at"], run_id, manifest["verdict"]))
        selected.append((folder, run_id))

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
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--site", type=Path, required=True)
    args = parser.parse_args()
    with TemporaryDirectory() as directory:
        staging = Path(directory)
        collect(args.repo, staging)
        overlay_reviews(args.repo, staging)
        assemble(staging, args.site / "reports" / "g1-hallway", renderer=render_report)


if __name__ == "__main__":
    main()
