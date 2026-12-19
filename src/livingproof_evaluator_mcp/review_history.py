# SPDX-License-Identifier: Apache-2.0
"""Assemble a multi-run report history with MCP review offers and stacked revisions."""

from __future__ import annotations

import argparse
import json
import shutil
from collections.abc import Callable, Sequence
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

from livingproof_results import rebuild_index, run_ids, select_latest_snapshot, verify_run

from livingproof_evaluator_mcp.report_reviews import OFFER, compose, keeps_original_evidence
from livingproof_evaluator_mcp.review_publication import (
    ORIGINAL,
    SITE,
    Store,
    candidates,
    snapshot,
)
from livingproof_evaluator_mcp.review_report import write_run_page

Assembler = Callable[[Path, Path], object]


def _default_assembler(results_dir: Path, output: Path) -> None:
    from livingproof_reporter.assemble import assemble

    assemble(results_dir, output)


def _verify_installed_view(output: Path) -> None:
    views = json.loads((output / "evaluators" / "views.json").read_text(encoding="utf-8"))
    installed = views["views"][OFFER]
    package = "livingproof-evaluator-mcp"
    if (
        installed["package"] != package
        or installed["version"] != version(package)
        or installed["entry"] != "evaluators/ai-agent/view/index.html"
    ):
        raise ValueError("Reporter did not discover the view from the installed MCP wheel.")
    for relative, digest in installed["files"].items():
        asset = output / "evaluators" / OFFER / "view" / relative
        if sha256(asset.read_bytes()).hexdigest() != digest:
            raise ValueError(f"Reporter view asset has the wrong digest: {relative}")


def _latest_revision_dir(
    store: Store,
    run_id: str,
    baseline_dir: Path,
    artifacts: Sequence[dict],
    work: Path,
    *,
    original_workflow: str,
    site_prefix: str,
) -> Path | None:
    baseline = snapshot(baseline_dir)
    choices = [(baseline, baseline_dir)]
    for rank, artifact, _ in candidates(
        store,
        run_id,
        artifacts,
        original_workflow=original_workflow,
        site_prefix=site_prefix,
    ):
        if rank == 1:
            continue
        folder = work / f"{run_id}-r{rank}-{artifact['id']}"
        store.fetch(artifact, folder)
        candidate_run = folder / "runs" / run_id
        state = snapshot(candidate_run)
        if (state.run_id, state.revision) != (run_id, rank):
            raise ValueError("Reviewed Results artifact does not match its revision.")
        choices.append((state, candidate_run))
    latest = select_latest_snapshot(run_id, (state for state, _ in choices))
    if latest == baseline:
        return None
    return next(path for state, path in choices if state == latest)


def prepare_history(
    results_dir: Path,
    output: Path,
    *,
    repo: str,
    public_report_root: str = "",
    submission_workflow: str = "",
    original_workflow: str = ORIGINAL,
    site_prefix: str = SITE,
    store: Store | None = None,
    artifacts: Sequence[dict] | None = None,
    assembler: Assembler | None = None,
    verify_view: bool = True,
) -> list[str]:
    """Overlay accepted review revisions, attach the MCP offer, and assemble the viewer."""
    if output.exists() or output.resolve().is_relative_to(results_dir.resolve()):
        raise ValueError("Use a new output directory outside the input results directory.")
    ids = list(run_ids(results_dir))
    if not ids:
        raise ValueError("No saved runs found in the input results directory.")
    workflow_url = (
        submission_workflow or f"https://github.com/{repo}/actions/workflows/submit-review.yml"
    )
    active_store = store if store is not None else Store(repo)
    cached_artifacts = list(artifacts) if artifacts is not None else list(active_store.artifacts())
    render = assembler or _default_assembler
    root = public_report_root.rstrip("/")

    with TemporaryDirectory() as directory:
        work = Path(directory)
        downloads = work / "downloads"
        downloads.mkdir()
        staged = work / "staged"
        (staged / "runs").mkdir(parents=True)

        for run_id in ids:
            baseline_dir = results_dir / "runs" / run_id
            baseline_run = verify_run(baseline_dir)
            target = staged / "runs" / run_id
            reviewed = _latest_revision_dir(
                active_store,
                run_id,
                baseline_dir,
                cached_artifacts,
                downloads,
                original_workflow=original_workflow,
                site_prefix=site_prefix,
            )
            if reviewed is not None:
                reviewed_run = verify_run(reviewed)
                if not keeps_original_evidence(baseline_run, reviewed_run):
                    raise ValueError(
                        "Reviewed revision changed the original automated verdict or evidence."
                    )
                shutil.copytree(reviewed, target)
            else:
                run_url = f"{root}/run/{run_id}/" if root else None
                compose(
                    baseline_dir,
                    target,
                    (),
                    public_run_url=run_url,
                    submission_workflow=workflow_url,
                )

        rebuild_index(staged)
        render(staged, output)

    if verify_view:
        _verify_installed_view(output)
    if root:
        for run_id in ids:
            shown = json.loads((output / "runs" / run_id / "run.json").read_bytes())
            write_run_page(output, run_id, shown["verdict"], shown.get("automated_verdict"))
    return ids


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--results-dir", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--public-report-root", default="")
    parser.add_argument("--submission-workflow", default="")
    parser.add_argument("--original-workflow", default=ORIGINAL)
    parser.add_argument("--site-prefix", default=SITE)
    args = parser.parse_args()
    ids = prepare_history(
        args.results_dir,
        args.output,
        repo=args.repo,
        public_report_root=args.public_report_root,
        submission_workflow=args.submission_workflow,
        original_workflow=args.original_workflow,
        site_prefix=args.site_prefix,
    )
    print(f"Prepared review-ready history for {len(ids)} run(s) at {args.output}.")


if __name__ == "__main__":
    main()
