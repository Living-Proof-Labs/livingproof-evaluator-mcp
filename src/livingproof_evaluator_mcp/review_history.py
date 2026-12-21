# SPDX-License-Identifier: Apache-2.0
"""Assemble a multi-run report history with MCP review offers and stacked revisions."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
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
                run_url = f"{root}/run/{run_id}/" if root else f"run/{run_id}/"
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


# Review-ready history for consumer workflows: load the default-branch Results
# history, fall back to this run's Results only when the caller allows it, overlay
# accepted review revisions, attach relative AI Agent offers, and verify them.

HISTORY_WORKFLOW = "verify-and-report.yml"
RESULTS_PREFIX = "livingproof-results-"
DEFAULT_HISTORY_LIMIT = 20
MAX_HISTORY_LIMIT = 20
DEFAULT_BRANCH_HISTORY = "default-branch-history"
FALLBACK_RESULTS = "fallback-results"
CURRENT_RESULTS = "current-results"

HistoryLoader = Callable[..., object]


class ReviewHistoryError(ValueError):
    """A review-ready history could not be prepared or failed its offer check."""


class HistoryDownloadError(ReviewHistoryError):
    """A history artifact that GitHub listed could not be downloaded."""


def _producer_completed_successfully(run: object) -> bool:
    """Keep only producer runs that completed successfully.

    A recorded FAIL verdict still completes the producer successfully, because
    verify-action exits 0 for a recorded FAIL. Results uploaded by a producer that
    later failed, was cancelled, or is still running are not published history.
    """
    return (
        isinstance(run, dict)
        and run.get("status") == "completed"
        and run.get("conclusion") == "success"
    )


def _successful_producers_only(fetch):
    """Drop unsuccessful producer runs from workflow-run listings.

    The filtered page keeps its original length with ineligible placeholder runs,
    so the adapter's pagination still reads every later page.
    """

    def filtered(url: str, token: str):
        payload = fetch(url, token)
        runs = payload.get("workflow_runs") if isinstance(payload, dict) else None
        if not isinstance(runs, list):
            return payload
        kept = [run for run in runs if _producer_completed_successfully(run)]
        placeholders = [{"event": "merge_group"}] * (len(runs) - len(kept))
        return {**payload, "workflow_runs": kept + placeholders}

    return filtered


def _download_listed_artifact(adapter, owner: str, repo: str, artifact_id: str, token: str):
    """Download an artifact GitHub listed; its failure is never a missing history."""
    try:
        return adapter.download_artifact_zip(owner, repo, artifact_id, token)
    except FileNotFoundError as exc:
        raise HistoryDownloadError(
            f"History artifact {artifact_id} was listed but could not be downloaded."
        ) from exc


def _load_default_branch_history(
    repo: str,
    output: Path,
    *,
    workflow: str,
    prefix: str,
    limit: int,
) -> None:
    import os
    from functools import partial

    from livingproof_results_github_actions import adapter

    owner, name = adapter.parse_owner_repo(repo)
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    adapter.load_workflow_artifact(
        owner,
        name,
        workflow,
        output,
        token,
        name_prefix=prefix,
        limit=limit,
        json_fetcher=_successful_producers_only(adapter._github_get_json),
        zip_fetcher=partial(_download_listed_artifact, adapter),
    )


def _keep_indexed_runs(results_dir: Path) -> None:
    """Drop the adapter's extra ``limit + 1`` run staged only to compute more_available."""
    index_file = results_dir / "index.json"
    if not index_file.is_file():
        return
    listed = {
        entry["id"] for entry in json.loads(index_file.read_text(encoding="utf-8")).get("runs", [])
    }
    for run_id in run_ids(results_dir):
        if run_id not in listed:
            shutil.rmtree(results_dir / "runs" / run_id)


def _cap_runs(results_dir: Path, limit: int) -> None:
    """Keep at most the newest ``limit`` runs, by the run ID order the index uses."""
    ids = _saved_runs(results_dir)
    if len(ids) <= limit:
        return
    for run_id in ids[:-limit]:
        shutil.rmtree(results_dir / "runs" / run_id)
    rebuild_index(results_dir)


def _saved_runs(results_dir: Path) -> list[str]:
    if not (results_dir / "index.json").is_file() or not (results_dir / "runs").is_dir():
        return []
    return list(run_ids(results_dir))


