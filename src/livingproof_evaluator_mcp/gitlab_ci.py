# SPDX-License-Identifier: Apache-2.0
"""GitLab CI provenance validation, submission URLs, and artifact access."""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from hashlib import file_digest
from pathlib import Path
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
MAX_HISTORY_LIMIT = 20
_MAX_API_PAGES = 20
_MAX_ARTIFACT_BYTES = 256 * 1024 * 1024
_MAX_JSON_BYTES = 16 * 1024 * 1024

_ID = re.compile(r"[1-9][0-9]*")
_SEGMENT = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,254})")
_JOB_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._:/-]{0,127}")
_GITHUB_SUBMISSION_URL = re.compile(
    r"https://github\.com/([A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+)"
    r"/actions/workflows/submit-review\.yml"
)
_SHA = re.compile(r"[0-9a-fA-F]{40,64}")


def detect_provider(context: Mapping[str, str] | None = None) -> str:
    """Return ``gitlab`` inside a GitLab CI job, otherwise ``github``."""
    env = os.environ if context is None else context
    return PROVIDER_GITLAB if env.get("GITLAB_CI") == "true" else PROVIDER_GITHUB


def validate_gitlab_server_url(url: str) -> str:
    """Validate and normalize an HTTPS GitLab server origin without path or query."""
    if not isinstance(url, str) or not url or any(c.isspace() or c == "\\" for c in url):
        raise ValueError(
            "Specify an HTTPS GitLab server origin such as https://gitlab.com "
            "(no trailing slash, path, query, or fragment)."
        )
    parsed = urllib.parse.urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or url.endswith("/")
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
    if not isinstance(path, str) or not path or any(c.isspace() or c == "\\" for c in path):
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
    if not _ID.fullmatch(target):
        raise ValueError("Specify a positive integer GitLab pipeline ID or omit it.")
    return f"{origin}/{path}/-/pipelines/{target}"


def parse_submission_url(url: str, *, gitlab_server_url: str | None = None) -> dict[str, str]:
    """Parse a configured GitHub workflow URL or GitLab review pipeline URL."""
    if not isinstance(url, str) or not url or any(c.isspace() or c == "\\" for c in url):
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
    if url.startswith(prefix):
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
                    return {
                        "provider": PROVIDER_GITLAB,
                        "server_url": origin,
                        "repository": project_path,
                        "url": url,
                    }
    raise ValueError(
        "Specify an HTTPS GitHub URL for the report owner's submit-review.yml "
        "or a GitLab review pipeline URL."
    )


def _positive_int(value: Any) -> int | None:
    if type(value) is int and value >= 1:
        return value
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
        or job.get("retried") is True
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
        entry_pipeline_id = (
            _positive_int(entry_pipeline.get("id"))
            if isinstance(entry_pipeline, Mapping)
            else pipeline_id
        )
        if entry_id is None:
            if entry_name == job_name:
                return False
            continue
        if entry_id == job_id:
            if (
                entry_name != job_name
                or entry_pipeline_id != pipeline_id
                or entry.get("retried") is True
            ):
                return False
            matches += 1
        elif entry_name == job_name and entry_pipeline_id == pipeline_id and entry_id < job_id:
            return False
    return matches == 1


