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
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from hashlib import sha256
from importlib.metadata import version
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from zipfile import ZipFile

from livingproof_results import rebuild_index, run_ids, select_latest_snapshot, verify_run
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

from livingproof_evaluator_mcp.gitlab_ci import (
    GITLAB_DEFAULT_INTAKE_JOB,
    GITLAB_DEFAULT_PRODUCER_JOB,
    GITLAB_DEFAULT_SERVER,
    GITLAB_HISTORY_SOURCE_KIND,
    PROVIDER_GITHUB,
    PROVIDER_GITLAB,
    PROVIDERS,
    GitLabStore,
    _positive_int,
    gitlab_retained_site_dir,
    gitlab_review_artifact_roots,
    gitlab_submission_url,
    load_gitlab_default_branch_history,
    require_provider,
)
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
    snapshot,
)
from livingproof_evaluator_mcp.review_report import write_run_page

Assembler = Callable[[Path, Path], object]


@dataclass(frozen=True)
class _OverlayResult:
    """Summary of runs written by the GitLab revision overlay."""

    runs: list[str]
    overlaid_runs: list[str]
    baseline_runs: list[str]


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


def _read_index_descriptor(results_dir: Path) -> tuple[int | None, dict[str, Any] | None, bool]:
    """Return ``(limit, source, more_available)`` from ``index.json`` when present."""
    index_file = results_dir / "index.json"
    try:
        st = index_file.lstat()
    except FileNotFoundError:
        return None, None, False
    if not stat.S_ISREG(st.st_mode):
        raise ReviewHistoryError(f"Expected regular file for index descriptor: {index_file}")
    try:
        data = json.loads(index_file.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReviewHistoryError(f"Invalid JSON in index descriptor {index_file}: {exc}") from exc
    if not isinstance(data, dict):
        return None, None, False
    raw_limit = data.get("limit")
    parsed_limit = (
        raw_limit
        if isinstance(raw_limit, int) and not isinstance(raw_limit, bool) and raw_limit >= 1
        else None
    )
    raw_source = data.get("source")
    parsed_source = raw_source if isinstance(raw_source, dict) else None
    return parsed_limit, parsed_source, data.get("more_available") is True


def _assemble_review_site(
    overlaid_dir: Path,
    overlay: Any,
    output: Path,
    *,
    public_report_root: str,
    submission_workflow: str,
    assembler: Assembler | None,
    verify_view: bool,
    gitlab_server_url: str | None = None,
    intake_job: str | None = None,
) -> list[str]:
    render = assembler or _default_assembler
    root = public_report_root.rstrip("/")
    overlaid = set(overlay.overlaid_runs)
    in_limit, in_source, in_more = _read_index_descriptor(overlaid_dir)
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
                        gitlab_server_url=gitlab_server_url,
                        intake_job=intake_job,
                    )
        effective_more = (
            True if (in_more and in_limit is not None and len(overlay.runs) >= in_limit) else None
        )
        rebuild_index(staged, limit=in_limit, source=in_source, more_available=effective_more)
        render(staged, output)
    if verify_view:
        _verify_installed_view(output)
    for run_id in overlay.runs:
        shown = json.loads((output / "runs" / run_id / "run.json").read_bytes())
        write_run_page(output, run_id, shown["verdict"], shown.get("automated_verdict"))
    return list(overlay.runs)