def _current_runs(current_results: Path) -> list[str]:
    """Return the run IDs saved in the caller's current Results, or fail clearly."""
    runs_dir = current_results / "runs"
    ids = (
        sorted(entry.name for entry in runs_dir.iterdir() if (entry / "run.json").is_file())
        if runs_dir.is_dir()
        else []
    )
    if not ids:
        raise ReviewHistoryError(
            f"current-results {str(current_results)!r} does not exist or holds no saved runs."
        )
    return ids


def _merge_current_results(
    current_results: Path, current_ids: Sequence[str], history: Path | None, work: Path
) -> Path:
    """Copy history and the current Results into a new store; current runs win on collision.

    Neither the caller's ``current_results`` nor the downloaded history is changed.
    """
    merged = work / "merged-results"
    (merged / "runs").mkdir(parents=True)
    if history is not None:
        for run_id in _saved_runs(history):
            if run_id not in current_ids:
                shutil.copytree(history / "runs" / run_id, merged / "runs" / run_id)
    for run_id in current_ids:
        shutil.copytree(current_results / "runs" / run_id, merged / "runs" / run_id)
    rebuild_index(merged)
    return merged


def select_history_results(
    repo: str,
    work: Path,
    *,
    fallback_results: Path | None = None,
    current_results: Path | None = None,
    history_workflow: str = HISTORY_WORKFLOW,
    results_prefix: str = RESULTS_PREFIX,
    limit: int = DEFAULT_HISTORY_LIMIT,
    loader: HistoryLoader | None = None,
) -> tuple[Path, str]:
    """Load the default-branch Results history, or use the allowed fallback.

    Returns the Results directory to publish and its source
    (``default-branch-history``, ``current-results``, or ``fallback-results``). Only a
    missing history (no saved default-branch runs of the workflow, or no such workflow
    yet) allows the fallback or, with ``current_results``, the current Results alone;
    any other load failure is raised.

    With ``current_results`` (the Results this workflow run just saved, which the
    history cannot list yet because its producer run is still in progress), the
    current runs are merged into the loaded history, winning on a repeated run ID.
    ``fallback_results`` is then not used, because the current Results already cover
    a missing history.
    """
    if not 1 <= limit <= MAX_HISTORY_LIMIT:
        raise ReviewHistoryError(f"History limit must be between 1 and {MAX_HISTORY_LIMIT}.")
    current_ids = _current_runs(current_results) if current_results is not None else []
    load = loader or _load_default_branch_history
    loaded = work / "history-results"
    missing: Exception | None = None
    try:
        load(repo, loaded, workflow=history_workflow, prefix=results_prefix, limit=limit)
    except FileNotFoundError as exc:
        missing = exc
    if missing is None and _saved_runs(loaded):
        _keep_indexed_runs(loaded)
        if current_results is None:
            _cap_runs(loaded, limit)
            return loaded, DEFAULT_BRANCH_HISTORY
        merged = _merge_current_results(current_results, current_ids, loaded, work)
        _cap_runs(merged, limit)
        return merged, DEFAULT_BRANCH_HISTORY
    if current_results is not None:
        only_current = _merge_current_results(current_results, current_ids, None, work)
        _cap_runs(only_current, limit)
        return only_current, CURRENT_RESULTS
    if fallback_results is not None and _saved_runs(fallback_results):
        if len(_saved_runs(fallback_results)) > limit:
            capped = work / "fallback-results"
            shutil.copytree(fallback_results, capped)
            _cap_runs(capped, limit)
            return capped, FALLBACK_RESULTS
        return fallback_results, FALLBACK_RESULTS
    error = ReviewHistoryError(
        "No default-branch report history could be loaded and no fallback Results were used."
    )
    raise error from missing


def relative_offer_problems(output: Path, ids: Sequence[str]) -> list[str]:
    """Describe every run whose AI Agent offer is missing or not a relative link."""
    problems = []
    for run_id in ids:
        offer = output / "runs" / run_id / "evaluators" / OFFER / "output" / "offer.json"
        if not offer.is_file():
            problems.append(f"{run_id}: missing AI Agent offer")
            continue
        url = json.loads(offer.read_text(encoding="utf-8")).get("run_url", "")
        if url != f"run/{run_id}/":
            problems.append(f"{run_id}: run_url {url!r} is not the relative run link")
        if not (output / "run" / run_id / "index.html").is_file():
            problems.append(f"{run_id}: missing run/{run_id}/index.html entry page")
    for offer in sorted(output.rglob("offer.json")):
        url = json.loads(offer.read_text(encoding="utf-8")).get("run_url", "")
        if "://" in url or url.startswith("/"):
            problems.append(f"{offer.relative_to(output)}: non-relative run_url {url!r}")
    return problems


