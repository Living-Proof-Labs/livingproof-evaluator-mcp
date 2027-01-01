# SPDX-License-Identifier: Apache-2.0
"""GitLab CI provenance validation, submission URLs, and artifact access."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from hashlib import file_digest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from zipfile import ZipFile

PROVIDER_GITHUB = "github"
PROVIDER_GITLAB = "gitlab"
PROVIDERS = (PROVIDER_GITHUB, PROVIDER_GITLAB)

GITLAB_DEFAULT_SERVER = "https://gitlab.com"
GITLAB_DEFAULT_INTAKE_JOB = "submit-review"
GITLAB_DEFAULT_PRODUCER_JOB = "verify-and-report"
GITLAB_HISTORY_SOURCE_KIND = "gitlab-ci-artifacts"
GITLAB_ALLOWED_PIPELINE_SOURCES = frozenset({"push", "web", "api"})
GITLAB_INTAKE_PIPELINE_SOURCES = frozenset({"api"})
MAX_HISTORY_LIMIT = 20
_MAX_API_PAGES = 20
_MAX_ARTIFACT_BYTES = 256 * 1024 * 1024
_MAX_JSON_BYTES = 16 * 1024 * 1024
_MAX_ZIP_ENTRIES = 10_000
_MAX_ZIP_FILE_BYTES = 128 * 1024 * 1024
_MAX_ZIP_TOTAL_BYTES = 512 * 1024 * 1024
_ZIP_CHUNK_BYTES = 64 * 1024

_ID = re.compile(r"[1-9][0-9]*")
_SEGMENT = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,254})")
_JOB_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._:/-]{0,127}")
_GITHUB_SUBMISSION_URL = re.compile(
    r"https://github\.com/([A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+)"
    r"/actions/workflows/submit-review\.yml"
)
_SHA = re.compile(r"[0-9a-fA-F]{40,64}")
_GID_PROJECT = re.compile(r"gid://gitlab/Project/([1-9][0-9]*)")
_GID_PIPELINE = re.compile(r"gid://gitlab/Ci::Pipeline/([1-9][0-9]*)")
_GID_BUILD = re.compile(r"gid://gitlab/Ci::Build/([1-9][0-9]*)")
_GID_USER = re.compile(r"gid://gitlab/User/([1-9][0-9]*)")

_PIPELINE_JOB_FLAGS_QUERY = """
query($path: ID!, $pipelineId: CiPipelineID!, $after: String) {
  project(fullPath: $path) {
    id
    fullPath
    pipeline(id: $pipelineId) {
      id
      sha
      ref
      source
      user { id username }
      jobs(first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes { id name status manualJob retried userId }
      }
    }
  }
}
"""


def require_provider(provider: str) -> str:
    """Validate an explicit provider name instead of silently defaulting to GitHub."""
    if provider not in PROVIDERS:
        raise ValueError(
            f"Unsupported provider {provider!r}; expected one of {', '.join(PROVIDERS)}."
        )
    return provider


def detect_provider(context: Mapping[str, str] | None = None) -> str:
    """Return ``gitlab`` inside a GitLab CI job, otherwise ``github``."""
    env = os.environ if context is None else context
    return PROVIDER_GITLAB if env.get("GITLAB_CI") == "true" else PROVIDER_GITHUB


def _has_unsafe_url_chars(value: str) -> bool:
    return any(c.isspace() or c == "\\" or not c.isprintable() for c in value)


def validate_gitlab_server_url(url: str) -> str:
    """Validate an HTTPS GitLab server origin without path, query, or fragment."""
    if (
        not isinstance(url, str)
        or not url
        or _has_unsafe_url_chars(url)
        or "?" in url
        or "#" in url
        or url.endswith("/")
    ):
        raise ValueError(
            "Specify an HTTPS GitLab server origin such as https://gitlab.com "
            "(no trailing slash, path, query, or fragment)."
        )
    parsed = urllib.parse.urlsplit(url)
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("Specify a valid port in the HTTPS GitLab server origin.") from exc
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(
            "Specify an HTTPS GitLab server origin such as https://gitlab.com "
            "(no trailing slash, path, query, or fragment)."
        )
    return url


def _valid_gitlab_segment(segment: str) -> bool:
    return (
        bool(_SEGMENT.fullmatch(segment))
        and ".." not in segment
        and not segment.endswith((".", ".git", ".atom"))
    )


def validate_gitlab_project_path(path: str) -> str:
    """Validate a GitLab project path including optional nested subgroups."""
    if not isinstance(path, str) or not path or _has_unsafe_url_chars(path):
        raise ValueError(
            "Specify a GitLab project path such as group/project or group/subgroup/project."
        )
    segments = path.split("/")
    if len(segments) < 2 or not all(_valid_gitlab_segment(part) for part in segments):
        raise ValueError(
            "Specify a GitLab project path such as group/project or group/subgroup/project."
        )
    return path


def valid_gitlab_username(username: str) -> bool:
    """Return True when ``username`` matches a safe GitLab username."""
    return isinstance(username, str) and _valid_gitlab_segment(username)


def valid_gitlab_job_name(name: str) -> bool:
    """Return True when ``name`` is a safe, non-empty GitLab CI job name."""
    return (
        isinstance(name, str)
        and bool(_JOB_NAME.fullmatch(name))
        and not name.endswith(" ")
        and ".." not in name
        and "//" not in name
        and all(ch.isprintable() for ch in name)
    )


def gitlab_submission_url(
    project_path: str,
    *,
    server_url: str = GITLAB_DEFAULT_SERVER,
    pipeline_id: str | int | None = None,
) -> str:
    """Build the canonical HTTPS GitLab pipeline URL for the review intake job."""
    origin = validate_gitlab_server_url(server_url)
    path = validate_gitlab_project_path(project_path)
    if pipeline_id is None:
        return f"{origin}/{path}/-/pipelines/new"
    target = str(pipeline_id)
    if isinstance(pipeline_id, bool) or not _ID.fullmatch(target):
        raise ValueError("Specify a positive integer GitLab pipeline ID or omit it.")
    return f"{origin}/{path}/-/pipelines/{target}"


def parse_submission_url(url: str, *, gitlab_server_url: str | None = None) -> dict[str, str]:
    """Parse a configured GitHub workflow URL or GitLab review pipeline URL."""
    if not isinstance(url, str) or not url or _has_unsafe_url_chars(url):
        raise ValueError(
            "Specify an HTTPS GitHub URL for the report owner's submit-review.yml "
            "or a GitLab review pipeline URL."
        )
    if match := _GITHUB_SUBMISSION_URL.fullmatch(url):
        return {
            "provider": PROVIDER_GITHUB,
            "server_url": "https://github.com",
            "repository": match.group(1),
            "url": url,
        }
    origin = (
        validate_gitlab_server_url(gitlab_server_url)
        if gitlab_server_url
        else GITLAB_DEFAULT_SERVER
    )
    prefix = origin + "/"
    if url.startswith(prefix) and "?" not in url and "#" not in url:
        rest = url[len(prefix) :]
        parts = rest.split("/-/pipelines/")
        if len(parts) == 2:
            project_path, target = parts
            try:
                validate_gitlab_project_path(project_path)
            except ValueError:
                pass
            else:
                if target == "new" or _ID.fullmatch(target):
                    result = {
                        "provider": PROVIDER_GITLAB,
                        "server_url": origin,
                        "repository": project_path,
                        "url": url,
                    }
                    if target != "new":
                        result["pipeline_id"] = target
                    return result
    raise ValueError(
        "Specify an HTTPS GitHub URL for the report owner's submit-review.yml "
        "or a GitLab review pipeline URL."
    )


def _positive_int(value: Any) -> int | None:
    if type(value) is int and value >= 1:
        return value
    return None


def _positive_id_str(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if type(value) is int:
        return value if value >= 1 else None
    if isinstance(value, str) and _ID.fullmatch(value):
        return int(value)
    return None


def is_first_job_attempt(
    job: Mapping[str, Any], pipeline_jobs: Sequence[Mapping[str, Any]]
) -> bool:
    """Return True only when ``job`` is the un-retried first attempt in its pipeline.

    GitLab marks the older job ``retried: true`` and gives the rerun a new higher
    job ID with ``retried: false``. Checking ``pipeline_jobs`` (fetched with
    ``include_retried=true``) catches reruns that checking ``job["retried"]``
    alone would miss.
    """
    job_id = _positive_int(job.get("id"))
    job_name = job.get("name")
    pipeline = job.get("pipeline")
    pipeline_id = _positive_int(pipeline.get("id")) if isinstance(pipeline, Mapping) else None
    if (
        job_id is None
        or not isinstance(job_name, str)
        or not job_name
        or pipeline_id is None
        or job.get("retried") is not False
    ):
        return False
    if isinstance(pipeline_jobs, (str, bytes)) or not pipeline_jobs:
        return False
    matches = 0
    for entry in pipeline_jobs:
        if not isinstance(entry, Mapping):
            return False
        entry_id = _positive_int(entry.get("id"))
        entry_name = entry.get("name")
        entry_pipeline = entry.get("pipeline")
        if entry_pipeline is None:
            entry_pipeline_id = pipeline_id
        elif isinstance(entry_pipeline, Mapping):
            entry_pipeline_id = _positive_int(entry_pipeline.get("id"))
            if entry_pipeline_id is None:
                return False
        else:
            return False
        if entry_id is None:
            if entry_name == job_name:
                return False
            continue
        if entry_name == job_name and not isinstance(entry.get("retried"), bool):
            return False
        if entry_id == job_id:
            if (
                entry_name != job_name
                or entry_pipeline_id != pipeline_id
                or entry.get("retried") is not False
            ):
                return False
            matches += 1
        elif entry_name == job_name and entry_pipeline_id == pipeline_id and entry_id < job_id:
            return False
    return matches == 1


def is_branch_protected(protected_branches: Sequence[Mapping[str, Any]], branch: str) -> bool:
    """Return True when branch has an exact protection rule without force-push."""
    if not branch or isinstance(protected_branches, (str, bytes)):
        return False
    for entry in protected_branches:
        if not isinstance(entry, Mapping):
            continue
        if entry.get("name") == branch and entry.get("allow_force_push") is not True:
            return True
    return False


def validate_gitlab_job(
    job: Mapping[str, Any] | None,
    pipeline_jobs: Sequence[Mapping[str, Any]] | None = None,
    *,
    project_id: str | int,
    default_branch: str,
    job_name: str,
    require_manual: bool = False,
    allowed_sources: frozenset[str] = GITLAB_ALLOWED_PIPELINE_SOURCES,
    allowed_statuses: frozenset[str] = frozenset({"success"}),
    expected_job_id: str | int | None = None,
    expected_pipeline_id: str | int | None = None,
    expected_source: str | None = None,
    expected_sha: str | None = None,
    expected_actor: str | None = None,
    expected_actor_id: str | int | None = None,
    check_first_attempt: bool = True,
    require_pipeline_user: bool | None = None,
    reject_bot: bool = False,
    require_protected: bool = False,
    protected_branches: Sequence[Mapping[str, Any]] | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Validate a GitLab CI job and its pipeline against trusted-run rules."""
    if not isinstance(job, Mapping) or (check_first_attempt and pipeline_jobs is None):
        raise ValueError(
            "GitLab job and pipeline job history (include_retried=true) are required "
            "to verify caller identity and reject reruns."
        )
    if not default_branch or not valid_gitlab_job_name(job_name):
        raise ValueError("Specify the default branch and a valid GitLab job name.")
    expected_project = _positive_id_str(project_id)
    job_id = _positive_int(job.get("id"))
    if expected_project is None or job_id is None:
        raise ValueError("GitLab project ID and job ID must be positive integers.")
    if expected_job_id is not None and str(job_id) != str(expected_job_id):
        raise ValueError("GitLab job record does not match the running job ID.")
    if job.get("name") != job_name:
        raise ValueError(f"Expected GitLab job {job_name!r}, got {job.get('name')!r}.")
    if job.get("tag") is not False:
        raise ValueError("GitLab tag pipelines are not eligible for trusted review runs.")
    if job.get("ref") != default_branch:
        raise ValueError(f"Use the default branch {default_branch!r}; got ref {job.get('ref')!r}.")
    if job.get("status") not in allowed_statuses:
        raise ValueError(
            f"GitLab job status {job.get('status')!r} is not eligible "
            f"(expected one of {sorted(allowed_statuses)})."
        )
    if require_manual and job.get("when") != "manual":
        raise ValueError(
            "GitLab review intake must be a manual job ('when': 'manual') on the default branch."
        )

    pipeline = job.get("pipeline")
    if not isinstance(pipeline, Mapping):
        raise TypeError("GitLab job is missing pipeline metadata.")
    pipeline_id = _positive_int(pipeline.get("id"))
    if pipeline_id is None or _positive_int(pipeline.get("project_id")) != expected_project:
        raise ValueError("GitLab job pipeline does not belong to this project.")
    if expected_pipeline_id is not None and str(pipeline_id) != str(expected_pipeline_id):
        raise ValueError("GitLab job pipeline ID does not match the running pipeline.")
    if pipeline.get("ref") != default_branch:
        raise ValueError(
            f"GitLab pipeline ref {pipeline.get('ref')!r} is not the default branch "
            f"{default_branch!r}."
        )
    if require_protected and (
        protected_branches is None or not is_branch_protected(protected_branches, default_branch)
    ):
        raise ValueError(
            f"GitLab default branch {default_branch!r} must be protected "
            "(without force-push) for trusted review intake."
        )
    source = pipeline.get("source")
    if source not in allowed_sources:
        raise ValueError(
            f"GitLab pipeline source {source!r} is not eligible "
            f"(expected one of {sorted(allowed_sources)})."
        )
    if expected_source is not None and source != expected_source:
        raise ValueError(f"GitLab pipeline source {source!r} does not match {expected_source!r}.")
    pipeline_sha = pipeline.get("sha")
    if expected_sha is not None and (
        not isinstance(pipeline_sha, str)
        or not _SHA.fullmatch(pipeline_sha)
        or not isinstance(expected_sha, str)
        or not _SHA.fullmatch(expected_sha)
        or pipeline_sha.casefold() != expected_sha.casefold()
    ):
        raise ValueError("GitLab pipeline commit SHA does not match the running job SHA.")
    commit = job.get("commit")
    if isinstance(commit, Mapping) and "id" in commit:
        commit_id = commit.get("id")
        if (
            not isinstance(commit_id, str)
            or not _SHA.fullmatch(commit_id)
            or not isinstance(pipeline_sha, str)
            or not _SHA.fullmatch(pipeline_sha)
            or commit_id.casefold() != pipeline_sha.casefold()
        ):
            raise ValueError("GitLab job commit does not match its pipeline SHA.")

    user = job.get("user")
    if not isinstance(user, Mapping):
        raise TypeError("GitLab job is missing the user who started it.")
    actor_id = _positive_int(user.get("id"))
    actor = user.get("username")
    if actor_id is None or not isinstance(actor, str) or not valid_gitlab_username(actor):
        raise ValueError("GitLab must identify a valid user account for the job.")
    if expected_actor_id is not None and str(actor_id) != str(expected_actor_id):
        raise ValueError("GitLab job user ID does not match GITLAB_USER_ID.")
    if expected_actor is not None and actor != expected_actor:
        raise ValueError("GitLab job username does not match GITLAB_USER_LOGIN.")

    if reject_bot:
        if user.get("bot") is not False:
            raise ValueError("GitLab bot and service accounts cannot submit human reviews.")
        if "state" in user and user.get("state") != "active":
            raise ValueError("GitLab reviewer account must be active.")

    pipeline_user = pipeline.get("user")
    check_pipeline_user = require_manual if require_pipeline_user is None else require_pipeline_user
    if check_pipeline_user:
        if not isinstance(pipeline_user, Mapping):
            raise ValueError(
                "GitLab pipeline creator metadata is required to verify review intake; "
                "fetch GET /projects/:id/pipelines/:pipeline_id."
            )
        if reject_bot and pipeline_user.get("bot") is True:
            raise ValueError("GitLab bot and service accounts cannot submit human reviews.")
        pu_id = _positive_int(pipeline_user.get("id"))
        pu_name = pipeline_user.get("username")
        if pu_id != actor_id or pu_name != actor:
            raise ValueError(
                "GitLab pipeline creator does not match the user who started the review job."
            )

    if check_first_attempt and not is_first_job_attempt(job, pipeline_jobs):
        raise ValueError(
            "Use the first attempt of the GitLab review job; retried jobs are rejected."
        )

    return dict(job), dict(pipeline), dict(user)


