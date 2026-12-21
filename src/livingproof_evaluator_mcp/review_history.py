# SPDX-License-Identifier: Apache-2.0
"""Assemble a multi-run report history with MCP review offers and stacked revisions."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from collections.abc import Callable, Sequence
from hashlib import sha256
from importlib.metadata import version
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from zipfile import ZipFile

from livingproof_results import rebuild_index

try:
    from livingproof_results_github_actions import history as rga_history
except ModuleNotFoundError as exc:
    if exc.name and exc.name.split(".", 1)[0] == "livingproof_results_github_actions":
        raise RuntimeError(
            "Install livingproof-evaluator-mcp[publisher] to prepare review history "
            "(requires livingproof-results-github-actions>=4.8.0,<5)."
        ) from exc
    raise

from livingproof_evaluator_mcp.report_reviews import OFFER, compose, keeps_original_evidence
from livingproof_evaluator_mcp.review_publication import (
    ORIGINAL,
    RECEIVER,
    RESULTS,
    SITE,
    Store,
)
from livingproof_evaluator_mcp.review_report import write_run_page

Assembler = Callable[[Path, Path], object]

HISTORY_WORKFLOW = rga_history.HISTORY_WORKFLOW
RESULTS_PREFIX = rga_history.RESULTS_PREFIX
DEFAULT_HISTORY_LIMIT = rga_history.DEFAULT_HISTORY_LIMIT
MAX_HISTORY_LIMIT = rga_history.MAX_HISTORY_LIMIT
DEFAULT_BRANCH_HISTORY = rga_history.DEFAULT_BRANCH_HISTORY
FALLBACK_RESULTS = rga_history.FALLBACK_RESULTS
CURRENT_RESULTS = rga_history.CURRENT_RESULTS

HistoryLoader = rga_history.HistoryLoader
ReviewHistoryError = rga_history.HistoryPreparationError
HistoryDownloadError = rga_history.HistoryDownloadError


def _github_token() -> str:
    return (
        os.environ.get("GH_TOKEN", "").strip() or os.environ.get("GITHUB_TOKEN", "").strip() or ""
    )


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


def _validate_reviewed_revision(baseline_run: Any, reviewed_run: Any) -> bool:
    if not keeps_original_evidence(baseline_run, reviewed_run):
        raise ReviewHistoryError(
            "Reviewed revision changed the original automated verdict or evidence."
        )
    return True


def _store_overlay_kwargs(
    store: Store,
    repo: str,
    artifacts: Sequence[dict] | None,
) -> dict[str, Any]:
    """Adapt a legacy Store caller/test double to livingproof-results-github-actions."""
    cached_artifacts = list(artifacts) if artifacts is not None else list(store.artifacts())
    by_id: dict[int, dict] = {}
    for item in cached_artifacts:
        raw_id = item.get("id")
        if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id >= 1:
            existing = by_id.get(raw_id)
            if existing is None or (existing.get("expired") and not item.get("expired")):
                by_id[raw_id] = item
    active_branch = getattr(store, "_default_branch", None) or "__store__"

    def run_fetcher(_owner: str, _repo: str, wf_run_id: int, _token: str) -> dict[str, Any]:
        trusted = store.trusted(wf_run_id, RECEIVER)
        return {
            "path": RECEIVER,
            "event": "workflow_dispatch",
            "head_branch": active_branch,
            "head_repository": {"full_name": repo},
            "status": "completed",
            "conclusion": "success" if trusted else "failure",
        }

    fetch_zip_fn = getattr(store, "fetch_zip", None)

    def zip_fetcher(_owner: str, _repo: str, artifact_id: str, _token: str) -> bytes:
        artifact = by_id[int(artifact_id)]
        if callable(fetch_zip_fn):
            return fetch_zip_fn(artifact)
        if artifact.get("digest"):
            raise ReviewHistoryError(
                "Store implementation must provide fetch_zip() to verify GitHub artifact digests."
            )
        with TemporaryDirectory() as tmp:
            fetched = Path(tmp) / "artifact"
            store.fetch(artifact, fetched)
            if fetched.is_symlink() or any(p.is_symlink() for p in fetched.rglob("*")):
                raise ReviewHistoryError("Unsafe symlink in fetched artifact.")
            buffer = BytesIO()
            with ZipFile(buffer, "w") as archive:
                for entry in sorted(fetched.rglob("*")):
                    if entry.is_file() and not entry.is_symlink():
                        archive.write(entry, entry.relative_to(fetched).as_posix())
            return buffer.getvalue()

    return {
        "default_branch": active_branch,
        "artifacts": cached_artifacts,
        "run_fetcher": run_fetcher,
        "zip_fetcher": zip_fetcher,
    }


def _assemble_review_site(
    overlaid_dir: Path,
    overlay: rga_history.OverlayResult,
    output: Path,
    *,
    public_report_root: str,
    submission_workflow: str,
    assembler: Assembler | None,
    verify_view: bool,
) -> list[str]:
    render = assembler or _default_assembler
    root = public_report_root.rstrip("/")
    overlaid_set = set(overlay.overlaid_runs)
    index_file = overlaid_dir / "index.json"
    index_meta = json.loads(index_file.read_text(encoding="utf-8")) if index_file.is_file() else {}
    with TemporaryDirectory() as directory:
        staged = Path(directory) / "staged"
        (staged / "runs").mkdir(parents=True)
        for run_id in overlay.runs:
            source_dir = overlaid_dir / "runs" / run_id
            target = staged / "runs" / run_id
            if run_id in overlaid_set:
                shutil.copytree(source_dir, target)
            else:
                run_url = f"{root}/run/{run_id}/" if root else f"run/{run_id}/"
                compose(
                    source_dir,
                    target,
                    (),
                    public_run_url=run_url,
                    submission_workflow=submission_workflow,
                )
        rebuild_index(
            staged,
            limit=index_meta.get("limit"),
            source=index_meta.get("source"),
        )
        render(staged, output)
    if verify_view:
        _verify_installed_view(output)
    for run_id in overlay.runs:
        shown = json.loads((output / "runs" / run_id / "run.json").read_bytes())
        write_run_page(output, run_id, shown["verdict"], shown.get("automated_verdict"))
    return overlay.runs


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
    """Overlay accepted review revisions, attach the MCP offer, and assemble the viewer.

    Delegates trusted higher-revision (``r2+``) discovery, paired-artifact checks,
    digest verification, extraction, and snapshot ranking to
    ``livingproof_results_github_actions.history.overlay_revisions``.
    ``original_workflow`` is retained for CLI/API compatibility; only ``r2+``
    revisions from ``submit-review.yml`` are overlaid.
    """
    del original_workflow
    if (
        output.exists()
        or output.is_symlink()
        or output.resolve().is_relative_to(results_dir.resolve())
    ):
        raise ReviewHistoryError("Use a new output directory outside the input results directory.")
    workflow_url = (
        submission_workflow or f"https://github.com/{repo}/actions/workflows/submit-review.yml"
    )
    overlay_kwargs: dict[str, Any] = (
        _store_overlay_kwargs(store, repo, artifacts)
        if store is not None
        else {"artifacts": artifacts}
    )
    with TemporaryDirectory() as directory:
        overlaid_dir = Path(directory) / "overlaid"
        overlay = rga_history.overlay_revisions(
            results_dir,
            overlaid_dir,
            repo=repo,
            token=_github_token(),
            revision_workflow=RECEIVER,
            revision_events=("workflow_dispatch",),
            paired_artifact_prefix=site_prefix.strip() or SITE,
            artifact_prefix=RESULTS,
            revision_validator=_validate_reviewed_revision,
            **overlay_kwargs,
        )
        return _assemble_review_site(
            overlaid_dir,
            overlay,
            output,
            public_report_root=public_report_root,
            submission_workflow=workflow_url,
            assembler=assembler,
            verify_view=verify_view,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--results-dir", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--public-report-root", default="")
    parser.add_argument("--submission-workflow", default="")
    parser.add_argument(
        "--original-workflow",
        default=ORIGINAL,
        help="Deprecated compatibility option (ignored; only r2+ submit-review.yml runs are overlaid).",
    )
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


def select_history_results(
    repo: str,
    work: Path,
    *,
    token: str | None = None,
    fallback_results: Path | None = None,
    current_results: Path | None = None,
    history_workflow: str = HISTORY_WORKFLOW,
    results_prefix: str = RESULTS_PREFIX,
    limit: int = DEFAULT_HISTORY_LIMIT,
    loader: HistoryLoader | None = None,
) -> tuple[Path, str]:
    """Load default-branch Results history via ``livingproof-results-github-actions``.

    Resolves ``GH_TOKEN`` / ``GITHUB_TOKEN`` when ``token`` is omitted so the
    underlying history API receives an explicit token.
    """
    return rga_history.select_history_results(
        repo,
        work,
        token=_github_token() if token is None else token,
        fallback_results=fallback_results,
        current_results=current_results,
        history_workflow=history_workflow,
        results_prefix=results_prefix,
        limit=limit,
        loader=loader,
    )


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

    Delegates default-branch Results history loading, ``current-results`` merging,
    fallback handling, capping, and trusted ``r2+`` revision overlay to
    ``livingproof-results-github-actions``. Attaches the AI Agent offer to every
    unreviewed run and, without ``public_report_root``, fails unless every offer
    is a relative ``run/<id>/`` link with its static run page.
    """
    if output.exists() or output.is_symlink():
        raise ReviewHistoryError("Use a new output directory for the review-ready history.")
    resolved_output = output.resolve()
    for label, path in (
        ("fallback-results", fallback_results),
        ("current-results", current_results),
    ):
        if path is not None and resolved_output.is_relative_to(path.resolve()):
            raise ReviewHistoryError(
                f"Output directory {str(output)!r} must be outside {label} ({str(path)!r})."
            )
    with TemporaryDirectory() as directory:
        results_dir, source = select_history_results(
            repo,
            Path(directory),
            token=_github_token(),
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
    parser.add_argument(
        "--original-workflow",
        default=ORIGINAL,
        help=(
            "Deprecated compatibility option (ignored; --history-workflow selects r1 "
            "and submit-review.yml produces r2+)."
        ),
    )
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