def prepare_review_ready_history(
    output: Path,
    *,
    repo: str,
    fallback_results: Path | None = None,
    current_results: Path | None = None,
    history_workflow: str = HISTORY_WORKFLOW,
    results_prefix: str = RESULTS_PREFIX,
    limit: int = DEFAULT_HISTORY_LIMIT,
    public_report_root: str = "",
    submission_workflow: str = "",
    original_workflow: str = ORIGINAL,
    site_prefix: str = SITE,
    loader: HistoryLoader | None = None,
    store: Store | None = None,
    artifacts: Sequence[dict] | None = None,
    assembler: Assembler | None = None,
    verify_view: bool = True,
) -> tuple[list[str], str]:
    """Prepare the review-ready history a consumer workflow publishes.

    Loads the default-branch Results history of ``history_workflow`` (up to
    ``limit`` runs), falling back to ``fallback_results`` only when that history
    does not exist yet and the caller supplied it. With ``current_results``, the
    Results this run just saved are merged into that history (or used alone when
    no history exists yet) without changing the caller's directory. Overlays
    accepted review revisions, attaches the AI Agent offer to every run, and,
    without ``public_report_root``, fails unless every offer is a relative
    ``run/<id>/`` link with its static run page.
    """
    if output.exists():
        raise ReviewHistoryError("Use a new output directory for the review-ready history.")
    with TemporaryDirectory() as directory:
        results_dir, source = select_history_results(
            repo,
            Path(directory),
            fallback_results=fallback_results,
            current_results=current_results,
            history_workflow=history_workflow,
            results_prefix=results_prefix,
            limit=limit,
            loader=loader,
        )
        ids = prepare_history(
            results_dir,
            output,
            repo=repo,
            public_report_root=public_report_root,
            submission_workflow=submission_workflow,
            original_workflow=original_workflow,
            site_prefix=site_prefix,
            store=store,
            artifacts=artifacts,
            assembler=assembler,
            verify_view=verify_view,
        )
    if not public_report_root:
        problems = relative_offer_problems(output, ids)
        if problems:
            raise ReviewHistoryError(
                "The review-ready history has offers that are not relative: " + "; ".join(problems)
            )
    return ids, source


def prepare_ready_main(argv: Sequence[str] | None = None) -> None:
    import os

    parser = argparse.ArgumentParser(
        prog="python -m livingproof_evaluator_mcp.review_history prepare-ready",
        description=prepare_review_ready_history.__doc__,
    )
    parser.add_argument("--repo", required=True)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--fallback-results", default="")
    parser.add_argument("--current-results", default="")
    parser.add_argument("--history-workflow", default=HISTORY_WORKFLOW)
    parser.add_argument("--results-prefix", default=RESULTS_PREFIX)
    parser.add_argument("--limit", type=int, default=DEFAULT_HISTORY_LIMIT)
    parser.add_argument("--public-report-root", default="")
    parser.add_argument("--submission-workflow", default="")
    parser.add_argument("--original-workflow", default=ORIGINAL)
    parser.add_argument("--site-prefix", default=SITE)
    args = parser.parse_args(argv)
    fallback = Path(args.fallback_results) if args.fallback_results.strip() else None
    current = Path(args.current_results) if args.current_results.strip() else None
    try:
        ids, source = prepare_review_ready_history(
            args.output,
            repo=args.repo,
            fallback_results=fallback,
            current_results=current,
            history_workflow=args.history_workflow,
            results_prefix=args.results_prefix,
            limit=args.limit,
            public_report_root=args.public_report_root,
            submission_workflow=args.submission_workflow,
            original_workflow=args.original_workflow,
            site_prefix=args.site_prefix,
        )
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        print(f"::error::Could not prepare the review-ready history: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    if github_output := os.environ.get("GITHUB_OUTPUT"):
        with Path(github_output).open("a", encoding="utf-8") as handle:
            handle.write(f"runs={len(ids)}\nsource={source}\n")
    print(f"Prepared review-ready history for {len(ids)} run(s) from {source} at {args.output}.")


if __name__ == "__main__":
    if sys.argv[1:2] == ["prepare-ready"]:
        prepare_ready_main(sys.argv[2:])
    else:
        main()
