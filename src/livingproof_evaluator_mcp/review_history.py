# SPDX-License-Identifier: Apache-2.0
"""Assemble a multi-run report history with MCP review offers and stacked revisions.

Generic default-branch history loading, producer filtering, fallback/capping,
``current-results`` merging, and the trusted higher-revision overlay live in
``livingproof_results_github_actions.history``; this module keeps only the
MCP-specific review-offer composition, run pages, and offer checks.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from hashlib import sha256
from importlib.metadata import version
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from zipfile import ZipFile

from livingproof_results import rebuild_index, run_ids, verify_run
from livingproof_results.run import write_json_atomic

try:
    from livingproof_results_github_actions import history as rga_history
except ModuleNotFoundError as exc:  # pragma: no cover - depends on the install extras
    if (exc.name or "").split(".", 1)[0] != "livingproof_results_github_actions":
        raise
    rga_history = None  # type: ignore[assignment]
    _IMPORT_ERROR: ModuleNotFoundError | None = exc
else:
    _IMPORT_ERROR = None

from livingproof_evaluator_mcp.report_reviews import (
    OFFER,
    _public_url,
    compose,
    keeps_original_evidence,
)
from livingproof_evaluator_mcp.review_publication import (
    ORIGINAL,
    RECEIVER,
    RESULTS,
    SITE,
    Store,
)
from livingproof_evaluator_mcp.review_report import write_run_page

Assembler = Callable[[Path, Path], object]


class ReviewHistoryError(ValueError):
    """A review-ready history could not be prepared or failed its offer check."""


def _shared_history() -> Any:
    """Return the shared history module, or explain which extra installs it."""
    if rga_history is None:
        raise ReviewHistoryError(
            "Preparing review history requires livingproof-results-github-actions>=4.8.4; "
            "install livingproof-evaluator-mcp[publisher]."
        ) from _IMPORT_ERROR
    return rga_history


def _github_token() -> str:
    return os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""


def _revision_token() -> str:
    """Keep the local GitHub CLI login supported for the raw shared adapter."""
    token = _github_token()
    if token:
        return token
    message = "GitHub authentication required: set GH_TOKEN or GITHUB_TOKEN, or log in with gh."
    try:
        result = subprocess.run(
            ["gh", "auth", "token", "--hostname", "github.com"],
            check=True,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError, UnicodeError):
        # CLI output and exception details may contain credentials.
        raise ReviewHistoryError(message) from None
    token = result.stdout.strip()
    if (
        not token
        or not token.isascii()
        or not token.isprintable()
        or any(char.isspace() for char in token)
    ):
        raise ReviewHistoryError(message)
    return token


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
    store: Any, repo: str, artifacts: Sequence[dict] | None
) -> dict[str, Any]:
    """Route revision lookups for an injected Store (or test double) through that store.

    Store.trusted decides trust, exactly as before the shared overlay was adopted,
    and Store.fetch downloads and verifies each artifact. The shared overlay reads
    zip bytes, so a store without fetch_zip is served by re-zipping what it fetched;
    Store.fetch has already checked the GitHub digest, so the re-zipped copy is not
    checked against it again.
    """
    listed = list(artifacts) if artifacts is not None else list(store.artifacts())
    branch = getattr(store, "_default_branch", None) or "__store__"

    def run_fetcher(_owner: str, _repo: str, workflow_run_id: int, _token: str) -> dict[str, Any]:
        trusted = bool(store.trusted(workflow_run_id, RECEIVER))
        return {
            "path": RECEIVER,
            "event": "workflow_dispatch",
            "head_branch": branch,
            "head_repository": {"full_name": repo},
            "status": "completed",
            "conclusion": "success" if trusted else "failure",
        }

    fetch_zip = getattr(store, "fetch_zip", None)
    by_id = {item.get("id"): item for item in listed}
    passed: list[dict] = []
    for item in listed:
        if not callable(fetch_zip) and item.get("digest"):
            item = {key: value for key, value in item.items() if key != "digest"}
        passed.append(item)

    def zip_fetcher(_owner: str, _repo: str, artifact_id: str, _token: str) -> bytes:
        artifact = by_id[int(artifact_id)]
        if callable(fetch_zip):
            return fetch_zip(artifact)
        with TemporaryDirectory() as tmp:
            fetched = Path(tmp) / "artifact"
            store.fetch(artifact, fetched)
            if fetched.is_symlink() or any(path.is_symlink() for path in fetched.rglob("*")):
                raise ReviewHistoryError("Unsafe symlink in fetched artifact.")
            buffer = BytesIO()
            with ZipFile(buffer, "w") as archive:
                for entry in sorted(fetched.rglob("*")):
                    if entry.is_file():
                        archive.write(entry, entry.relative_to(fetched).as_posix())
            return buffer.getvalue()

    return {
        "default_branch": branch,
        "artifacts": passed,
        "run_fetcher": run_fetcher,
        "zip_fetcher": zip_fetcher,
    }


def _stage_saved_review_offer(source_dir: Path, target: Path, run_url: str) -> bool:
    """Keep a verified saved review; bind its offer to this render's run page."""
    source = verify_run(source_dir)
    manifest = source.manifest
    if not any(entry["id"] == OFFER for entry in manifest["evaluators"]):
        return False
    if manifest.get("revision", 1) < 2 or not any(
        entry["id"].startswith("human-review-") for entry in manifest["evaluators"]
    ):
        raise ReviewHistoryError("Use the original Results run, not a previously composed copy.")

    offer = f"evaluators/{OFFER}/output/offer.json"
    source.artifact(offer)  # Require this file to be covered by the verified Results manifest.
    run_url = _public_url(run_url, source.id)
    shutil.copytree(source_dir, target)
    output = target / offer
    old_payload = json.loads(output.read_bytes())
    if not isinstance(old_payload, dict) or "run_url" not in old_payload:
        raise ReviewHistoryError("The saved AI Agent offer is not valid.")
    if old_payload["run_url"] != run_url:
        old_payload["run_url"] = run_url
        write_json_atomic(output, old_payload)
        data = output.read_bytes()
        for entry in manifest["artifacts"]:
            if entry["path"] == offer:
                entry.update(size_bytes=len(data), sha256=sha256(data).hexdigest())
                break
        write_json_atomic(target / "run.json", manifest)
        verify_run(target)
    return True