def _overlay_gitlab_revisions(
    results_dir: Path,
    output_dir: Path,
    *,
    store: Any,
    intake_job: str,
    artifact_prefix: str = RESULTS,
    paired_artifact_prefix: str = SITE,
    artifacts: Sequence[dict] | None = None,
) -> _OverlayResult:
    """Overlay trusted higher revisions from GitLab CI manual intake job artifacts."""
    baseline_ids = list(run_ids(results_dir))
    baselines = {run_id: verify_run(results_dir / "runs" / run_id) for run_id in baseline_ids}
    (output_dir / "runs").mkdir(parents=True)
    listed = list(artifacts) if artifacts is not None else list(store.artifacts(intake_job))
    pattern = re.compile(rf"{re.escape(artifact_prefix)}([0-9a-f-]+)-r([2-9][0-9]*|[1-9][0-9]+)")
    candidates_by_run: dict[str, dict[Any, Path]] = {}
    overlaid: list[str] = []

    with TemporaryDirectory() as tmp:
        download_root = Path(tmp) / "downloads"
        download_root.mkdir()
        for entry in listed:
            if entry.get("expired"):
                continue
            artifact_id = _positive_int(entry.get("id"))
            run_meta = entry.get("workflow_run") or {}
            run_job_id = _positive_int(run_meta.get("id")) if "id" in run_meta else artifact_id
            if artifact_id is None or run_job_id != artifact_id:
                raise ReviewHistoryError("GitLab artifact ID does not match its workflow_run ID.")
            if not store.trusted(artifact_id, intake_job):
                continue
            extracted = download_root / str(artifact_id)
            try:
                store.fetch(entry, extracted)
            except (FileNotFoundError, OSError, TypeError, ValueError) as exc:
                raise HistoryDownloadError(
                    f"GitLab review artifact for job {artifact_id} could not be downloaded: {exc}"
                ) from exc
            for root in gitlab_review_artifact_roots(extracted):
                for child in sorted(root.iterdir()):
                    if not child.is_dir():
                        continue
                    match = pattern.fullmatch(child.name)
                    if not match:
                        continue
                    run_id, rank = match.group(1), int(match.group(2))
                    baseline = baselines.get(run_id)
                    if baseline is None:
                        continue
                    saved = child / "runs" / run_id
                    candidate = verify_run(saved)
                    state = snapshot(saved)
                    if (state.run_id, state.revision) != (run_id, rank):
                        raise ReviewHistoryError(
                            "GitLab revision artifact does not match its verified Results manifest."
                        )
                    site_dir = gitlab_retained_site_dir(root, run_id, rank, paired_artifact_prefix)
                    if site_dir is None:
                        site_dir = root / f"{paired_artifact_prefix}{run_id}-r{rank}"
                    site_run = site_dir / run_id / "runs" / run_id
                    site_receipts = site_dir / "_receipts"
                    if (
                        site_dir.is_symlink()
                        or not site_dir.is_dir()
                        or not (site_run / "run.json").is_file()
                        or snapshot(site_run) != state
                        or site_receipts.is_symlink()
                        or not site_receipts.is_dir()
                        or any(path.is_symlink() for path in site_receipts.rglob("*"))
                    ):
                        raise ReviewHistoryError(
                            f"Accepted GitLab snapshot {child.name} has no matching retained report."
                        )
                    baseline_revision = baseline.manifest.get("revision", 1)
                    if rank < baseline_revision:
                        continue
                    if rank > baseline_revision:
                        _validate_reviewed_revision(baseline, candidate)
                    candidates_by_run.setdefault(run_id, {})[state] = saved

        for run_id in baseline_ids:
            target = output_dir / "runs" / run_id
            found = candidates_by_run.get(run_id)
            if found:
                baseline_state = snapshot(results_dir / "runs" / run_id)
                winner = select_latest_snapshot(run_id, [baseline_state, *found])
                if winner != baseline_state:
                    shutil.copytree(found[winner], target)
                    overlaid.append(run_id)
                    continue
            shutil.copytree(results_dir / "runs" / run_id, target)

    in_limit, in_source, in_more = _read_index_descriptor(results_dir)
    source = in_source
    if source is None:
        default_branch = getattr(store, "default_branch", None)
        repo_name = getattr(store, "repo", None)
        if callable(default_branch) and isinstance(repo_name, str) and repo_name:
            try:
                branch = default_branch()
            except (OSError, TypeError, ValueError, RuntimeError) as exc:
                raise ReviewHistoryError(
                    f"Could not determine GitLab default branch: {exc}"
                ) from exc
            if isinstance(branch, str) and branch:
                source = {
                    "kind": GITLAB_HISTORY_SOURCE_KIND,
                    "location": repo_name,
                    "ref": branch,
                }
    effective_more = (
        True if (in_more and in_limit is not None and len(baseline_ids) >= in_limit) else None
    )
    rebuild_index(
        output_dir,
        limit=in_limit,
        source=source,
        more_available=effective_more,
    )
    return _OverlayResult(
        runs=list(baseline_ids),
        overlaid_runs=overlaid,
        baseline_runs=list(baseline_ids),
    )


def _gitlab_store_from_options(
    repo: str,
    *,
    gitlab_server_url: str,
    api_v4_url: str,
    project_id: str,
    default_branch: str,
    intake_job: str,
    producer_job: str,
) -> GitLabStore:
    return GitLabStore(
        repo,
        server_url=gitlab_server_url or GITLAB_DEFAULT_SERVER,
        api_v4_url=api_v4_url or None,
        project_id=project_id or None,
        default_branch=default_branch or None,
        intake_job=intake_job or GITLAB_DEFAULT_INTAKE_JOB,
        producer_job=producer_job or GITLAB_DEFAULT_PRODUCER_JOB,
    )