def validate_gitlab_job(
    job: Mapping[str, Any] | None,
    pipeline_jobs: Sequence[Mapping[str, Any]] | None,
    *,
    project_id: str | int,
    default_branch: str,
    job_name: str,
    require_manual: bool = False,
    allowed_statuses: frozenset[str] = frozenset({"success"}),
    expected_job_id: str | int | None = None,
    expected_pipeline_id: str | int | None = None,
    expected_source: str | None = None,
    expected_sha: str | None = None,
    expected_actor: str | None = None,
    expected_actor_id: str | int | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Validate a GitLab CI job and its pipeline against trusted-run rules."""
    if not isinstance(job, Mapping) or pipeline_jobs is None:
        raise ValueError(
            "GitLab job and pipeline job history (include_retried=true) are required "
            "to verify caller identity and reject reruns."
        )
    if not default_branch or not valid_gitlab_job_name(job_name):
        raise ValueError("Specify the default branch and a valid GitLab job name.")
    expected_project = _positive_int(int(project_id)) if _ID.fullmatch(str(project_id)) else None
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
        raise ValueError(
            f"Use the default branch {default_branch!r}; got ref {job.get('ref')!r}."
        )
    if job.get("status") not in allowed_statuses:
        raise ValueError(
            f"GitLab job status {job.get('status')!r} is not eligible "
            f"(expected one of {sorted(allowed_statuses)})."
        )
    if require_manual and "when" in job and job.get("when") != "manual":
        raise ValueError("GitLab review intake must be a manual job on the default branch.")

    pipeline = job.get("pipeline")
    if not isinstance(pipeline, Mapping):
        raise ValueError("GitLab job is missing pipeline metadata.")
    pipeline_id = _positive_int(pipeline.get("id"))
    if pipeline_id is None or pipeline.get("project_id") != expected_project:
        raise ValueError("GitLab job pipeline does not belong to this project.")
    if expected_pipeline_id is not None and str(pipeline_id) != str(expected_pipeline_id):
        raise ValueError("GitLab job pipeline ID does not match the running pipeline.")
    if pipeline.get("ref") != default_branch:
        raise ValueError(
            f"GitLab pipeline ref {pipeline.get('ref')!r} is not the default branch "
            f"{default_branch!r}."
        )
    source = pipeline.get("source")
    if source not in GITLAB_ALLOWED_PIPELINE_SOURCES:
        raise ValueError(
            f"GitLab pipeline source {source!r} is not eligible "
            "(merge request, schedule, trigger, and child pipelines are rejected)."
        )
    if expected_source is not None and source != expected_source:
        raise ValueError(
            f"GitLab pipeline source {source!r} does not match {expected_source!r}."
        )
    pipeline_sha = pipeline.get("sha")
    if expected_sha is not None and (
        not isinstance(pipeline_sha, str)
        or not _SHA.fullmatch(pipeline_sha)
        or pipeline_sha.casefold() != expected_sha.casefold()
    ):
        raise ValueError("GitLab pipeline commit SHA does not match the running job SHA.")
    commit = job.get("commit")
    if (
        isinstance(commit, Mapping)
        and "id" in commit
        and isinstance(pipeline_sha, str)
        and commit.get("id") != pipeline_sha
    ):
        raise ValueError("GitLab job commit does not match its pipeline SHA.")

    user = job.get("user")
    if not isinstance(user, Mapping):
        raise ValueError("GitLab job is missing the user who started it.")
    actor_id = _positive_int(user.get("id"))
    actor = user.get("username")
    if actor_id is None or not valid_gitlab_username(str(actor or "")):
        raise ValueError("GitLab must identify a valid user account for the job.")
    if expected_actor_id is not None and str(actor_id) != str(expected_actor_id):
        raise ValueError("GitLab job user ID does not match GITLAB_USER_ID.")
    if expected_actor is not None and actor != expected_actor:
        raise ValueError("GitLab job username does not match GITLAB_USER_LOGIN.")

    if not is_first_job_attempt(job, pipeline_jobs):
        raise ValueError(
            "Use the first attempt of the GitLab review job; retried jobs are rejected."
        )

    return dict(job), dict(pipeline), dict(user)


def safe_extract_zip(archive: Path, target: Path) -> None:
    """Extract ``archive`` into ``target`` after rejecting unsafe or duplicate members."""
    with ZipFile(archive) as payload:
        names = payload.namelist()
        for info in payload.infolist():
            relative = info.filename.rstrip("/")
            if (
                not relative
                or "\\" in relative
                or ":" in relative
                or any(part in {"", ".", ".."} for part in relative.split("/"))
                or (info.external_attr >> 16) & 0o170000 == 0o120000
            ):
                raise ValueError("Unsafe results archive member.")
        if len(names) != len(set(names)):
            raise ValueError("Duplicate results archive member.")
        payload.extractall(target)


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


class _SafeHttpsRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Allow only HTTPS redirects and strip GitLab auth headers across origins."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old = urllib.parse.urlsplit(req.full_url)
        new = urllib.parse.urlsplit(newurl)
        if new.scheme != "https" or not new.hostname or new.username or new.password:
            raise ValueError("Refusing non-HTTPS redirect from GitLab API.")
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is None:
            return None
        if (old.scheme, old.netloc.casefold()) != (new.scheme, new.netloc.casefold()):
            for header_name in ("Private-token", "Job-token", "Authorization"):
                redirected.remove_header(header_name)
                redirected.unredirected_hdrs.pop(header_name, None)
        return redirected


def _default_urlopen(request: urllib.request.Request, timeout: int = 30):
    opener = urllib.request.build_opener(_SafeHttpsRedirectHandler)
    return opener.open(request, timeout=timeout)


def _validate_api_v4_url(api_v4_url: str, server_url: str | None = None) -> str:
    if not isinstance(api_v4_url, str) or not api_v4_url or any(c.isspace() for c in api_v4_url):
        raise ValueError("Specify an HTTPS GitLab API v4 URL such as https://gitlab.com/api/v4.")
    parsed = urllib.parse.urlsplit(api_v4_url)
    normalized = api_v4_url.rstrip("/")
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or not normalized.endswith("/api/v4")
    ):
        raise ValueError("Specify an HTTPS GitLab API v4 URL such as https://gitlab.com/api/v4.")
    if server_url:
        origin = validate_gitlab_server_url(server_url)
        if f"{parsed.scheme}://{parsed.netloc}".casefold() != origin.casefold():
            raise ValueError("GitLab API v4 URL must match the configured GitLab server origin.")
    return normalized


def _gitlab_get_json(url: str, headers: Mapping[str, str]) -> tuple[Any, str]:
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


def _gitlab_get_bytes(url: str, headers: Mapping[str, str]) -> bytes:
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
        stamp = datetime.fromisoformat(str(expires).replace("Z", "+00:00"))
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
    ):
        self.repo = validate_gitlab_project_path(project_path)
        self.server_url = validate_gitlab_server_url(server_url)
        self.api_v4_url = _validate_api_v4_url(
            api_v4_url or f"{self.server_url}/api/v4", self.server_url
        )
        if not valid_gitlab_job_name(intake_job) or not valid_gitlab_job_name(producer_job):
            raise ValueError("Specify valid GitLab job names for producer and intake jobs.")
        self.intake_job = intake_job
        self.producer_job = producer_job
        self._project_id = (
            _positive_int(int(project_id))
            if project_id is not None and _ID.fullmatch(str(project_id))
            else None
        )
        if project_id is not None and self._project_id is None:
            raise ValueError("GitLab project ID must be a positive integer.")
        self._default_branch = default_branch
        self._auth_headers = dict(auth_headers) if auth_headers is not None else None
        self._json_fetcher = json_fetcher or _gitlab_get_json
        self._bytes_fetcher = bytes_fetcher or _gitlab_get_bytes
        self._project_cache: dict[str, Any] | None = None
        self._jobs: dict[int, dict[str, Any]] = {}
        self._pipeline_jobs: dict[int, list[dict[str, Any]]] = {}

    def _headers(self) -> Mapping[str, str]:
        if self._auth_headers is None:
            self._auth_headers = gitlab_auth_headers()
        return self._auth_headers

    def _project_key(self) -> str:
        return str(self._project_id) if self._project_id is not None else urllib.parse.quote(
            self.repo, safe=""
        )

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
        for _ in range(_MAX_API_PAGES):
            payload, next_page = self._get_json(f"{path}{separator}per_page=100&page={page}")
            if not isinstance(payload, list):
                raise ValueError("Expected a JSON list from the GitLab API.")
            items.extend(payload)
            if not next_page or not _ID.fullmatch(next_page) or int(next_page) <= page:
                break
            page = int(next_page)
        return items

    def project_info(self) -> dict[str, Any]:
        if self._project_cache is None:
            info, _ = self._get_json(f"projects/{self._project_key()}")
            if not isinstance(info, dict):
                raise ValueError(f"Could not read GitLab project metadata for {self.repo}.")
            self._project_cache = info
            if self._project_id is None and _positive_int(info.get("id")) is not None:
                self._project_id = info["id"]
        return self._project_cache

    def project_id(self) -> int:
        if self._project_id is None:
            info = self.project_info()
            pid = _positive_int(info.get("id"))
            if pid is None:
                raise ValueError(f"Could not determine GitLab project ID for {self.repo}.")
            self._project_id = pid
        return self._project_id

    def default_branch(self) -> str:
        if not self._default_branch:
            info = self.project_info()
            branch = info.get("default_branch")
            if not isinstance(branch, str) or not branch:
                raise ValueError(f"Could not determine default branch for {self.repo}.")
            self._default_branch = branch
        return self._default_branch

    def fetch_job(self, job_id: int | str) -> dict[str, Any]:
        if not _ID.fullmatch(str(job_id)):
            raise ValueError("GitLab job ID must be a positive integer.")
        numeric = int(job_id)
        if numeric not in self._jobs:
            job, _ = self._get_json(f"projects/{self._project_key()}/jobs/{numeric}")
            if not isinstance(job, dict):
                raise ValueError(f"Could not read GitLab job {numeric}.")
            self._jobs[numeric] = job
        return self._jobs[numeric]

    def fetch_pipeline_jobs(self, pipeline_id: int | str) -> list[dict[str, Any]]:
        if not _ID.fullmatch(str(pipeline_id)):
            raise ValueError("GitLab pipeline ID must be a positive integer.")
        numeric = int(pipeline_id)
        if numeric not in self._pipeline_jobs:
            jobs = self._get_paginated(
                f"projects/{self._project_key()}/pipelines/{numeric}/jobs?include_retried=true"
            )
            self._pipeline_jobs[numeric] = [entry for entry in jobs if isinstance(entry, dict)]
        return self._pipeline_jobs[numeric]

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
            job = self.fetch_job(job_id)
            pipeline_id = (job.get("pipeline") or {}).get("id")
            if _positive_int(pipeline_id) is None:
                return False
            pipeline_jobs = self.fetch_pipeline_jobs(pipeline_id)
            validate_gitlab_job(
                job,
                pipeline_jobs,
                project_id=self.project_id(),
                default_branch=self.default_branch(),
                job_name=job_name,
                require_manual=(job_name == self.intake_job),
                allowed_statuses=frozenset({"success"}),
                expected_job_id=job_id,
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
                descriptor = {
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
                yield descriptor

    def fetch_zip(self, artifact: Mapping[str, Any]) -> bytes:
        job_id = int(artifact["id"])
        if job_id < 1:
            raise ValueError("Invalid GitLab job artifact ID.")
        url = f"{self.api_v4_url}/projects/{self._project_key()}/jobs/{job_id}/artifacts"
        return self._bytes_fetcher(url, self._headers())

    def fetch(self, artifact: Mapping[str, Any], target: Path) -> None:
        job_id = int(artifact["id"])
        if job_id < 1 or target.exists():
            raise ValueError("Invalid or duplicate artifact download.")
        target.mkdir(parents=True)
        archive = target.parent / f"{job_id}.zip"
        try:
            archive.write_bytes(self.fetch_zip(artifact))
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
    import shutil
    from tempfile import TemporaryDirectory

    from livingproof_results import rebuild_index, run_ids, verify_run

    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_HISTORY_LIMIT:
        raise ValueError(f"History limit must be an integer between 1 and {MAX_HISTORY_LIMIT}.")
    target_job = job_name or store.producer_job
    if not valid_gitlab_job_name(target_job):
        raise ValueError("Specify a valid GitLab producer job name.")
    branch = store.default_branch()
    project_id = store.project_id()

    if output.exists():
        raise ValueError("Use a new output directory for GitLab history.")
    runs_root = output / "runs"
    runs_root.mkdir(parents=True)
    seen: set[str] = set()
    snap_pattern = re.compile(rf"{re.escape(prefix)}([0-9a-f-]+)-r1")
    pipelines = sorted(
        store.list_pipelines(ref=branch, status="success"),
        key=lambda item: int(item.get("id", 0)),
        reverse=True,
    )
    found_any = False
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
            ]
            for job in sorted(eligible, key=lambda item: int(item.get("id", 0)), reverse=True):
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
                    )
                except ValueError:
                    continue
                job_id = int(job["id"])
                extracted = Path(tmp) / f"job-{job_id}"
                try:
                    store.fetch({"id": job_id}, extracted)
                except (FileNotFoundError, OSError, ValueError) as exc:
                    raise RuntimeError(
                        f"History artifact for GitLab job {job_id} was listed but could not be "
                        f"downloaded: {exc}"
                    ) from exc
                candidates: list[Path] = []
                if (extracted / "runs").is_dir():
                    candidates.append(extracted)
                for child in sorted(extracted.iterdir()):
                    if child.is_dir() and snap_pattern.fullmatch(child.name) and (
                        child / "runs"
                    ).is_dir():
                        candidates.append(child)
                for store_dir in candidates:
                    for run_id in run_ids(store_dir):
                        if run_id in seen:
                            continue
                        verify_run(store_dir / "runs" / run_id)
                        shutil.copytree(store_dir / "runs" / run_id, runs_root / run_id)
                        seen.add(run_id)
                        found_any = True
    if not found_any:
        shutil.rmtree(output)
        raise FileNotFoundError(
            f"No default-branch history found for GitLab job {target_job!r} on {branch!r}."
        )
    all_ids = sorted(seen)
    more_available = len(all_ids) > limit
    if more_available:
        for old_id in all_ids[:-limit]:
            shutil.rmtree(runs_root / old_id)
    source = {"kind": GITLAB_HISTORY_SOURCE_KIND, "location": store.repo, "ref": branch}
    rebuild_index(output, limit=limit, source=source)
    return {"runs": all_ids[-limit:], "more_available": more_available, "source": source}