def _parse_gid(value: Any, pattern: re.Pattern[str]) -> int | None:
    if not isinstance(value, str):
        return None
    match = pattern.fullmatch(value)
    return int(match.group(1)) if match else None


def _require_matching_user(
    expected: Mapping[str, Any], actual: Mapping[str, Any], label: str
) -> None:
    exp_id = _positive_int(expected.get("id"))
    exp_name = expected.get("username")
    act_id = _positive_int(actual.get("id"))
    act_name = actual.get("username")
    if (
        exp_id is None
        or act_id is None
        or not isinstance(exp_name, str)
        or not isinstance(act_name, str)
        or exp_id != act_id
        or exp_name != act_name
    ):
        raise ValueError(f"GitLab {label} user metadata conflicts with the job pipeline record.")


def enrich_job_with_metadata(
    job: Mapping[str, Any],
    pipeline_jobs: Sequence[Mapping[str, Any]],
    *,
    pipeline_detail: Mapping[str, Any] | None = None,
    graphql_data: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Merge verified REST pipeline detail and GraphQL job flags into copies of job records.

    GitLab REST omits ``when``, ``retried``, and nested ``pipeline.user`` on job
    endpoints. Any conflicting field fails closed instead of overwriting.
    """
    if not isinstance(job, Mapping) or isinstance(pipeline_jobs, (str, bytes)):
        raise TypeError("GitLab job mapping and pipeline job list are required.")
    enriched_job = dict(job)
    pipeline = job.get("pipeline")
    if not isinstance(pipeline, Mapping):
        raise TypeError("GitLab job is missing pipeline metadata.")
    enriched_pipeline = dict(pipeline)
    enriched_job["pipeline"] = enriched_pipeline
    enriched_jobs = [dict(entry) for entry in pipeline_jobs if isinstance(entry, Mapping)]
    if len(enriched_jobs) != len(pipeline_jobs):
        raise ValueError("GitLab pipeline job history contains a non-mapping entry.")

    pipeline_id = _positive_int(enriched_pipeline.get("id"))
    project_id = _positive_int(enriched_pipeline.get("project_id"))
    pipeline_ref = enriched_pipeline.get("ref")
    pipeline_sha = enriched_pipeline.get("sha")
    pipeline_source = enriched_pipeline.get("source")
    if pipeline_id is None or project_id is None:
        raise ValueError("GitLab job pipeline is missing integer id or project_id.")

    if pipeline_detail is not None:
        if not isinstance(pipeline_detail, Mapping):
            raise TypeError("GitLab pipeline detail must be a mapping.")
        detail_sha = pipeline_detail.get("sha")
        if (
            _positive_int(pipeline_detail.get("id")) != pipeline_id
            or _positive_int(pipeline_detail.get("project_id")) != project_id
            or pipeline_detail.get("ref") != pipeline_ref
            or pipeline_detail.get("source") != pipeline_source
            or not isinstance(detail_sha, str)
            or not isinstance(pipeline_sha, str)
            or not _SHA.fullmatch(detail_sha)
            or not _SHA.fullmatch(pipeline_sha)
            or detail_sha.casefold() != pipeline_sha.casefold()
        ):
            raise ValueError("GitLab pipeline detail does not match the job pipeline metadata.")
        detail_user = pipeline_detail.get("user")
        if not isinstance(detail_user, Mapping):
            raise ValueError("GitLab pipeline detail is missing pipeline creator metadata.")
        if "user" in enriched_pipeline and enriched_pipeline["user"] is not None:
            existing_user = enriched_pipeline["user"]
            if not isinstance(existing_user, Mapping):
                raise ValueError("GitLab job pipeline user metadata is malformed.")
            _require_matching_user(existing_user, detail_user, "pipeline detail")
        else:
            enriched_pipeline["user"] = dict(detail_user)

    if graphql_data is not None:
        if not isinstance(graphql_data, Mapping):
            raise TypeError("GitLab GraphQL job metadata must be a mapping.")
        gql_pipeline = graphql_data.get("pipeline")
        gql_jobs = graphql_data.get("jobs")
        if not isinstance(gql_pipeline, Mapping) or not isinstance(gql_jobs, Mapping):
            raise ValueError("GitLab GraphQL response is missing pipeline or jobs metadata.")
        if (
            _positive_int(gql_pipeline.get("id")) != pipeline_id
            or gql_pipeline.get("ref") != pipeline_ref
            or gql_pipeline.get("source") != pipeline_source
        ):
            raise ValueError("GitLab GraphQL pipeline metadata does not match the REST job record.")
        if (
            "project_id" in gql_pipeline
            and gql_pipeline["project_id"] is not None
            and _positive_int(gql_pipeline["project_id"]) != project_id
        ):
            raise ValueError("GitLab GraphQL project ID does not match the REST job record.")
        if "sha" in gql_pipeline and gql_pipeline["sha"] is not None:
            gql_sha = gql_pipeline["sha"]
            if (
                not isinstance(gql_sha, str)
                or not isinstance(pipeline_sha, str)
                or not _SHA.fullmatch(gql_sha)
                or not _SHA.fullmatch(pipeline_sha)
                or gql_sha.casefold() != pipeline_sha.casefold()
            ):
                raise ValueError("GitLab GraphQL pipeline SHA does not match the REST job record.")
        gql_user = gql_pipeline.get("user")
        if isinstance(gql_user, Mapping):
            if "user" in enriched_pipeline and enriched_pipeline["user"] is not None:
                existing_user = enriched_pipeline["user"]
                if not isinstance(existing_user, Mapping):
                    raise ValueError("GitLab job pipeline user metadata is malformed.")
                _require_matching_user(existing_user, gql_user, "GraphQL pipeline")
            else:
                enriched_pipeline["user"] = dict(gql_user)
        elif gql_user is not None:
            raise ValueError("GitLab GraphQL pipeline user metadata is malformed.")
        elif isinstance(enriched_pipeline.get("user"), Mapping):
            raise ValueError("GitLab GraphQL pipeline is missing user metadata to cross-check.")

        job_name = enriched_job.get("name")
        if not isinstance(job_name, str) or not job_name:
            raise ValueError("GitLab job is missing a valid name.")
        gql_other_names = graphql_data.get("non_build_names", ())
        if not isinstance(gql_other_names, (set, frozenset, list, tuple)):
            raise TypeError("GitLab GraphQL non_build_names must be a collection of job names.")
        if job_name in gql_other_names:
            raise ValueError(
                "GitLab GraphQL reports a non-build job with the same name in this pipeline."
            )

        def _apply_flags(target: dict[str, Any], *, is_primary: bool) -> None:
            tid = _positive_int(target.get("id"))
            if tid is None:
                raise ValueError("GitLab job entry is missing a positive integer ID.")
            flags = gql_jobs.get(tid)
            if not isinstance(flags, Mapping):
                raise TypeError(f"GitLab GraphQL metadata is missing job {tid}.")
            if flags.get("name") != target.get("name"):
                raise ValueError(f"GitLab GraphQL job name for {tid} does not match REST.")
            manual_flag = flags.get("manualJob")
            retried_flag = flags.get("retried")
            if not isinstance(manual_flag, bool) or not isinstance(retried_flag, bool):
                raise TypeError(
                    f"GitLab GraphQL job {tid} is missing boolean manualJob or retried flags."
                )
            raw_gql_user_id = flags.get("user_id")
            if raw_gql_user_id is not None and _positive_int(raw_gql_user_id) is None:
                raise ValueError(f"GitLab GraphQL user ID for job {tid} is malformed.")
            gql_user_id = _positive_int(raw_gql_user_id) if raw_gql_user_id is not None else None
            target_user = target.get("user")
            if gql_user_id is not None and isinstance(target_user, Mapping):
                rest_user_id = _positive_int(target_user.get("id"))
                if rest_user_id is None or rest_user_id != gql_user_id:
                    raise ValueError(f"GitLab GraphQL user ID for job {tid} conflicts with REST.")
            if "retried" in target:
                if target["retried"] is not retried_flag:
                    raise ValueError(f"GitLab GraphQL retried flag for job {tid} conflicts.")
            else:
                target["retried"] = retried_flag
            derived_when = "manual" if manual_flag else "automatic"
            if "when" in target and target["when"] is not None:
                actual_when = target["when"]
                if (
                    not isinstance(actual_when, str)
                    or not actual_when
                    or (actual_when == "manual") != manual_flag
                ):
                    raise ValueError(f"GitLab GraphQL manualJob flag for job {tid} conflicts.")
            elif is_primary:
                target["when"] = derived_when

        _apply_flags(enriched_job, is_primary=True)
        rest_same_name_ids: set[int] = set()
        for entry in enriched_jobs:
            if entry.get("name") == job_name:
                entry_pipeline = entry.get("pipeline")
                if entry_pipeline is not None:
                    if not isinstance(entry_pipeline, Mapping):
                        raise TypeError(
                            "GitLab pipeline job history contains a non-mapping pipeline."
                        )
                    if (
                        entry_pipeline.get("id") is not None
                        and _positive_int(entry_pipeline.get("id")) != pipeline_id
                    ):
                        raise ValueError(
                            "GitLab pipeline job history contains a mismatched pipeline."
                        )
                    if (
                        entry_pipeline.get("project_id") is not None
                        and _positive_int(entry_pipeline.get("project_id")) != project_id
                    ):
                        raise ValueError(
                            "GitLab pipeline job history contains a mismatched project."
                        )
                _apply_flags(entry, is_primary=(entry.get("id") == enriched_job.get("id")))
                rest_same_name_ids.add(int(entry["id"]))

        gql_same_name_ids = {
            gid
            for gid, flags in gql_jobs.items()
            if isinstance(flags, Mapping) and flags.get("name") == job_name
        }
        if not gql_same_name_ids <= rest_same_name_ids:
            raise ValueError(
                f"GitLab GraphQL reports {job_name!r} job entries missing from REST "
                "pipeline history."
            )

    return enriched_job, enriched_jobs


def safe_extract_zip(archive: Path, target: Path) -> None:
    """Safely extract ``archive`` into ``target`` with type, collision, and size limits."""
    target_root = target.resolve()
    seen_files: set[str] = set()
    seen_dirs: set[str] = set()
    seen_casefold: dict[str, str] = {}
    total_bytes = 0

    with ZipFile(archive) as payload:
        infos = payload.infolist()
        if len(infos) > _MAX_ZIP_ENTRIES:
            raise ValueError("Results archive contains too many entries.")
        for info in infos:
            if info.orig_filename != info.filename:
                raise ValueError("Unsafe results archive member.")
            raw_name = info.filename
            is_dir = info.is_dir()
            relative = raw_name.rstrip("/") if is_dir else raw_name
            if (
                not relative
                or relative.startswith("/")
                or "\\" in relative
                or ":" in relative
                or not all(ch.isprintable() for ch in relative)
            ):
                raise ValueError("Unsafe results archive member.")
            parts = relative.split("/")
            if any(part in {"", ".", ".."} for part in parts):
                raise ValueError("Unsafe results archive member.")
            mode_type = stat.S_IFMT(info.external_attr >> 16)
            expected_type = stat.S_IFDIR if is_dir else stat.S_IFREG
            if mode_type not in (0, expected_type):
                raise ValueError("Unsafe results archive member type.")
            if is_dir and info.file_size != 0:
                raise ValueError("Unsafe results archive directory entry.")
            if info.file_size > _MAX_ZIP_FILE_BYTES:
                raise ValueError("Results archive member exceeded the size limit.")
            folded = relative.casefold()
            if folded in seen_casefold:
                raise ValueError("Duplicate results archive member.")
            seen_casefold[folded] = relative
            if is_dir:
                if folded in seen_files:
                    raise ValueError("Colliding results archive member.")
                seen_dirs.add(folded)
            else:
                if folded in seen_dirs:
                    raise ValueError("Colliding results archive member.")
                seen_files.add(folded)
            for depth in range(1, len(parts)):
                parent = "/".join(parts[:depth]).casefold()
                if parent in seen_files:
                    raise ValueError("Colliding results archive member.")
                seen_dirs.add(parent)

        for info in infos:
            is_dir = info.is_dir()
            relative = info.filename.rstrip("/") if is_dir else info.filename
            destination = (target_root / relative).resolve()
            if not destination.is_relative_to(target_root):
                raise ValueError("Unsafe results archive member.")
            if is_dir:
                destination.mkdir(parents=True, exist_ok=True)
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            member_bytes = 0
            try:
                with payload.open(info, "r") as src, destination.open("xb") as dst:
                    while chunk := src.read(_ZIP_CHUNK_BYTES):
                        member_bytes += len(chunk)
                        total_bytes += len(chunk)
                        if member_bytes > _MAX_ZIP_FILE_BYTES:
                            raise ValueError("Results archive member exceeded the size limit.")
                        if total_bytes > _MAX_ZIP_TOTAL_BYTES:
                            raise ValueError("Results archive exceeded the unpacked size limit.")
                        dst.write(chunk)
            except Exception:
                if destination.exists():
                    destination.unlink()
                raise


def gitlab_auth_headers(context: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return the GitLab REST auth header without ever logging the credential."""
    env = os.environ if context is None else context
    token = env.get("GITLAB_TOKEN", "")
    header = "PRIVATE-TOKEN"
    if not token:
        token = env.get("CI_JOB_TOKEN", "")
        header = "JOB-TOKEN"
    if (
        not token
        or not token.isascii()
        or not token.isprintable()
        or any(char.isspace() for char in token)
    ):
        raise ValueError(
            "GitLab authentication required: set GITLAB_TOKEN (read-only project/group token) "
            "or CI_JOB_TOKEN with read access to pipelines, jobs, and artifacts."
        )
    return {header: token}


def gitlab_job_token_headers(context: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return the GitLab JOB-TOKEN header strictly from CI_JOB_TOKEN."""
    env = os.environ if context is None else context
    token = env.get("CI_JOB_TOKEN", "")
    if (
        not token
        or not token.isascii()
        or not token.isprintable()
        or any(char.isspace() for char in token)
    ):
        raise ValueError(
            "CI_JOB_TOKEN is required to establish the running GitLab CI job and actor via GET /job."
        )
    return {"JOB-TOKEN": token}


class _SafeHttpsRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Allow only HTTPS redirects and strip GitLab auth headers across origins."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old = urllib.parse.urlsplit(req.full_url)
        new = urllib.parse.urlsplit(newurl)
        if (
            new.scheme != "https"
            or not new.hostname
            or new.username is not None
            or new.password is not None
        ):
            raise ValueError("Refusing non-HTTPS redirect from GitLab API.")
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is None:
            return None
        if (old.scheme, old.netloc.casefold()) != (new.scheme, new.netloc.casefold()):
            strip = {"private-token", "job-token", "authorization"}
            for name in list(redirected.headers):
                if name.casefold() in strip:
                    redirected.remove_header(name)
            for name in list(redirected.unredirected_hdrs):
                if name.casefold() in strip:
                    del redirected.unredirected_hdrs[name]
        return redirected


def _default_urlopen(request: urllib.request.Request, timeout: int = 30):
    opener = urllib.request.build_opener(_SafeHttpsRedirectHandler)
    return opener.open(request, timeout=timeout)


def _require_https_url(url: str) -> None:
    if not isinstance(url, str) or _has_unsafe_url_chars(url):
        raise ValueError("Refusing unsafe GitLab API URL.")
    parsed = urllib.parse.urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError("Refusing non-HTTPS GitLab API URL.")


def _validate_api_v4_url(api_v4_url: str, server_url: str | None = None) -> str:
    if (
        not isinstance(api_v4_url, str)
        or not api_v4_url
        or _has_unsafe_url_chars(api_v4_url)
        or "?" in api_v4_url
        or "#" in api_v4_url
    ):
        raise ValueError("Specify an HTTPS GitLab API v4 URL such as https://gitlab.com/api/v4.")
    parsed = urllib.parse.urlsplit(api_v4_url)
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("Specify a valid port in the GitLab API v4 URL.") from exc
    normalized = api_v4_url.rstrip("/")
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or ".." in parsed.path.split("/")
        or not normalized.endswith("/api/v4")
    ):
        raise ValueError("Specify an HTTPS GitLab API v4 URL such as https://gitlab.com/api/v4.")
    if server_url:
        origin = validate_gitlab_server_url(server_url)
        if f"{parsed.scheme}://{parsed.netloc}".casefold() != origin.casefold():
            raise ValueError("GitLab API v4 URL must match the configured GitLab server origin.")
    return normalized


def _gitlab_get_json(url: str, headers: Mapping[str, str]) -> tuple[Any, str]:
    _require_https_url(url)
    request = urllib.request.Request(url, headers={**headers, "Accept": "application/json"})
    try:
        with _default_urlopen(request) as response:
            raw = response.read(_MAX_JSON_BYTES + 1)
            next_page = response.headers.get("X-Next-Page", "").strip()
    except urllib.error.HTTPError as exc:
        raise ValueError(
            f"GitLab API request failed with HTTP {exc.code}; check token permissions "
            "(read_api or fine-grained READ_PIPELINES and READ_JOBS)."
        ) from None
    except urllib.error.URLError:
        raise ValueError("GitLab API request failed due to a network or TLS error.") from None
    if len(raw) > _MAX_JSON_BYTES:
        raise ValueError("GitLab API JSON response exceeded the safety size limit.")
    return json.loads(raw.decode("utf-8")), next_page


def _gitlab_post_graphql(
    url: str,
    headers: Mapping[str, str],
    query: str,
    variables: Mapping[str, Any],
) -> dict[str, Any]:
    """Send a bounded HTTPS GraphQL query using a read-only GITLAB_TOKEN."""
    _require_https_url(url)
    if any(name.casefold() == "job-token" for name in headers):
        raise ValueError(
            "CI_JOB_TOKEN cannot query GitLab GraphQL (HTTP 401); supply a read-only "
            "GITLAB_TOKEN (read_api) to verify manualJob and retried flags."
        )
    body = json.dumps({"query": query, "variables": dict(variables)}).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers={**headers, "Accept": "application/json", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with _default_urlopen(request) as response:
            raw = response.read(_MAX_JSON_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise ValueError(
            f"GitLab GraphQL request failed with HTTP {exc.code}; check GITLAB_TOKEN "
            "permissions (read_api)."
        ) from None
    except urllib.error.URLError:
        raise ValueError("GitLab GraphQL request failed due to a network or TLS error.") from None
    if len(raw) > _MAX_JSON_BYTES:
        raise ValueError("GitLab GraphQL response exceeded the safety size limit.")
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, dict) or payload.get("errors"):
        raise ValueError("GitLab GraphQL query returned an error.")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise TypeError("GitLab GraphQL response is missing data.")
    return data


def _gitlab_get_bytes(url: str, headers: Mapping[str, str]) -> bytes:
    _require_https_url(url)
    request = urllib.request.Request(url, headers=dict(headers))
    try:
        with _default_urlopen(request) as response:
            raw = response.read(_MAX_ARTIFACT_BYTES + 1)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise FileNotFoundError(
                "GitLab job artifact archive was not found (HTTP 404)."
            ) from None
        raise ValueError(
            f"GitLab artifact download failed with HTTP {exc.code}; check token permissions."
        ) from None
    except urllib.error.URLError:
        raise ValueError("GitLab artifact download failed due to a network or TLS error.") from None
    if len(raw) > _MAX_ARTIFACT_BYTES:
        raise ValueError("GitLab job artifact archive exceeded the safety size limit.")
    return raw


def _is_expired(job: Mapping[str, Any], *, now: datetime | None = None) -> bool:
    expires = job.get("artifacts_expire_at")
    if not expires:
        return False
    try:
        stamp = datetime.fromisoformat(str(expires))
    except ValueError:
        return True
    if stamp.tzinfo is None:
        return True
    current = datetime.now(UTC) if now is None else now
    return stamp <= current


def _has_archive_artifact(job: Mapping[str, Any]) -> bool:
    if job.get("artifacts_file"):
        return True
    entries = job.get("artifacts")
    return isinstance(entries, list) and any(
        isinstance(item, Mapping) and item.get("file_type") == "archive" for item in entries
    )


class GitLabStore:
    """Read verified GitLab CI pipelines, jobs, and artifact archives."""

    provider = PROVIDER_GITLAB

    def __init__(
        self,
        project_path: str,
        *,
        server_url: str = GITLAB_DEFAULT_SERVER,
        api_v4_url: str | None = None,
        project_id: str | int | None = None,
        default_branch: str | None = None,
        intake_job: str = GITLAB_DEFAULT_INTAKE_JOB,
        producer_job: str = GITLAB_DEFAULT_PRODUCER_JOB,
        auth_headers: Mapping[str, str] | None = None,
        json_fetcher: Callable[[str, Mapping[str, str]], Any] | None = None,
        bytes_fetcher: Callable[[str, Mapping[str, str]], bytes] | None = None,
        graphql_fetcher: (
            Callable[[str, Mapping[str, str], str, Mapping[str, Any]], Any] | None
        ) = None,
    ):
        self.repo = validate_gitlab_project_path(project_path)
        self.server_url = validate_gitlab_server_url(server_url)
        self.api_v4_url = _validate_api_v4_url(
            api_v4_url or f"{self.server_url}/api/v4", self.server_url
        )
        if not valid_gitlab_job_name(intake_job) or not valid_gitlab_job_name(producer_job):
            raise ValueError("Specify valid GitLab job names for producer and intake jobs.")
        if intake_job == producer_job:
            raise ValueError("GitLab producer and intake jobs must have distinct names.")
        self.intake_job = intake_job
        self.producer_job = producer_job
        self._expected_project_id = _positive_id_str(project_id) if project_id is not None else None
        if project_id is not None and self._expected_project_id is None:
            raise ValueError("GitLab project ID must be a positive integer.")
        self._project_id: int | None = None
        self._expected_default_branch = default_branch or None
        self._default_branch: str | None = None
        self._auth_headers = dict(auth_headers) if auth_headers is not None else None
        self._json_fetcher = json_fetcher or _gitlab_get_json
        self._bytes_fetcher = bytes_fetcher or _gitlab_get_bytes
        if graphql_fetcher is not None:
            self._graphql_fetcher = graphql_fetcher
        elif json_fetcher is None:
            self._graphql_fetcher = _gitlab_post_graphql
        else:
            self._graphql_fetcher = None
        self._project_cache: dict[str, Any] | None = None
        self._jobs: dict[int, dict[str, Any]] = {}
        self._pipelines: dict[int, dict[str, Any]] = {}
        self._pipeline_jobs: dict[int, list[dict[str, Any]]] = {}
        self._protected_branches: list[dict[str, Any]] | None = None
        self._pipeline_flags: dict[int, dict[str, Any]] = {}

    def _headers(self) -> Mapping[str, str]:
        if self._auth_headers is None:
            self._auth_headers = gitlab_auth_headers()
        return self._auth_headers

    def _project_key(self) -> str:
        if self._project_id is not None:
            return str(self._project_id)
        if self._expected_project_id is not None:
            return str(self._expected_project_id)
        return urllib.parse.quote(self.repo, safe="")

    def _get_json(self, path: str) -> tuple[Any, str]:
        url = f"{self.api_v4_url}/{path.lstrip('/')}"
        result = self._json_fetcher(url, self._headers())
        if isinstance(result, tuple) and len(result) == 2:
            return result[0], str(result[1] or "")
        return result, ""

    def _get_paginated(self, path: str) -> list[Any]:
        items: list[Any] = []
        separator = "&" if "?" in path else "?"
        page = 1
        for page_index in range(_MAX_API_PAGES):
            payload, next_page = self._get_json(f"{path}{separator}per_page=100&page={page}")
            if not isinstance(payload, list):
                raise TypeError("Expected a JSON list from the GitLab API.")
            items.extend(payload)
            if not next_page:
                return items
            if not _ID.fullmatch(next_page) or int(next_page) <= page:
                raise ValueError("GitLab API returned an invalid X-Next-Page header.")
            if page_index == _MAX_API_PAGES - 1:
                raise ValueError(
                    "GitLab API pagination exceeded the safety page limit; "
                    "cannot verify complete pipeline or job history."
                )
            page = int(next_page)
        raise ValueError("GitLab API pagination exceeded the safety page limit.")

    def project_info(self) -> dict[str, Any]:
        """Fetch and verify GitLab project identity and default branch."""
        if self._project_cache is None:
            info, _ = self._get_json(f"projects/{self._project_key()}")
            if not isinstance(info, dict):
                raise ValueError(f"Could not read GitLab project metadata for {self.repo}.")
            actual_id = _positive_int(info.get("id"))
            actual_path = info.get("path_with_namespace")
            actual_branch = info.get("default_branch")
            if actual_id is None:
                raise ValueError(f"Could not determine GitLab project ID for {self.repo}.")
            if self._expected_project_id is not None and actual_id != self._expected_project_id:
                raise ValueError(
                    f"GitLab project ID {actual_id} does not match configured "
                    f"{self._expected_project_id}."
                )
            if not isinstance(actual_path, str) or actual_path.casefold() != self.repo.casefold():
                raise ValueError(
                    f"GitLab project path {actual_path!r} does not match configured {self.repo!r}."
                )
            if not isinstance(actual_branch, str) or not actual_branch:
                raise ValueError(f"Could not determine default branch for {self.repo}.")
            if (
                self._expected_default_branch is not None
                and actual_branch != self._expected_default_branch
            ):
                raise ValueError(
                    f"GitLab default branch {actual_branch!r} does not match configured "
                    f"{self._expected_default_branch!r}."
                )
            self._project_cache = info
            self._project_id = actual_id
            self._default_branch = actual_branch
        return self._project_cache

    def project_id(self) -> int:
        if self._project_id is None:
            self.project_info()
        assert self._project_id is not None
        return self._project_id

    def default_branch(self) -> str:
        if self._default_branch is None:
            self.project_info()
        assert self._default_branch is not None
        return self._default_branch

    def fetch_job(self, job_id: int | str) -> dict[str, Any]:
        numeric = _positive_id_str(job_id)
        if numeric is None:
            raise ValueError("GitLab job ID must be a positive integer.")
        if numeric not in self._jobs:
            job, _ = self._get_json(f"projects/{self._project_key()}/jobs/{numeric}")
            if not isinstance(job, dict):
                raise ValueError(f"Could not read GitLab job {numeric}.")
            self._jobs[numeric] = job
        return self._jobs[numeric]

    def fetch_current_job(self, expected_job_id: int | str | None = None) -> dict[str, Any]:
        """Fetch the running job via ``GET /job`` (supported by ``CI_JOB_TOKEN``)."""
        job, _ = self._get_json("job")
        if not isinstance(job, dict):
            raise TypeError("Could not read the current GitLab job via GET /job.")
        job_id = _positive_int(job.get("id"))
        if job_id is None:
            raise ValueError("GitLab GET /job response is missing a positive integer job ID.")
        if expected_job_id is not None and str(job_id) != str(expected_job_id):
            raise ValueError("GitLab GET /job record does not match the running job ID.")
        expected_project = self._project_id or self._expected_project_id
        pipeline = job.get("pipeline")
        if (
            expected_project is not None
            and isinstance(pipeline, Mapping)
            and _positive_int(pipeline.get("project_id")) != expected_project
        ):
            raise ValueError("GitLab GET /job pipeline does not belong to this project.")
        self._jobs[job_id] = job
        return job

    def fetch_pipeline(self, pipeline_id: int | str) -> dict[str, Any]:
        """Fetch pipeline detail including creator metadata (``user``)."""
        numeric = _positive_id_str(pipeline_id)
        if numeric is None:
            raise ValueError("GitLab pipeline ID must be a positive integer.")
        if numeric not in self._pipelines:
            pipeline, _ = self._get_json(f"projects/{self._project_key()}/pipelines/{numeric}")
            if not isinstance(pipeline, dict):
                raise ValueError(f"Could not read GitLab pipeline {numeric}.")
            if _positive_int(pipeline.get("id")) != numeric:
                raise ValueError(f"GitLab pipeline response ID does not match {numeric}.")
            self._pipelines[numeric] = pipeline
        return self._pipelines[numeric]

    def fetch_pipeline_job_flags(self, pipeline_id: int | str) -> dict[str, Any]:
        """Fetch authoritative ``manualJob``, ``retried``, and creator flags via GraphQL."""
        numeric = _positive_id_str(pipeline_id)
        if numeric is None:
            raise ValueError("GitLab pipeline ID must be a positive integer.")
        if numeric in self._pipeline_flags:
            return self._pipeline_flags[numeric]
        if self._graphql_fetcher is None:
            raise ValueError("GitLab GraphQL fetcher is not configured for this store.")
        url = f"{self.server_url}/api/graphql"
        _require_https_url(url)
        headers = self._headers()
        pipeline_gid = f"gid://gitlab/Ci::Pipeline/{numeric}"
        after: str | None = None
        seen_cursors: set[str] = set()
        pipeline_meta: dict[str, Any] | None = None
        jobs_by_id: dict[int, dict[str, Any]] = {}
        non_build_names: set[str] = set()
        expected_project = self._project_id or self._expected_project_id
        for page_index in range(_MAX_API_PAGES):
            data = self._graphql_fetcher(
                url,
                headers,
                _PIPELINE_JOB_FLAGS_QUERY,
                {"path": self.repo, "pipelineId": pipeline_gid, "after": after},
            )
            if not isinstance(data, Mapping):
                raise TypeError("GitLab GraphQL response must be a mapping.")
            project = data.get("project")
            gql_pipeline = project.get("pipeline") if isinstance(project, Mapping) else None
            if not isinstance(project, Mapping) or not isinstance(gql_pipeline, Mapping):
                raise TypeError(f"GitLab GraphQL did not return pipeline {numeric}.")
            gql_project_id = None
            if "id" in project and project["id"] is not None:
                gql_project_id = _parse_gid(project["id"], _GID_PROJECT)
                if gql_project_id is None or (
                    expected_project is not None and gql_project_id != expected_project
                ):
                    raise ValueError(
                        "GitLab GraphQL project ID does not match the configured project."
                    )
            if "fullPath" in project and project["fullPath"] is not None:
                full_path = project["fullPath"]
                if not isinstance(full_path, str) or full_path.casefold() != self.repo.casefold():
                    raise ValueError(
                        "GitLab GraphQL project path does not match the configured project."
                    )
            gql_pid = _parse_gid(gql_pipeline.get("id"), _GID_PIPELINE)
            if gql_pid != numeric:
                raise ValueError("GitLab GraphQL pipeline ID does not match the requested ID.")
            gql_user_raw = gql_pipeline.get("user")
            gql_user: dict[str, Any] | None = None
            if isinstance(gql_user_raw, Mapping):
                uid = _parse_gid(gql_user_raw.get("id"), _GID_USER)
                uname = gql_user_raw.get("username")
                if uid is None or not isinstance(uname, str) or not valid_gitlab_username(uname):
                    raise ValueError("GitLab GraphQL pipeline user metadata is malformed.")
                gql_user = {"id": uid, "username": uname}
            elif gql_user_raw is not None:
                raise ValueError("GitLab GraphQL pipeline user metadata is malformed.")
            current_meta = {
                "id": gql_pid,
                "project_id": gql_project_id,
                "sha": gql_pipeline.get("sha"),
                "ref": gql_pipeline.get("ref"),
                "source": gql_pipeline.get("source"),
                "user": gql_user,
            }
            if pipeline_meta is None:
                pipeline_meta = current_meta
            elif current_meta != pipeline_meta:
                raise ValueError("GitLab GraphQL pipeline metadata changed across pages.")
            jobs_conn = gql_pipeline.get("jobs")
            if not isinstance(jobs_conn, Mapping):
                raise TypeError("GitLab GraphQL pipeline response is missing jobs.")
            nodes = jobs_conn.get("nodes")
            if not isinstance(nodes, list):
                raise TypeError("GitLab GraphQL jobs.nodes must be a list.")
            for node in nodes:
                if not isinstance(node, Mapping):
                    raise TypeError("GitLab GraphQL jobs.nodes contains a non-mapping entry.")
                node_name = node.get("name")
                build_id = _parse_gid(node.get("id"), _GID_BUILD)
                if build_id is None:
                    if isinstance(node_name, str) and node_name:
                        non_build_names.add(node_name)
                    continue
                if build_id in jobs_by_id:
                    raise ValueError(
                        f"GitLab GraphQL returned duplicate job {build_id} across pages."
                    )
                manual_flag = node.get("manualJob")
                retried_flag = node.get("retried")
                if not isinstance(manual_flag, bool) or not isinstance(retried_flag, bool):
                    raise TypeError(
                        f"GitLab GraphQL job {build_id} is missing boolean manualJob/retried flags."
                    )
                raw_user_id = node.get("userId")
                user_id = _parse_gid(raw_user_id, _GID_USER) if raw_user_id is not None else None
                if raw_user_id is not None and user_id is None:
                    raise ValueError(f"GitLab GraphQL job {build_id} has a malformed userId.")
                jobs_by_id[build_id] = {
                    "name": node_name,
                    "manualJob": manual_flag,
                    "retried": retried_flag,
                    "user_id": user_id,
                }
            page_info = jobs_conn.get("pageInfo")
            if not isinstance(page_info, Mapping):
                raise TypeError("GitLab GraphQL jobs response is missing pageInfo.")
            has_next = page_info.get("hasNextPage")
            if not isinstance(has_next, bool):
                raise TypeError("GitLab GraphQL pageInfo.hasNextPage must be a boolean.")
            if not has_next:
                result = {
                    "pipeline": pipeline_meta,
                    "jobs": jobs_by_id,
                    "non_build_names": frozenset(non_build_names),
                }
                self._pipeline_flags[numeric] = result
                return result
            cursor = page_info.get("endCursor")
            if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
                raise ValueError("GitLab GraphQL returned an invalid pagination cursor.")
            if page_index == _MAX_API_PAGES - 1:
                raise ValueError(
                    "GitLab GraphQL pagination exceeded the safety page limit; "
                    "cannot verify complete job flags."
                )
            seen_cursors.add(cursor)
            after = cursor
        raise ValueError("GitLab GraphQL pagination exceeded the safety page limit.")

    def fetch_pipeline_jobs(self, pipeline_id: int | str) -> list[dict[str, Any]]:
        numeric = _positive_id_str(pipeline_id)
        if numeric is None:
            raise ValueError("GitLab pipeline ID must be a positive integer.")
        if numeric not in self._pipeline_jobs:
            jobs = self._get_paginated(
                f"projects/{self._project_key()}/pipelines/{numeric}/jobs?include_retried=true"
            )
            parsed = [entry for entry in jobs if isinstance(entry, dict)]
            self._pipeline_jobs[numeric] = parsed
            for entry in parsed:
                jid = _positive_int(entry.get("id"))
                if jid is not None and jid not in self._jobs:
                    self._jobs[jid] = entry
        return self._pipeline_jobs[numeric]

    def fetch_protected_branches(self) -> list[dict[str, Any]]:
        if self._protected_branches is None:
            branches = self._get_paginated(f"projects/{self._project_key()}/protected_branches")
            self._protected_branches = [entry for entry in branches if isinstance(entry, dict)]
        return list(self._protected_branches)

    def enrich_job(
        self,
        job: Mapping[str, Any],
        pipeline_jobs: Sequence[Mapping[str, Any]],
        *,
        require_manual: bool = False,
        check_first_attempt: bool = True,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Fill REST-omitted ``pipeline.user``, ``when``, and ``retried`` from GitLab APIs."""
        if not isinstance(job, Mapping) or isinstance(pipeline_jobs, (str, bytes)):
            raise TypeError("GitLab job mapping and pipeline job list are required.")
        pipeline_jobs_list = list(pipeline_jobs)
        pipeline = job.get("pipeline")
        if not isinstance(pipeline, Mapping):
            raise TypeError("GitLab job is missing pipeline metadata.")
        pipeline_id = _positive_int(pipeline.get("id"))
        if pipeline_id is None:
            raise ValueError("GitLab job pipeline is missing a positive integer ID.")
        job_name = job.get("name")
        raw_when = job.get("when")
        needs_pipeline = require_manual and not isinstance(pipeline.get("user"), Mapping)
        needs_when = require_manual and (not isinstance(raw_when, str) or not raw_when)
        needs_retried = check_first_attempt and (
            not isinstance(job.get("retried"), bool)
            or any(
                isinstance(entry, Mapping)
                and entry.get("name") == job_name
                and not isinstance(entry.get("retried"), bool)
                for entry in pipeline_jobs_list
            )
        )
        pipeline_detail = self.fetch_pipeline(pipeline_id) if needs_pipeline else None
        graphql_data = (
            self.fetch_pipeline_job_flags(pipeline_id)
            if (needs_when or needs_retried) and self._graphql_fetcher is not None
            else None
        )
        return enrich_job_with_metadata(
            job,
            pipeline_jobs_list,
            pipeline_detail=pipeline_detail,
            graphql_data=graphql_data,
        )

    def list_pipelines(
        self, *, ref: str | None = None, status: str = "success"
    ) -> list[dict[str, Any]]:
        branch = ref or self.default_branch()
        encoded_ref = urllib.parse.quote(branch, safe="")
        encoded_status = urllib.parse.quote(status, safe="")
        pipelines = self._get_paginated(
            f"projects/{self._project_key()}/pipelines?ref={encoded_ref}&status={encoded_status}"
        )
        return [
            item
            for item in pipelines
            if isinstance(item, dict)
            and item.get("ref") == branch
            and item.get("source") in GITLAB_ALLOWED_PIPELINE_SOURCES
        ]

    def trusted(self, job_id: int | str, job_name: str) -> bool:
        try:
            project_id = self.project_id()
            branch = self.default_branch()
            numeric = _positive_id_str(job_id)
            if numeric is None:
                return False
            job = self._jobs[numeric] if numeric in self._jobs else self.fetch_job(numeric)
            pipeline = job.get("pipeline")
            if not isinstance(pipeline, Mapping):
                return False
            pipeline_id = _positive_int(pipeline.get("id"))
            if pipeline_id is None:
                return False
            if "status" in pipeline and pipeline.get("status") != "success":
                return False
            is_intake = job_name == self.intake_job
            if is_intake:
                pipeline_detail = (
                    None
                    if isinstance(pipeline.get("user"), Mapping)
                    else self.fetch_pipeline(pipeline_id)
                )
                if pipeline_detail is not None:
                    job, _ = enrich_job_with_metadata(job, [], pipeline_detail=pipeline_detail)
                cached_pipeline = self._pipelines.get(pipeline_id)
                if (
                    "status" not in pipeline
                    and isinstance(cached_pipeline, Mapping)
                    and "status" in cached_pipeline
                    and cached_pipeline.get("status") != "success"
                ):
                    return False
                protected_branches = self.fetch_protected_branches()
                validate_gitlab_job(
                    job,
                    None,
                    project_id=project_id,
                    default_branch=branch,
                    job_name=job_name,
                    require_manual=False,
                    allowed_sources=GITLAB_INTAKE_PIPELINE_SOURCES,
                    allowed_statuses=frozenset({"success"}),
                    expected_job_id=job_id,
                    check_first_attempt=False,
                    require_pipeline_user=True,
                    reject_bot=True,
                    require_protected=True,
                    protected_branches=protected_branches,
                )
            else:
                validate_gitlab_job(
                    job,
                    None,
                    project_id=project_id,
                    default_branch=branch,
                    job_name=job_name,
                    require_manual=False,
                    allowed_sources=GITLAB_ALLOWED_PIPELINE_SOURCES,
                    allowed_statuses=frozenset({"success"}),
                    expected_job_id=job_id,
                    check_first_attempt=False,
                    require_pipeline_user=False,
                    reject_bot=False,
                )
        except (ValueError, KeyError, TypeError):
            return False
        return True

    def artifacts(self, name: str | None = None):
        """Yield job artifact descriptors from eligible default-branch pipelines."""
        branch = self.default_branch()
        target_jobs = (self.producer_job, self.intake_job)
        for pipeline in self.list_pipelines(ref=branch, status="success"):
            pipeline_id = _positive_int(pipeline.get("id"))
            if pipeline_id is None:
                continue
            pipeline_jobs = self.fetch_pipeline_jobs(pipeline_id)
            for job in pipeline_jobs:
                jname = job.get("name")
                jid = _positive_int(job.get("id"))
                if (
                    jid is None
                    or jname not in target_jobs
                    or job.get("status") != "success"
                    or job.get("tag") is not False
                    or job.get("ref") != branch
                    or not _has_archive_artifact(job)
                ):
                    continue
                if name is not None and jname != name:
                    continue
                yield {
                    "id": jid,
                    "name": jname,
                    "expired": _is_expired(job),
                    "workflow_run": {
                        "id": jid,
                        "pipeline_id": pipeline_id,
                        "head_branch": branch,
                        "head_sha": (job.get("pipeline") or {}).get("sha"),
                    },
                    "job_name": jname,
                    "pipeline_source": (job.get("pipeline") or {}).get("source"),
                }

    def fetch_zip(self, artifact: Mapping[str, Any]) -> bytes:
        job_id = _positive_int(artifact.get("id"))
        if job_id is None:
            raise ValueError("Invalid GitLab job artifact ID.")
        url = f"{self.api_v4_url}/projects/{self._project_key()}/jobs/{job_id}/artifacts"
        return self._bytes_fetcher(url, self._headers())

    def fetch(self, artifact: Mapping[str, Any], target: Path) -> None:
        job_id = _positive_int(artifact.get("id"))
        if job_id is None or target.exists() or target.is_symlink():
            raise ValueError("Invalid or duplicate artifact download.")
        target.mkdir(parents=True)
        archive = target.parent / f"{job_id}.zip"
        try:
            with archive.open("xb") as handle:
                handle.write(self.fetch_zip(artifact))
            if expected := artifact.get("digest"):
                with archive.open("rb") as handle:
                    actual = "sha256:" + file_digest(handle, "sha256").hexdigest()
                if actual != expected:
                    raise ValueError("Downloaded artifact does not match its expected digest.")
            safe_extract_zip(archive, target)
        finally:
            if archive.exists():
                archive.unlink()


def load_gitlab_default_branch_history(
    store: GitLabStore,
    output: Path,
    *,
    job_name: str | None = None,
    prefix: str = "livingproof-results-",
    limit: int = MAX_HISTORY_LIMIT,
) -> dict[str, Any]:
    """Load recent successful default-branch GitLab job artifacts into ``output``."""
    from livingproof_results import rebuild_index, run_ids, verify_run

    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_HISTORY_LIMIT:
        raise ValueError(f"History limit must be an integer between 1 and {MAX_HISTORY_LIMIT}.")
    target_job = job_name or store.producer_job
    if not valid_gitlab_job_name(target_job):
        raise ValueError("Specify a valid GitLab producer job name.")
    branch = store.default_branch()
    project_id = store.project_id()

    if output.exists() or output.is_symlink():
        raise ValueError("Use a new output directory for GitLab history.")
    runs_root = output / "runs"
    seen: set[str] = set()
    snap_pattern = re.compile(rf"{re.escape(prefix)}([0-9a-f-]+)-r1")
    found_any = False
    try:
        runs_root.mkdir(parents=True)
        pipelines = sorted(
            (
                item
                for item in store.list_pipelines(ref=branch, status="success")
                if _positive_int(item.get("id")) is not None
            ),
            key=lambda item: int(item["id"]),
            reverse=True,
        )
        with TemporaryDirectory() as tmp:
            for pipeline in pipelines:
                if len(seen) > limit:
                    break
                pipeline_id = _positive_int(pipeline.get("id"))
                if pipeline_id is None:
                    continue
                pipeline_jobs = store.fetch_pipeline_jobs(pipeline_id)
                eligible = [
                    job
                    for job in pipeline_jobs
                    if job.get("name") == target_job
                    and job.get("status") == "success"
                    and _has_archive_artifact(job)
                    and not _is_expired(job)
                    and _positive_int(job.get("id")) is not None
                ]
                for job in sorted(eligible, key=lambda item: int(item["id"]), reverse=True):
                    if len(seen) > limit:
                        break
                    try:
                        validate_gitlab_job(
                            job,
                            pipeline_jobs,
                            project_id=project_id,
                            default_branch=branch,
                            job_name=target_job,
                            require_manual=False,
                            allowed_statuses=frozenset({"success"}),
                            check_first_attempt=False,
                        )
                    except ValueError:
                        continue
                    job_id = int(job["id"])
                    extracted = Path(tmp) / f"job-{job_id}"
                    try:
                        store.fetch({"id": job_id}, extracted)
                    except (FileNotFoundError, OSError, ValueError) as exc:
                        raise RuntimeError(
                            f"History artifact for GitLab job {job_id} was listed but could not "
                            f"be downloaded: {exc}"
                        ) from exc
                    candidates: list[tuple[str | None, Path]] = []
                    if (extracted / "runs").is_dir():
                        candidates.append((None, extracted))
                    for subdir in ("staged-results", "results"):
                        nested = extracted / subdir
                        if nested.is_dir() and (nested / "runs").is_dir():
                            candidates.append((None, nested))
                    for child in sorted(extracted.iterdir()):
                        if not child.is_dir():
                            continue
                        match = snap_pattern.fullmatch(child.name)
                        if match and (child / "runs").is_dir():
                            candidates.append((match.group(1), child))
                    for expected_id, store_dir in candidates:
                        for run_id in run_ids(store_dir):
                            if len(seen) > limit:
                                break
                            if expected_id is not None and run_id != expected_id:
                                raise ValueError(
                                    "GitLab history snapshot directory does not match its run ID."
                                )
                            if run_id in seen:
                                continue
                            verified = verify_run(store_dir / "runs" / run_id)
                            if verified.manifest.get("revision", 1) != 1:
                                raise ValueError(
                                    "GitLab baseline history must contain revision 1 snapshots."
                                )
                            shutil.copytree(store_dir / "runs" / run_id, runs_root / run_id)
                            seen.add(run_id)
                            found_any = True
        if not found_any:
            raise FileNotFoundError(
                f"No default-branch history found for GitLab job {target_job!r} on {branch!r}."
            )
    except Exception:
        if output.exists():
            shutil.rmtree(output)
        raise

    all_ids = sorted(seen)
    more_available = len(all_ids) > limit
    if more_available:
        for old_id in all_ids[:-limit]:
            shutil.rmtree(runs_root / old_id)
    source = {"kind": GITLAB_HISTORY_SOURCE_KIND, "location": store.repo, "ref": branch}
    rebuild_index(
        output,
        limit=limit,
        source=source,
        more_available=True if more_available else None,
    )
    return {"runs": all_ids[-limit:], "more_available": more_available, "source": source}


GITLAB_STAGED_REVIEW_DIR = "review-artifacts"
GITLAB_REVIEW_SITE_PREFIXES = ("livingproof-report-site-", "livingproof-review-site-")


def gitlab_review_artifact_roots(extracted: Path) -> list[Path]:
    """Return artifact roots, including the staged review-artifacts directory."""
    roots = [extracted]
    nested = extracted / GITLAB_STAGED_REVIEW_DIR
    if nested.is_dir() and not nested.is_symlink():
        roots.append(nested)
    return roots


def gitlab_retained_site_dir(root: Path, run_id: str, rank: int, site_prefix: str) -> Path | None:
    """Find the retained review site, accepting the earlier GitLab staging prefix."""
    found: list[Path] = []
    prefixes = [site_prefix, *[p for p in GITLAB_REVIEW_SITE_PREFIXES if p != site_prefix]]
    for prefix in prefixes:
        path = root / f"{prefix}{run_id}-r{rank}"
        if path.is_symlink():
            raise ValueError("Unsafe symlink in retained GitLab review report.")
        if path.is_dir():
            found.append(path)
    if len(found) > 1:
        raise ValueError("Duplicate retained GitLab review report for one revision.")
    return found[0] if found else None