def prepare_history(
    results_dir: Path,
    output: Path,
    *,
    repo: str,
    public_report_root: str = "",
    submission_workflow: str = "",
    original_workflow: str = ORIGINAL,
    site_prefix: str = SITE,
    store: Any | None = None,
    artifacts: Sequence[dict] | None = None,
    assembler: Assembler | None = None,
    verify_view: bool = True,
    provider: str = PROVIDER_GITHUB,
    gitlab_server_url: str = "",
    api_v4_url: str = "",
    project_id: str = "",
    default_branch: str = "",
    intake_job: str = "",
    producer_job: str = "",
) -> list[str]:
    """Overlay accepted review revisions, attach the MCP offer, and assemble the viewer.

    For GitHub (default), trusted r2+ discovery from submit-review.yml runs, the
    retained site_prefix companion check, digest checks, safe extraction, and
    revision ranking are delegated to livingproof_results_github_actions.history.
    For GitLab (``provider='gitlab'``), trusted r2+ discovery uses GitLab CI
    pipeline job history via :class:`GitLabStore` without requiring GitHub CLI.
    original_workflow is kept for CLI and API compatibility: only r2+
    revisions were ever overlaid, so revision 1 trust never affected the result.
    """
    del original_workflow
    resolved_provider = require_provider(provider)
    if (
        output.exists()
        or output.is_symlink()
        or output.resolve().is_relative_to(results_dir.resolve())
    ):
        raise ValueError("Use a new output directory outside the input results directory.")
    ids = list(run_ids(results_dir))
    if not ids:
        raise ValueError("No saved runs found in the input results directory.")

    if resolved_provider == PROVIDER_GITLAB:
        resolved_server = gitlab_server_url or getattr(store, "server_url", GITLAB_DEFAULT_SERVER)
        resolved_intake = intake_job or getattr(store, "intake_job", GITLAB_DEFAULT_INTAKE_JOB)
        resolved_producer = producer_job or getattr(
            store, "producer_job", GITLAB_DEFAULT_PRODUCER_JOB
        )
        workflow_url = submission_workflow or gitlab_submission_url(
            repo, server_url=resolved_server
        )
        gitlab_store = store or _gitlab_store_from_options(
            repo,
            gitlab_server_url=resolved_server,
            api_v4_url=api_v4_url,
            project_id=project_id,
            default_branch=default_branch,
            intake_job=resolved_intake,
            producer_job=resolved_producer,
        )
        with TemporaryDirectory() as directory:
            overlaid_dir = Path(directory) / "overlaid"
            overlay = _overlay_gitlab_revisions(
                results_dir,
                overlaid_dir,
                store=gitlab_store,
                intake_job=resolved_intake,
                artifact_prefix=RESULTS,
                paired_artifact_prefix=site_prefix,
                artifacts=artifacts,
            )
            return _assemble_review_site(
                overlaid_dir,
                overlay,
                output,
                public_report_root=public_report_root,
                submission_workflow=workflow_url,
                assembler=assembler,
                verify_view=verify_view,
                gitlab_server_url=resolved_server,
                intake_job=resolved_intake,
            )

    shared = _shared_history()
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
    parser.add_argument("--provider", choices=PROVIDERS, default=PROVIDER_GITHUB)
    parser.add_argument("--gitlab-server-url", default="")
    parser.add_argument("--api-v4-url", default="")
    parser.add_argument("--project-id", default="")
    parser.add_argument("--default-branch", default="")
    parser.add_argument("--intake-job", default="")
    parser.add_argument("--producer-job", default="")
    args = parser.parse_args()
    ids = prepare_history(
        args.results_dir,
        args.output,
        repo=args.repo,
        public_report_root=args.public_report_root,
        submission_workflow=args.submission_workflow,
        original_workflow=args.original_workflow,
        site_prefix=args.site_prefix,
        provider=args.provider,
        gitlab_server_url=args.gitlab_server_url,
        api_v4_url=args.api_v4_url,
        project_id=args.project_id,
        default_branch=args.default_branch,
        intake_job=args.intake_job,
        producer_job=args.producer_job,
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


def _select_gitlab_history_results(
    repo: str,
    work: Path,
    *,
    fallback_results: Path | None,
    current_results: Path | None,
    history_workflow: str,
    results_prefix: str,
    limit: int,
    loader: HistoryLoader | None,
    store: Any | None,
    gitlab_server_url: str,
    api_v4_url: str,
    project_id: str,
    default_branch: str,
    intake_job: str,
    producer_job: str,
) -> tuple[Path, str]:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_HISTORY_LIMIT:
        raise ReviewHistoryError(f"History limit must be between 1 and {MAX_HISTORY_LIMIT}.")
    if current_results is not None and fallback_results is not None:
        raise ReviewHistoryError("Pass either current_results or fallback_results, not both.")
    resolved_server = gitlab_server_url or getattr(store, "server_url", GITLAB_DEFAULT_SERVER)
    resolved_intake = intake_job or getattr(store, "intake_job", GITLAB_DEFAULT_INTAKE_JOB)
    target_job = (
        producer_job
        or getattr(store, "producer_job", "")
        or (history_workflow if history_workflow != HISTORY_WORKFLOW else "")
        or GITLAB_DEFAULT_PRODUCER_JOB
    )
    history_dir = work / "history"
    loaded = False
    source = None
    try:
        if loader is not None:
            loader(repo, history_dir, workflow=target_job, prefix=results_prefix, limit=limit)
        else:
            gitlab_store = store or _gitlab_store_from_options(
                repo,
                gitlab_server_url=resolved_server,
                api_v4_url=api_v4_url,
                project_id=project_id,
                default_branch=default_branch,
                intake_job=resolved_intake,
                producer_job=target_job,
            )
            result = load_gitlab_default_branch_history(
                gitlab_store,
                history_dir,
                job_name=target_job,
                prefix=results_prefix,
                limit=limit,
            )
            source = result.get("source")
    except FileNotFoundError:
        loaded = False
    except RuntimeError as exc:
        raise HistoryDownloadError(str(exc)) from exc
    except (OSError, TypeError, ValueError) as exc:
        raise ReviewHistoryError(str(exc)) from exc
    else:
        loaded = (history_dir / "runs").is_dir() and bool(list(run_ids(history_dir)))

    hist_source: dict[str, Any] | None = None
    hist_more = False
    if loaded:
        _, hist_source, hist_more = _read_index_descriptor(history_dir)
        if source is None:
            source = hist_source
        if source is None:
            branch_fn = getattr(store, "default_branch", None)
            if callable(branch_fn):
                try:
                    branch = branch_fn()
                except RuntimeError as exc:
                    raise HistoryDownloadError(str(exc)) from exc
                except (OSError, TypeError, ValueError) as exc:
                    raise ReviewHistoryError(str(exc)) from exc
                if isinstance(branch, str) and branch:
                    source = {
                        "kind": GITLAB_HISTORY_SOURCE_KIND,
                        "location": repo,
                        "ref": branch,
                    }

    if current_results is not None:
        current_ids = list(run_ids(current_results))
        if not current_ids:
            raise ReviewHistoryError(
                f"current-results {str(current_results)!r} holds no saved runs."
            )
        merged = work / "merged-results"
        (merged / "runs").mkdir(parents=True)
        current_set = set(current_ids)
        if loaded:
            for run_id in run_ids(history_dir):
                if run_id not in current_set:
                    shutil.copytree(history_dir / "runs" / run_id, merged / "runs" / run_id)
        for run_id in current_ids:
            shutil.copytree(current_results / "runs" / run_id, merged / "runs" / run_id)
        all_ids = sorted(run_ids(merged))
        dropped = len(all_ids) > limit
        if dropped:
            for old_id in all_ids[:-limit]:
                shutil.rmtree(merged / "runs" / old_id)
        kept_count = min(len(all_ids), limit)
        effective_more = (
            True if (dropped or (loaded and hist_more and kept_count >= limit)) else None
        )
        rebuild_index(
            merged,
            limit=limit,
            source=source if loaded else None,
            more_available=effective_more,
        )
        return merged, DEFAULT_BRANCH_HISTORY if loaded else CURRENT_RESULTS

    if loaded:
        all_ids = sorted(run_ids(history_dir))
        if len(all_ids) > limit:
            for old_id in all_ids[:-limit]:
                shutil.rmtree(history_dir / "runs" / old_id)
            rebuild_index(history_dir, limit=limit, source=source, more_available=True)
        return history_dir, DEFAULT_BRANCH_HISTORY

    if fallback_results is not None:
        fallback_ids = list(run_ids(fallback_results))
        if not fallback_ids:
            raise ReviewHistoryError(
                f"fallback-results {str(fallback_results)!r} holds no saved runs."
            )
        return fallback_results, FALLBACK_RESULTS

    raise ReviewHistoryError(
        f"No default-branch GitLab history found for job {target_job!r} in {repo}."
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
    provider: str = PROVIDER_GITHUB,
    store: Any | None = None,
    gitlab_server_url: str = "",
    api_v4_url: str = "",
    project_id: str = "",
    default_branch: str = "",
    intake_job: str = "",
    producer_job: str = "",
) -> tuple[Path, str]:
    """Load the default-branch Results history, or use the allowed fallback.

    For GitHub (default), delegates to
    livingproof_results_github_actions.history.select_history_results. For
    GitLab (``provider='gitlab'``), reads default-branch pipeline artifacts
    through :class:`GitLabStore` (excluding merge request pipelines).
    """
    resolved_provider = require_provider(provider)
    if resolved_provider == PROVIDER_GITLAB:
        return _select_gitlab_history_results(
            repo,
            work,
            fallback_results=fallback_results,
            current_results=current_results,
            history_workflow=history_workflow,
            results_prefix=results_prefix,
            limit=limit,
            loader=loader,
            store=store,
            gitlab_server_url=gitlab_server_url,
            api_v4_url=api_v4_url,
            project_id=project_id,
            default_branch=default_branch,
            intake_job=intake_job,
            producer_job=producer_job,
        )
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
    store: Any | None = None,
    artifacts: Sequence[dict] | None = None,
    assembler: Assembler | None = None,
    verify_view: bool = True,
    provider: str = PROVIDER_GITHUB,
    gitlab_server_url: str = "",
    api_v4_url: str = "",
    project_id: str = "",
    default_branch: str = "",
    intake_job: str = "",
    producer_job: str = "",
) -> tuple[list[str], str]:
    """Prepare the review-ready history a consumer workflow or pipeline publishes.

    Loads the default-branch Results history of history_workflow (up to
    limit runs), falling back to fallback_results only when that history does
    not exist yet and the caller supplied it. With current_results, the Results
    this run just saved are merged into that history (or used alone when no
    history exists yet) without changing the caller's directory. Overlays
    accepted review revisions, attaches the AI Agent offer to every run, and,
    without public_report_root, fails unless every offer is a relative
    run/<id>/ link with its static run page.
    """
    resolved_provider = require_provider(provider)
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
            provider=resolved_provider,
            store=store,
            gitlab_server_url=gitlab_server_url,
            api_v4_url=api_v4_url,
            project_id=project_id,
            default_branch=default_branch,
            intake_job=intake_job,
            producer_job=producer_job,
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
            provider=resolved_provider,
            gitlab_server_url=gitlab_server_url,
            api_v4_url=api_v4_url,
            project_id=project_id,
            default_branch=default_branch,
            intake_job=intake_job,
            producer_job=producer_job,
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
    parser.add_argument("--provider", choices=PROVIDERS, default=PROVIDER_GITHUB)
    parser.add_argument("--gitlab-server-url", default="")
    parser.add_argument("--api-v4-url", default="")
    parser.add_argument("--project-id", default="")
    parser.add_argument("--default-branch", default="")
    parser.add_argument("--intake-job", default="")
    parser.add_argument("--producer-job", default="")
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
            provider=args.provider,
            gitlab_server_url=args.gitlab_server_url,
            api_v4_url=args.api_v4_url,
            project_id=args.project_id,
            default_branch=args.default_branch,
            intake_job=args.intake_job,
            producer_job=args.producer_job,
        )
    except (OSError, TypeError, ValueError, KeyError, RuntimeError) as exc:
        print(f"::error::Could not prepare the review-ready history: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    output_file = (
        os.environ.get("REVIEW_OUTPUT") or os.environ.get("GITHUB_OUTPUT")
        if args.provider == PROVIDER_GITLAB
        else os.environ.get("GITHUB_OUTPUT")
    )
    if output_file:
        with Path(output_file).open("a", encoding="utf-8") as handle:
            handle.write(f"runs={len(ids)}\nsource={source}\n")
    print(f"Prepared review-ready history for {len(ids)} run(s) from {source} at {args.output}.")


if __name__ == "__main__":
    if sys.argv[1:2] == ["prepare-ready"]:
        prepare_ready_main(sys.argv[2:])
    else:
        main()