def _assemble_review_site(
    overlaid_dir: Path,
    overlay: Any,
    output: Path,
    *,
    public_report_root: str,
    submission_workflow: str,
    assembler: Assembler | None,
    verify_view: bool,
) -> list[str]:
    render = assembler or _default_assembler
    root = public_report_root.rstrip("/")
    overlaid = set(overlay.overlaid_runs)
    with TemporaryDirectory() as directory:
        staged = Path(directory) / "staged"
        (staged / "runs").mkdir(parents=True)
        for run_id in overlay.runs:
            source_dir = overlaid_dir / "runs" / run_id
            target = staged / "runs" / run_id
            if run_id in overlaid:
                shutil.copytree(source_dir, target)
            else:
                run_url = f"{root}/run/{run_id}/" if root else f"run/{run_id}/"
                if not _stage_saved_review_offer(source_dir, target, run_url):
                    compose(
                        source_dir,
                        target,
                        (),
                        public_run_url=run_url,
                        submission_workflow=submission_workflow,
                    )
        rebuild_index(staged)
        render(staged, output)
    if verify_view:
        _verify_installed_view(output)
    for run_id in overlay.runs:
        shown = json.loads((output / "runs" / run_id / "run.json").read_bytes())
        write_run_page(output, run_id, shown["verdict"], shown.get("automated_verdict"))
    return list(overlay.runs)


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

    Trusted r2+ discovery from submit-review.yml runs, the retained
    site_prefix companion check, digest checks, safe extraction, and revision
    ranking are delegated to livingproof_results_github_actions.history.
    original_workflow is kept for CLI and API compatibility: only r2+
    revisions were ever overlaid, so revision 1 trust never affected the result.
    """
    del original_workflow
    shared = _shared_history()
    if (
        output.exists()
        or output.is_symlink()
        or output.resolve().is_relative_to(results_dir.resolve())
    ):
        raise ValueError("Use a new output directory outside the input results directory.")
    ids = list(run_ids(results_dir))
    if not ids:
        raise ValueError("No saved runs found in the input results directory.")
    workflow_url = (
        submission_workflow or f"https://github.com/{repo}/actions/workflows/submit-review.yml"
    )
    # Use the shared workflow-scoped discovery by default. Keep explicit
    # Store or artifact injection compatible with existing API callers.
    overlay_kwargs = (
        _store_overlay_kwargs(store if store is not None else Store(repo), repo, artifacts)
        if store is not None or artifacts is not None
        else {}
    )
    with TemporaryDirectory() as directory:
        overlaid_dir = Path(directory) / "overlaid"
        overlay = shared.overlay_revisions(
            results_dir,
            overlaid_dir,
            repo=repo,
            token=_github_token() if overlay_kwargs else _revision_token(),
            revision_workflow=RECEIVER,
            revision_events=("workflow_dispatch",),
            paired_artifact_prefix=site_prefix,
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

if rga_history is None:  # pragma: no cover - depends on the install extras

    class HistoryDownloadError(ReviewHistoryError):
        """A history artifact that GitHub listed could not be downloaded."""

else:
    ReviewHistoryError = rga_history.HistoryPreparationError  # type: ignore[misc,assignment]
    HistoryDownloadError = rga_history.HistoryDownloadError  # type: ignore[misc,assignment]


def _load_default_branch_history(
    repo: str,
    output: Path,
    *,
    workflow: str,
    prefix: str,
    limit: int,
) -> None:
    """Load completed default-branch history through the shared implementation."""
    _shared_history().load_default_branch_history(
        repo,
        output,
        token=_github_token(),
        workflow=workflow,
        prefix=prefix,
        limit=limit,
        notify_legacy=lambda message: print(message, file=sys.stderr),
    )


def _successful_producers_only(fetch: Callable[[str, str], Any]) -> Callable[[str, str], Any]:
    """Shared producer filter: completed, successful runs only, page length preserved."""
    return _shared_history().successful_producers_only(fetch)


def _download_listed_artifact(adapter: Any, owner: str, repo: str, artifact_id: str, token: str):
    """Download an artifact GitHub listed; its failure is never a missing history."""
    return _shared_history()._download_listed_artifact(
        owner, repo, artifact_id, token, zip_fetcher=adapter.download_artifact_zip
    )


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

    Delegates to livingproof_results_github_actions.history.select_history_results:
    completed successful producer runs only, the extra limit + 1 run dropped,
    current_results merged in (winning on repeated run IDs, never modified) or
    used alone when no history exists yet, fallback_results used only when
    history is missing and current_results is omitted, and a listed artifact
    that cannot be downloaded raised as HistoryDownloadError instead of
    falling back.
    """
    return _shared_history().select_history_results(
        repo,
        work,
        token=_github_token(),
        fallback_results=fallback_results,
        current_results=current_results,
        history_workflow=history_workflow,
        results_prefix=results_prefix,
        limit=limit,
        loader=loader or _load_default_branch_history,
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

    Loads the default-branch Results history of history_workflow (up to
    limit runs) through livingproof-results-github-actions, falling back
    to fallback_results only when that history does not exist yet and the
    caller supplied it. With current_results, the Results this run just saved
    are merged into that history (or used alone when no history exists yet)
    without changing the caller's directory. Overlays accepted review revisions,
    attaches the AI Agent offer to every run, and, without
    public_report_root, fails unless every offer is a relative
    run/<id>/ link with its static run page.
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
