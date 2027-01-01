# SPDX-License-Identifier: Apache-2.0
"""Tests for GitLab CI review submission, provenance checks, URLs, and history."""

from __future__ import annotations

import io
import json
import shutil
import stat
import urllib.request
import zipfile
from hashlib import sha256
from pathlib import Path

import pytest
from click.testing import CliRunner
from livingproof_results import copy_golden, golden_run, rebuild_index, verify_run

from livingproof_evaluator_mcp import (
    gitlab_ci,
    review_handoff,
    review_history,
    review_publication,
    submit_review,
)
from livingproof_evaluator_mcp.cli import evaluator_mcp
from livingproof_evaluator_mcp.report_reviews import compose

PROJECT_PATH = "anybotics/robots/anymal-reports"
PROJECT_ID = 7742
PIPELINE_ID = 9001
JOB_ID = 55001
SHA = "a" * 40
ACTOR = "alice.reviewer"
ACTOR_ID = 314
SERVER_URL = "https://gitlab.com"
PIPELINE_URL = f"{SERVER_URL}/{PROJECT_PATH}/-/pipelines/new"
PROTECTED_BRANCHES = [{"name": "main", "allow_force_push": False}]


@pytest.fixture
def saved(tmp_path: Path) -> Path:
    return golden_run(copy_golden(tmp_path / "results"))


@pytest.fixture
def gitlab_context() -> dict[str, str]:
    return {
        "GITLAB_CI": "true",
        "CI_SERVER_URL": SERVER_URL,
        "CI_API_V4_URL": f"{SERVER_URL}/api/v4",
        "CI_PROJECT_PATH": PROJECT_PATH,
        "CI_PROJECT_ID": str(PROJECT_ID),
        "CI_PIPELINE_ID": str(PIPELINE_ID),
        "CI_PIPELINE_SOURCE": "api",
        "CI_JOB_ID": str(JOB_ID),
        "CI_JOB_NAME": "submit-review",
        "CI_COMMIT_REF_PROTECTED": "true",
        "CI_DEFAULT_BRANCH": "main",
        "CI_COMMIT_BRANCH": "main",
        "CI_COMMIT_REF_NAME": "main",
        "CI_COMMIT_SHA": SHA,
        "GITLAB_USER_LOGIN": ACTOR,
        "GITLAB_USER_ID": str(ACTOR_ID),
    }


@pytest.fixture
def gitlab_job() -> dict:
    return {
        "id": JOB_ID,
        "name": "submit-review",
        "status": "running",
        "tag": False,
        "ref": "main",
        "commit": {"id": SHA},
        "pipeline": {
            "id": PIPELINE_ID,
            "project_id": PROJECT_ID,
            "ref": "main",
            "sha": SHA,
            "source": "api",
            "status": "success",
            "user": {"id": ACTOR_ID, "username": ACTOR},
        },
        "user": {"id": ACTOR_ID, "username": ACTOR, "bot": False, "state": "active"},
    }


@pytest.fixture
def payload() -> dict[str, str]:
    return {
        "run_id": "01a262d6-8ef7-7460-90a3-986c13a3f1a0",
        "run_sha256": "b" * 64,
        "request_id": "gitlab-review-1",
        "verdict": "ADVISORY",
        "rationale": "Verified recorded motion and contact evidence.",
        "assisting_client": "claude",
    }


def _zip_directory(source: Path) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path in sorted(source.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(source).as_posix())
    return buffer.getvalue()


def _fake_assembler(staged: Path, output: Path) -> None:
    output.mkdir(parents=True)
    shutil.copytree(staged / "runs", output / "runs")
    (output / "index.json").write_text(
        (staged / "index.json").read_text(encoding="utf-8"), encoding="utf-8"
    )


def _write_gitlab_receipt(
    folder: Path,
    context: dict[str, str],
    job: dict,
    review_payload: dict[str, str],
    *,
    intake_job: str = gitlab_ci.GITLAB_DEFAULT_INTAKE_JOB,
) -> None:
    folder.mkdir()
    assert submit_review.receive_gitlab(
        context,
        {"inputs": review_payload},
        folder,
        job=job,
        protected_branches=PROTECTED_BRANCHES,
        intake_job=intake_job,
    )


def _project_record(
    project_id: int = PROJECT_ID,
    path: str = PROJECT_PATH,
    default_branch: str = "main",
) -> dict:
    return {
        "id": project_id,
        "path_with_namespace": path,
        "default_branch": default_branch,
    }


def test_trusted_gitlab_submission_writes_provider_bound_receipt(
    gitlab_context: dict[str, str],
    gitlab_job: dict,
    payload: dict[str, str],
    tmp_path: Path,
) -> None:
    env_inputs = {
        "REVIEW_RUN_ID": payload["run_id"],
        "REVIEW_RUN_SHA256": payload["run_sha256"],
        "REVIEW_REQUEST_ID": payload["request_id"],
        "REVIEW_VERDICT": payload["verdict"],
        "REVIEW_RATIONALE": payload["rationale"],
        "REVIEW_ASSISTING_CLIENT": payload["assisting_client"],
    }
    event = submit_review.gitlab_event_from_env(gitlab_context | env_inputs)
    accepted = submit_review.receive_gitlab(
        gitlab_context,
        event,
        tmp_path,
        job=gitlab_job,
        protected_branches=PROTECTED_BRANCHES,
    )
    assert accepted is True
    raw = (tmp_path / "submitted-payload.json").read_bytes()
    meta = json.loads((tmp_path / "accepted-review.json").read_text(encoding="utf-8"))
    assert json.loads(raw) == payload
    assert meta["format"] == submit_review.FORMAT
    assert meta["provider"] == "gitlab"
    assert meta["server_url"] == SERVER_URL
    assert meta["repository"] == PROJECT_PATH
    assert meta["project_id"] == str(PROJECT_ID)
    assert meta["workflow"] == "submit-review"
    assert meta["pipeline_id"] == str(PIPELINE_ID)
    assert meta["workflow_run_id"] == str(JOB_ID)
    assert meta["actor"] == ACTOR
    assert meta["actor_id"] == str(ACTOR_ID)
    assert meta["payload_sha256"] == sha256(raw).hexdigest()


def test_gitlab_dry_run_writes_nothing(
    gitlab_context: dict[str, str],
    gitlab_job: dict,
    payload: dict[str, str],
    tmp_path: Path,
) -> None:
    accepted = submit_review.receive_gitlab(
        gitlab_context,
        {"inputs": payload | {"dry_run": "true"}},
        tmp_path,
        job=gitlab_job,
        protected_branches=PROTECTED_BRANCHES,
    )
    assert accepted is False
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("env_override", "job_override"),
    [
        ({"CI_COMMIT_BRANCH": "feature/branch", "CI_COMMIT_REF_NAME": "feature/branch"}, {}),
        ({"CI_COMMIT_TAG": "v1.0.0"}, {"tag": True}),
        ({"CI_COMMIT_REF_NAME": "other"}, {}),
        ({"CI_COMMIT_REF_NAME": ""}, {}),
        ({"CI_COMMIT_SHA": ""}, {}),
        ({"CI_PIPELINE_SOURCE": "merge_request_event"}, {}),
        ({"CI_COMMIT_REF_PROTECTED": "false"}, {}),
        ({"CI_PIPELINE_SOURCE": "push"}, {}),
        ({"CI_PIPELINE_SOURCE": "web"}, {}),
        ({}, {"ref": "feature/branch"}),
        (
            {},
            {
                "pipeline": {
                    "id": PIPELINE_ID,
                    "project_id": PROJECT_ID,
                    "ref": "feature/branch",
                    "sha": SHA,
                    "source": "api",
                }
            },
        ),
        (
            {},
            {
                "pipeline": {
                    "id": PIPELINE_ID,
                    "project_id": True,
                    "ref": "main",
                    "sha": SHA,
                    "source": "api",
                }
            },
        ),
        ({}, {"tag": True}),
    ],
)
def test_rejects_non_default_branch_and_ineligible_gitlab_trigger(
    gitlab_context: dict[str, str],
    gitlab_job: dict,
    payload: dict[str, str],
    tmp_path: Path,
    env_override: dict[str, str],
    job_override: dict,
) -> None:
    job = gitlab_job | job_override
    with pytest.raises(ValueError):
        submit_review.receive_gitlab(
            gitlab_context | env_override,
            {"inputs": payload},
            tmp_path,
            job=job,
            pipeline_jobs=[job],
        )
    assert list(tmp_path.iterdir()) == []


def test_rejects_omitted_when_field(gitlab_job: dict) -> None:
    without_when = {k: v for k, v in gitlab_job.items() if k != "when"}
    with pytest.raises(ValueError, match="manual"):
        gitlab_ci.validate_gitlab_job(
            without_when,
            [without_when | {"retried": False}],
            project_id=PROJECT_ID,
            default_branch="main",
            job_name="submit-review",
            require_manual=True,
            allowed_statuses=frozenset({"running", "success"}),
        )


def test_rejects_gitlab_rerun_and_missing_api_history(gitlab_job: dict) -> None:
    job_with_flags = gitlab_job | {"retried": False}
    with pytest.raises(ValueError, match="include_retried"):
        gitlab_ci.validate_gitlab_job(
            job_with_flags,
            None,
            project_id=PROJECT_ID,
            default_branch="main",
            job_name="submit-review",
            allowed_statuses=frozenset({"running", "success"}),
            check_first_attempt=True,
        )
    with pytest.raises(ValueError, match="include_retried"):
        gitlab_ci.validate_gitlab_job(
            None,
            [job_with_flags],
            project_id=PROJECT_ID,
            default_branch="main",
            job_name="submit-review",
            allowed_statuses=frozenset({"running", "success"}),
            check_first_attempt=True,
        )

    retried = gitlab_job | {"retried": True}
    with pytest.raises(ValueError, match="first attempt"):
        gitlab_ci.validate_gitlab_job(
            retried,
            [retried],
            project_id=PROJECT_ID,
            default_branch="main",
            job_name="submit-review",
            allowed_statuses=frozenset({"running", "success"}),
            check_first_attempt=True,
        )

    earlier_attempt = gitlab_job | {"id": JOB_ID - 1, "retried": True}
    with pytest.raises(ValueError, match="first attempt"):
        gitlab_ci.validate_gitlab_job(
            job_with_flags,
            [earlier_attempt, job_with_flags],
            project_id=PROJECT_ID,
            default_branch="main",
            job_name="submit-review",
            allowed_statuses=frozenset({"running", "success"}),
            check_first_attempt=True,
        )


def test_is_first_job_attempt_rejects_malformed_pipeline_and_non_bool_retried(
    gitlab_job: dict,
) -> None:
    bad_pipeline = gitlab_job | {"id": JOB_ID - 1, "pipeline": {"id": "bad"}, "retried": True}
    assert not gitlab_ci.is_first_job_attempt(gitlab_job, [bad_pipeline, gitlab_job])
    missing_retried = {k: v for k, v in gitlab_job.items() if k != "retried"}
    assert not gitlab_ci.is_first_job_attempt(missing_retried, [missing_retried])


@pytest.mark.parametrize(
    ("env_override", "job_override"),
    [
        ({"GITLAB_USER_LOGIN": "other.user"}, {}),
        ({"GITLAB_USER_ID": "999"}, {}),
        ({"GITLAB_TRIGGERING_USER_LOGIN": "other.user"}, {}),
        ({"CI_TRIGGERING_USER_LOGIN": "other.user"}, {}),
        ({}, {"user": {"id": ACTOR_ID, "username": "other.user"}}),
        ({}, {"user": {"id": 999, "username": ACTOR}}),
        ({}, {"user": {"id": ACTOR_ID, "username": 123}}),
        ({}, {"user": None}),
    ],
)
def test_rejects_mismatched_gitlab_user(
    gitlab_context: dict[str, str],
    gitlab_job: dict,
    payload: dict[str, str],
    tmp_path: Path,
    env_override: dict[str, str],
    job_override: dict,
) -> None:
    job = gitlab_job | job_override
    with pytest.raises((TypeError, ValueError)):
        submit_review.receive_gitlab(
            gitlab_context | env_override,
            {"inputs": payload},
            tmp_path,
            job=job,
            pipeline_jobs=[job],
        )
    assert list(tmp_path.iterdir()) == []


def test_rejects_mismatched_pipeline_creator_on_manual_intake(
    gitlab_context: dict[str, str],
    gitlab_job: dict,
    payload: dict[str, str],
    tmp_path: Path,
) -> None:
    spoofed = gitlab_job | {
        "pipeline": gitlab_job["pipeline"] | {"user": {"id": 999, "username": "other.user"}}
    }
    with pytest.raises(ValueError, match="pipeline creator"):
        submit_review.receive_gitlab(
            gitlab_context,
            {"inputs": payload},
            tmp_path,
            job=spoofed,
            protected_branches=PROTECTED_BRANCHES,
        )


def test_project_info_verifies_id_path_and_default_branch() -> None:
    bad_cases = [
        _project_record(project_id=999),
        _project_record(path="attacker/other"),
        _project_record(default_branch="develop"),
    ]
    for record in bad_cases:
        store = gitlab_ci.GitLabStore(
            PROJECT_PATH,
            server_url=SERVER_URL,
            project_id=PROJECT_ID,
            default_branch="main",
            auth_headers={"PRIVATE-TOKEN": "tok"},
            json_fetcher=lambda _url, _hdr, r=record: (r, ""),
        )
        with pytest.raises(ValueError):
            store.project_info()


def test_pagination_fails_closed_on_bad_header_or_truncation() -> None:
    store_bad = gitlab_ci.GitLabStore(
        PROJECT_PATH,
        server_url=SERVER_URL,
        auth_headers={"PRIVATE-TOKEN": "tok"},
        json_fetcher=lambda _url, _hdr: ([], "not-a-page"),
    )
    with pytest.raises(ValueError, match="X-Next-Page"):
        store_bad._get_paginated("projects/1/pipelines")

    def endless(url: str, _hdr: dict[str, str]):
        page = int(url.rsplit("page=", 1)[1])
        return [{"id": page}], str(page + 1)

    store_truncated = gitlab_ci.GitLabStore(
        PROJECT_PATH,
        server_url=SERVER_URL,
        auth_headers={"PRIVATE-TOKEN": "tok"},
        json_fetcher=endless,
    )
    with pytest.raises(ValueError, match="pagination exceeded"):
        store_truncated._get_paginated("projects/1/pipelines")


def test_safe_extract_zip_rejects_traversal_symlinks_collisions_and_special_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def make_zip(path: Path, writer) -> Path:
        with zipfile.ZipFile(path, "w") as archive:
            writer(archive)
        return path

    def assert_rejected(zip_path: Path, name: str) -> None:
        dest = tmp_path / name
        with pytest.raises(ValueError):
            gitlab_ci.safe_extract_zip(zip_path, dest)

    assert_rejected(
        make_zip(tmp_path / "trav.zip", lambda z: z.writestr("../escape.txt", "x")), "trav"
    )
    sym_zip = tmp_path / "sym.zip"
    with zipfile.ZipFile(sym_zip, "w") as archive:
        info = zipfile.ZipInfo("link")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(info, "/etc/passwd")
    assert_rejected(sym_zip, "sym")

    fifo_zip = tmp_path / "fifo.zip"
    with zipfile.ZipFile(fifo_zip, "w") as archive:
        info = zipfile.ZipInfo("pipe")
        info.external_attr = (stat.S_IFIFO | 0o600) << 16
        archive.writestr(info, "")
    assert_rejected(fifo_zip, "fifo")

    assert_rejected(
        make_zip(
            tmp_path / "dup.zip", lambda z: (z.writestr("a.txt", "1"), z.writestr("A.txt", "2"))
        ),
        "dup",
    )
    assert_rejected(
        make_zip(
            tmp_path / "collide.zip",
            lambda z: (z.writestr("foo", "1"), z.writestr("foo/bar", "2")),
        ),
        "collide",
    )
    assert_rejected(
        make_zip(
            tmp_path / "dirfile.zip",
            lambda z: (z.writestr("foo/", ""), z.writestr("foo", "1")),
        ),
        "dirfile",
    )

    monkeypatch.setattr(gitlab_ci, "_MAX_ZIP_TOTAL_BYTES", 10)
    assert_rejected(
        make_zip(tmp_path / "bomb.zip", lambda z: z.writestr("big.txt", "a" * 20)), "bomb"
    )


def test_submission_url_validation_and_self_managed_gitlab() -> None:
    assert gitlab_ci.parse_submission_url(PIPELINE_URL) == {
        "provider": "gitlab",
        "server_url": SERVER_URL,
        "repository": PROJECT_PATH,
        "url": PIPELINE_URL,
    }
    pinned = f"{SERVER_URL}/{PROJECT_PATH}/-/pipelines/{PIPELINE_ID}"
    assert gitlab_ci.parse_submission_url(pinned)["pipeline_id"] == str(PIPELINE_ID)

    self_managed = "https://gitlab.anybotics.example"
    custom = f"{self_managed}/robotics/anymal/-/pipelines/new"
    with pytest.raises(ValueError):
        gitlab_ci.parse_submission_url(custom)
    assert gitlab_ci.parse_submission_url(custom, gitlab_server_url=self_managed) == {
        "provider": "gitlab",
        "server_url": self_managed,
        "repository": "robotics/anymal",
        "url": custom,
    }

    for bad in (
        f"https://gitlab.com.evil.invalid/{PROJECT_PATH}/-/pipelines/new",
        "https://github.com.evil.invalid/org/repo/actions/workflows/submit-review.yml",
        f"{PIPELINE_URL}?ref=feature",
        f"http://gitlab.com/{PROJECT_PATH}/-/pipelines/new",
        f"https://user:pass@gitlab.com/{PROJECT_PATH}/-/pipelines/new",
        "https://gitlab.com/only-one/-/pipelines/new",
        "https://gitlab.com/group/../escape/-/pipelines/new",
        "https://gitlab.com?",
        "https://gitlab.com#",
    ):
        with pytest.raises(ValueError):
            gitlab_ci.parse_submission_url(bad)

    with pytest.raises(ValueError):
        gitlab_ci.validate_gitlab_server_url("https://gitlab.com:abc")
    with pytest.raises(ValueError):
        gitlab_ci.validate_gitlab_server_url("https://gitlab.com?")


def test_compose_accepts_gitlab_receipt_and_enforces_pinned_pipeline_id(
    saved: Path,
    gitlab_context: dict[str, str],
    gitlab_job: dict,
    tmp_path: Path,
) -> None:
    source = verify_run(saved)
    review_payload = {
        "run_id": source.id,
        "run_sha256": sha256((saved / "run.json").read_bytes()).hexdigest(),
        "request_id": "gitlab-compose-1",
        "verdict": "ADVISORY",
        "rationale": "Checked recorded MCAP and video.",
        "assisting_client": "claude",
    }
    receipt = tmp_path / "receipt"
    _write_gitlab_receipt(receipt, gitlab_context, gitlab_job, review_payload)

    github_url = "https://github.com/anybotics/anymal-reports/actions/workflows/submit-review.yml"
    with pytest.raises(ValueError, match="configured submission workflow"):
        compose(saved, tmp_path / "cross", [receipt], submission_workflow=github_url)

    wrong_pinned = f"{SERVER_URL}/{PROJECT_PATH}/-/pipelines/{PIPELINE_ID + 1}"
    with pytest.raises(ValueError, match="configured submission workflow"):
        compose(saved, tmp_path / "wrong-pin", [receipt], submission_workflow=wrong_pinned)

    out = tmp_path / "composed"
    result = CliRunner().invoke(
        evaluator_mcp,
        [
            "compose-review-run",
            "--run",
            str(saved),
            "--output",
            str(out),
            "--receipt",
            str(receipt),
            "--submission-workflow",
            PIPELINE_URL,
        ],
    )
    assert result.exit_code == 0, result.output
    composed = verify_run(out)
    guide = (out / "evaluators/ai-agent/output/review-instructions-v3.md").read_text()
    assert PIPELINE_URL in guide
    assert "GitLab review pipeline" in guide
    review_entry = composed.manifest["evaluators"][-1]
    review_result = json.loads(
        (out / "evaluators" / review_entry["id"] / "result.json").read_text(encoding="utf-8")
    )
    assert ("GitLab submitter", ACTOR) in [
        (fact["label"], fact["detail"]) for fact in review_result["descriptor"]["facts"]
    ]


def test_gitlab_handoff_validates_pipeline_id_and_rejects_cross_provider_collision(
    saved: Path,
    gitlab_context: dict[str, str],
    gitlab_job: dict,
    tmp_path: Path,
) -> None:
    completed_job = gitlab_job | {"status": "success"}
    receiver = review_handoff.select_gitlab_handoff(
        completed_job,
        job_id=JOB_ID,
        project_id=PROJECT_ID,
        default_branch="main",
        protected_branches=PROTECTED_BRANCHES,
        expected_actor=ACTOR,
        expected_actor_id=ACTOR_ID,
    )
    source = verify_run(saved)
    digest = sha256((saved / "run.json").read_bytes()).hexdigest()
    receipt = tmp_path / "receipt"
    _write_gitlab_receipt(
        receipt,
        gitlab_context,
        gitlab_job,
        {
            "run_id": source.id,
            "run_sha256": digest,
            "request_id": "handoff-1",
            "verdict": "ADVISORY",
            "rationale": "Checked.",
        },
    )
    review_handoff.validate_handoff_receipt(
        receipt,
        receiver=receiver,
        repository=PROJECT_PATH,
        reviewed_run=source.id,
        reviewed_digests={digest},
        provider="gitlab",
    )
    without_pipeline = {"id": JOB_ID, "actor": receiver["actor"]}
    with pytest.raises(ValueError, match="pipeline ID"):
        review_handoff.validate_handoff_receipt(
            receipt,
            receiver=without_pipeline,
            repository=PROJECT_PATH,
            reviewed_run=source.id,
            reviewed_digests={digest},
            provider="gitlab",
        )
    with pytest.raises(ValueError, match="Unsupported provider"):
        review_handoff.validate_handoff_receipt(
            receipt,
            receiver=receiver,
            repository=PROJECT_PATH,
            reviewed_run=source.id,
            reviewed_digests={digest},
            provider="bitbucket",
        )

    # Cross-provider actor_id collision must not be treated as a replay.
    gh_receipt = tmp_path / "gh-receipt"
    gh_receipt.mkdir()
    payload_bytes = (receipt / "submitted-payload.json").read_bytes()
    (gh_receipt / "submitted-payload.json").write_bytes(payload_bytes)
    (gh_receipt / "accepted-review.json").write_text(
        json.dumps(
            {
                "format": submit_review.FORMAT,
                "repository": "Example/repo",
                "workflow": submit_review.WORKFLOW,
                "workflow_run_id": "27",
                "actor": "gh-user",
                "actor_id": str(ACTOR_ID),
                "accepted_at": "2026-12-30T10:00:00Z",
                "payload_sha256": sha256(payload_bytes).hexdigest(),
            }
        ),
        encoding="utf-8",
    )
    _, gl_id = review_publication.receipt_identity(receipt)
    _, gh_id = review_publication.receipt_identity(gh_receipt)
    assert gl_id != gh_id


def test_gitlab_auth_headers_and_cross_origin_redirect_strip() -> None:
    assert gitlab_ci.gitlab_auth_headers({"GITLAB_TOKEN": "tok"}) == {"PRIVATE-TOKEN": "tok"}
    assert gitlab_ci.gitlab_auth_headers({"CI_JOB_TOKEN": "job"}) == {"JOB-TOKEN": "job"}
    with pytest.raises(ValueError, match="GITLAB_TOKEN"):
        gitlab_ci.gitlab_auth_headers({})

    handler = gitlab_ci._SafeHttpsRedirectHandler()
    request = urllib.request.Request(
        "https://gitlab.com/api/v4/projects/1/jobs/2/artifacts",
        headers={"PRIVATE-TOKEN": "secret-a", "JOB-TOKEN": "secret-b"},
    )
    redirected = handler.redirect_request(
        request, None, 302, "Found", {}, "https://storage.example/signed.zip"
    )
    assert redirected is not None
    assert not redirected.has_header("Private-token")
    assert not redirected.has_header("Job-token")
    with pytest.raises(ValueError, match="non-HTTPS"):
        handler.redirect_request(
            request, None, 302, "Found", {}, "http://storage.example/insecure.zip"
        )
    with pytest.raises(ValueError, match="non-HTTPS"):
        handler.redirect_request(
            request, None, 302, "Found", {}, "https://@storage.example/userinfo.zip"
        )


def test_gitlab_history_overlay_publication_and_store_defaults(
    saved: Path,
    gitlab_context: dict[str, str],
    gitlab_job: dict,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(review_history, "rga_history", None)
    run_id = verify_run(saved).id
    r1_store = tmp_path / "r1-store"
    copy_golden(r1_store)
    r1_zip = _zip_directory(r1_store)

    custom_server = "https://gitlab.anybotics.example"
    custom_context = gitlab_context | {
        "CI_SERVER_URL": custom_server,
        "CI_API_V4_URL": f"{custom_server}/api/v4",
        "CI_JOB_NAME": "review-intake",
    }
    custom_intake = gitlab_job | {
        "id": 4002,
        "name": "review-intake",
        "status": "success",
        "artifacts_file": {"filename": "artifacts.zip"},
        "pipeline": {
            "id": 8002,
            "project_id": PROJECT_ID,
            "ref": "main",
            "sha": SHA,
            "source": "api",
            "status": "success",
            "user": {"id": ACTOR_ID, "username": ACTOR},
        },
    }
    receipt = tmp_path / "receipt"
    _write_gitlab_receipt(
        receipt,
        custom_context | {"CI_JOB_ID": "4002", "CI_PIPELINE_ID": "8002"},
        custom_intake,
        {
            "run_id": run_id,
            "run_sha256": sha256((saved / "run.json").read_bytes()).hexdigest(),
            "request_id": "overlay-1",
            "verdict": "ADVISORY",
            "rationale": "Advisory review from GitLab.",
        },
        intake_job="review-intake",
    )
    bundle_dir = tmp_path / "r2-bundle"
    r2_results = bundle_dir / f"livingproof-results-{run_id}-r2" / "runs" / run_id
    compose(
        saved,
        r2_results,
        [receipt],
        revision=2,
        submission_workflow=f"{custom_server}/{PROJECT_PATH}/-/pipelines/new",
        public_run_url=f"run/{run_id}/",
        gitlab_server_url=custom_server,
        intake_job="review-intake",
    )
    site_dir = bundle_dir / f"livingproof-report-site-{run_id}-r2"
    shutil.copytree(r2_results, site_dir / run_id / "runs" / run_id)
    r2_receipts = site_dir / "_receipts" / "000002"
    r2_receipts.mkdir(parents=True)
    for filename in ("accepted-review.json", "submitted-payload.json"):
        shutil.copyfile(receipt / filename, r2_receipts / filename)
    r2_zip = _zip_directory(bundle_dir)

    producer_job = {
        "id": 4001,
        "name": "verify-job",
        "status": "success",
        "tag": False,
        "ref": "main",
        "retried": False,
        "artifacts_file": {"filename": "artifacts.zip"},
        "commit": {"id": SHA},
        "pipeline": {
            "id": 8001,
            "project_id": PROJECT_ID,
            "ref": "main",
            "sha": SHA,
            "source": "push",
            "status": "success",
        },
        "user": {"id": ACTOR_ID, "username": ACTOR},
    }
    mr_pipeline = {
        "id": 8003,
        "project_id": PROJECT_ID,
        "ref": "main",
        "sha": SHA,
        "source": "merge_request_event",
    }
    responses = {
        f"/projects/{PROJECT_ID}": _project_record(),
        f"/projects/{PROJECT_ID}/protected_branches?per_page=100&page=1": PROTECTED_BRANCHES,
        f"/projects/{PROJECT_ID}/pipelines?ref=main&status=success&per_page=100&page=1": [
            producer_job["pipeline"],
            custom_intake["pipeline"],
            mr_pipeline,
        ],
        f"/projects/{PROJECT_ID}/pipelines/8001/jobs?include_retried=true&per_page=100&page=1": [
            producer_job
        ],
        f"/projects/{PROJECT_ID}/pipelines/8002/jobs?include_retried=true&per_page=100&page=1": [
            custom_intake
        ],
        f"/projects/{PROJECT_ID}/jobs/4001": producer_job,
        f"/projects/{PROJECT_ID}/jobs/4002": custom_intake,
    }
    zips = {
        f"/projects/{PROJECT_ID}/jobs/4001/artifacts": r1_zip,
        f"/projects/{PROJECT_ID}/jobs/4002/artifacts": r2_zip,
    }

    def fake_json(url: str, headers: dict[str, str]):
        assert "PRIVATE-TOKEN" in headers
        suffix = url.removeprefix(f"{custom_server}/api/v4")
        if suffix not in responses:
            raise AssertionError(f"Unexpected GitLab API call: {suffix}")
        return responses[suffix], ""

    def fake_bytes(url: str, headers: dict[str, str]) -> bytes:
        assert "PRIVATE-TOKEN" in headers
        suffix = url.removeprefix(f"{custom_server}/api/v4")
        return zips[suffix]

    store = gitlab_ci.GitLabStore(
        PROJECT_PATH,
        server_url=custom_server,
        project_id=PROJECT_ID,
        default_branch="main",
        intake_job="review-intake",
        producer_job="verify-job",
        auth_headers={"PRIVATE-TOKEN": "fixture"},
        json_fetcher=fake_json,
        bytes_fetcher=fake_bytes,
    )

    ready_out = tmp_path / "ready"
    ids, source = review_history.prepare_review_ready_history(
        ready_out,
        repo=PROJECT_PATH,
        provider="gitlab",
        store=store,
        assembler=_fake_assembler,
        verify_view=False,
    )
    assert ids == [run_id]
    assert source == review_history.DEFAULT_BRANCH_HISTORY
    shown = verify_run(ready_out / "runs" / run_id)
    assert shown.manifest["revision"] == 2
    assert review_history.relative_offer_problems(ready_out, ids) == []
    guide = (
        ready_out / "runs" / run_id / "evaluators/ai-agent/output/review-instructions-v3.md"
    ).read_text(encoding="utf-8")
    assert custom_server in guide

    # Downgrade guard: an r2 artifact must not overwrite an r3 baseline.
    r3_dir = tmp_path / "r3-baseline"
    r3_receipt = tmp_path / "r3-receipt"
    _write_gitlab_receipt(
        r3_receipt,
        custom_context | {"CI_JOB_ID": "4002", "CI_PIPELINE_ID": "8002"},
        custom_intake,
        {
            "run_id": run_id,
            "run_sha256": sha256((saved / "run.json").read_bytes()).hexdigest(),
            "request_id": "overlay-2",
            "verdict": "ADVISORY",
            "rationale": "Second advisory.",
        },
        intake_job="review-intake",
    )
    compose(
        saved,
        r3_dir / "runs" / run_id,
        [r3_receipt],
        previous_run=r2_results,
        revision=3,
        submission_workflow=f"{custom_server}/{PROJECT_PATH}/-/pipelines/new",
        public_run_url=f"run/{run_id}/",
        gitlab_server_url=custom_server,
        intake_job="review-intake",
    )
    rebuild_index(r3_dir)
    no_downgrade = review_history._overlay_gitlab_revisions(
        r3_dir, tmp_path / "overlaid-r3", store=store, intake_job="review-intake"
    )
    assert no_downgrade.overlaid_runs == []
    assert verify_run(tmp_path / "overlaid-r3" / "runs" / run_id).manifest["revision"] == 3

    # Unknown provider must fail closed instead of defaulting to GitHub.
    with pytest.raises(ValueError, match="Unsupported provider"):
        review_history.select_history_results(PROJECT_PATH, tmp_path / "bad-prov", provider="svn")

    # Listed artifact failure must raise HistoryDownloadError instead of falling back.
    broken_store = gitlab_ci.GitLabStore(
        PROJECT_PATH,
        server_url=custom_server,
        project_id=PROJECT_ID,
        default_branch="main",
        intake_job="review-intake",
        producer_job="verify-job",
        auth_headers={"PRIVATE-TOKEN": "fixture"},
        json_fetcher=fake_json,
        bytes_fetcher=lambda _url, _hdr: (_ for _ in ()).throw(FileNotFoundError("404")),
    )
    fallback = tmp_path / "fallback"
    copy_golden(fallback)
    rebuild_index(fallback)
    with pytest.raises(review_history.HistoryDownloadError):
        review_history.select_history_results(
            PROJECT_PATH,
            tmp_path / "work",
            fallback_results=fallback,
            provider="gitlab",
            store=broken_store,
        )


def _realistic_rest_job(
    *,
    job_id: int = JOB_ID,
    name: str = "submit-review",
    status: str = "success",
    user_id: int = ACTOR_ID,
    username: str = ACTOR,
) -> dict:
    """Return a job shape matching real GitLab.com REST (no when, retried, or pipeline.user)."""
    return {
        "id": job_id,
        "name": name,
        "status": status,
        "tag": False,
        "ref": "main",
        "commit": {"id": SHA},
        "pipeline": {
            "id": PIPELINE_ID,
            "project_id": PROJECT_ID,
            "ref": "main",
            "sha": SHA,
            "source": "api",
            "status": "success",
        },
        "user": {"id": user_id, "username": username, "bot": False, "state": "active"},
    }


def _realistic_pipeline_detail(*, user_id: int = ACTOR_ID, username: str = ACTOR) -> dict:
    return {
        "id": PIPELINE_ID,
        "project_id": PROJECT_ID,
        "ref": "main",
        "sha": SHA,
        "source": "api",
        "status": "success",
        "user": {"id": user_id, "username": username},
    }


def test_rejects_missing_pipeline_user_on_manual_intake(
    gitlab_context: dict[str, str],
    gitlab_job: dict,
    payload: dict[str, str],
    tmp_path: Path,
) -> None:
    pipeline_no_user = {k: v for k, v in gitlab_job["pipeline"].items() if k != "user"}
    job_no_user = gitlab_job | {"pipeline": pipeline_no_user}
    with pytest.raises(ValueError, match="pipeline creator metadata is required"):
        submit_review.receive_gitlab(
            gitlab_context,
            {"inputs": payload},
            tmp_path,
            job=job_no_user,
            protected_branches=PROTECTED_BRANCHES,
        )


def test_realistic_rest_plus_graphql_enrichment_and_trusted() -> None:
    rest_job = _realistic_rest_job()
    pipeline_detail = _realistic_pipeline_detail()

    def make_store(
        *,
        job_override: dict | None = None,
        pipeline_override: dict | None = None,
        protected: list[dict] | None = None,
    ):
        job_rec = rest_job if job_override is None else (rest_job | job_override)
        pipe_rec = (
            pipeline_detail if pipeline_override is None else (pipeline_detail | pipeline_override)
        )
        rest_responses = {
            f"/projects/{PROJECT_ID}": _project_record(),
            f"/projects/{PROJECT_ID}/pipelines?ref=main&status=success&per_page=100&page=1": [
                pipe_rec
            ],
            f"/projects/{PROJECT_ID}/pipelines/{PIPELINE_ID}": pipe_rec,
            f"/projects/{PROJECT_ID}/pipelines/{PIPELINE_ID}/jobs?include_retried=true&per_page=100&page=1": [
                job_rec
            ],
            f"/projects/{PROJECT_ID}/protected_branches?per_page=100&page=1": (
                PROTECTED_BRANCHES if protected is None else protected
            ),
        }

        def fake_rest(url: str, headers: dict[str, str]):
            assert "JOB-TOKEN" in headers
            suffix = url.removeprefix(f"{SERVER_URL}/api/v4")
            if suffix == f"/projects/{PROJECT_ID}/jobs/{JOB_ID}":
                raise AssertionError("CI_JOB_TOKEN must not call /projects/:id/jobs/:id")
            return rest_responses[suffix], ""

        def forbid_graphql(*_args, **_kwargs):
            raise AssertionError("Simplified GitLab intake must not require GraphQL")

        store = gitlab_ci.GitLabStore(
            PROJECT_PATH,
            server_url=SERVER_URL,
            project_id=PROJECT_ID,
            default_branch="main",
            auth_headers={"JOB-TOKEN": "job-tok"},
            json_fetcher=fake_rest,
            graphql_fetcher=forbid_graphql,
        )
        store.fetch_pipeline_jobs(PIPELINE_ID)
        return store

    assert make_store().trusted(JOB_ID, "submit-review") is True
    assert (
        make_store(
            job_override={
                "user": {"id": ACTOR_ID, "username": ACTOR, "bot": True, "state": "active"}
            }
        ).trusted(JOB_ID, "submit-review")
        is False
    )
    assert (
        make_store(job_override={"pipeline": rest_job["pipeline"] | {"source": "push"}}).trusted(
            JOB_ID, "submit-review"
        )
        is False
    )
    assert (
        make_store(job_override={"pipeline": rest_job["pipeline"] | {"source": "web"}}).trusted(
            JOB_ID, "submit-review"
        )
        is False
    )
    assert make_store(protected=[]).trusted(JOB_ID, "submit-review") is False
    assert (
        make_store(protected=[{"name": "main", "allow_force_push": True}]).trusted(
            JOB_ID, "submit-review"
        )
        is False
    )
    assert (
        make_store(pipeline_override={"user": {"id": 999, "username": "other.user"}}).trusted(
            JOB_ID, "submit-review"
        )
        is False
    )


def test_enrich_job_with_metadata_guards_and_non_mutation() -> None:
    rest_job = _realistic_rest_job()
    rest_entries = [_realistic_rest_job()]
    pipeline_detail = _realistic_pipeline_detail()
    gql_data = {
        "pipeline": {
            "id": PIPELINE_ID,
            "project_id": PROJECT_ID,
            "sha": SHA,
            "ref": "main",
            "source": "api",
            "user": {"id": ACTOR_ID, "username": ACTOR},
        },
        "jobs": {
            JOB_ID: {
                "name": "submit-review",
                "manualJob": True,
                "retried": False,
                "user_id": ACTOR_ID,
            }
        },
        "non_build_names": frozenset(),
    }
    enriched_job, enriched_entries = gitlab_ci.enrich_job_with_metadata(
        rest_job, rest_entries, pipeline_detail=pipeline_detail, graphql_data=gql_data
    )
    assert "when" not in rest_job
    assert "retried" not in rest_job
    assert "user" not in rest_job["pipeline"]
    assert "retried" not in rest_entries[0]
    assert enriched_job["when"] == "manual"
    assert enriched_job["retried"] is False
    assert enriched_entries[0]["retried"] is False

    # String non_build_names must not do substring matching.
    with pytest.raises(TypeError, match="non_build_names"):
        gitlab_ci.enrich_job_with_metadata(
            rest_job, rest_entries, graphql_data=gql_data | {"non_build_names": "submit-review"}
        )

    # GraphQL-only same-name entry rejected directly.
    extra_gql = gql_data | {
        "jobs": gql_data["jobs"]
        | {
            JOB_ID - 1: {
                "name": "submit-review",
                "manualJob": True,
                "retried": True,
                "user_id": ACTOR_ID,
            }
        }
    }
    with pytest.raises(ValueError, match="missing from REST"):
        gitlab_ci.enrich_job_with_metadata(rest_job, rest_entries, graphql_data=extra_gql)

    # Empty when string and retried conflict rejected.
    with pytest.raises(ValueError, match="manualJob flag"):
        gitlab_ci.enrich_job_with_metadata(
            rest_job | {"when": ""}, rest_entries, graphql_data=gql_data
        )
    with pytest.raises(ValueError, match="retried flag"):
        gitlab_ci.enrich_job_with_metadata(
            rest_job, [rest_entries[0] | {"retried": True}], graphql_data=gql_data
        )

    # Missing GraphQL pipeline user when REST already supplied user fails cross-check.
    gql_no_user = gql_data | {"pipeline": gql_data["pipeline"] | {"user": None}}
    with pytest.raises(ValueError, match="missing user metadata"):
        gitlab_ci.enrich_job_with_metadata(
            rest_job, rest_entries, pipeline_detail=pipeline_detail, graphql_data=gql_no_user
        )


def test_fetch_current_job_and_submit_review_main_tokens(
    gitlab_context: dict[str, str],
    payload: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rest_job = _realistic_rest_job(status="running")
    pipeline_detail = _realistic_pipeline_detail()
    calls: list[str] = []

    def fake_get_json(url: str, headers: dict[str, str]):
        suffix = url.removeprefix(f"{SERVER_URL}/api/v4")
        calls.append(f"{next(iter(headers))}:{suffix}")
        if suffix == f"/projects/{PROJECT_ID}":
            return _project_record(), ""
        if suffix == "/job":
            assert "JOB-TOKEN" in headers
            return rest_job, ""
        if suffix == f"/projects/{PROJECT_ID}/jobs/{JOB_ID}":
            raise AssertionError("submit_review.main must use GET /job with CI_JOB_TOKEN")
        if suffix == f"/projects/{PROJECT_ID}/pipelines/{PIPELINE_ID}":
            return pipeline_detail, ""
        if suffix == f"/projects/{PROJECT_ID}/protected_branches?per_page=100&page=1":
            return PROTECTED_BRANCHES, ""
        raise AssertionError(f"Unexpected REST call: {suffix}")

    def forbid_graphql(*_args, **_kwargs):
        raise AssertionError("submit_review.main must not call GitLab GraphQL")

    job_store = gitlab_ci.GitLabStore(
        PROJECT_PATH,
        server_url=SERVER_URL,
        project_id=PROJECT_ID,
        default_branch="main",
        auth_headers={"JOB-TOKEN": "job-tok"},
        json_fetcher=fake_get_json,
    )
    assert job_store.fetch_current_job(JOB_ID)["id"] == JOB_ID
    with pytest.raises(ValueError, match="running job ID"):
        job_store.fetch_current_job(JOB_ID + 1)

    monkeypatch.setattr(gitlab_ci, "_gitlab_get_json", fake_get_json)
    monkeypatch.setattr(gitlab_ci, "_gitlab_post_graphql", forbid_graphql)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.delenv("REVIEW_OUTPUT", raising=False)

    env_inputs = {
        "REVIEW_RUN_ID": payload["run_id"],
        "REVIEW_RUN_SHA256": payload["run_sha256"],
        "REVIEW_REQUEST_ID": payload["request_id"],
        "REVIEW_VERDICT": payload["verdict"],
        "REVIEW_RATIONALE": payload["rationale"],
        "REVIEW_ASSISTING_CLIENT": payload["assisting_client"],
        "REVIEW_RECEIPT_DIR": str(tmp_path / "receipt-job"),
        "REVIEW_OUTPUT": str(tmp_path / "review-output"),
    }

    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    (tmp_path / "receipt-job").mkdir()
    for k, v in (gitlab_context | env_inputs | {"CI_JOB_TOKEN": "job-tok"}).items():
        monkeypatch.setenv(k, v)
    submit_review.main()
    assert "JOB-TOKEN:/job" in calls
    assert f"JOB-TOKEN:/projects/{PROJECT_ID}/protected_branches?per_page=100&page=1" in calls
    assert (tmp_path / "receipt-job" / "accepted-review.json").is_file()
    meta = json.loads((tmp_path / "receipt-job" / "accepted-review.json").read_text("utf-8"))
    assert meta["actor"] == ACTOR
    assert meta["provider"] == "gitlab"

    calls.clear()
    monkeypatch.setenv("GITLAB_TOKEN", "pat-should-not-override")
    monkeypatch.setenv("REVIEW_RECEIPT_DIR", str(tmp_path / "receipt-both"))
    (tmp_path / "receipt-both").mkdir()
    submit_review.main()
    assert "JOB-TOKEN:/job" in calls
    assert all(call.startswith("JOB-TOKEN:") for call in calls)

    monkeypatch.delenv("CI_JOB_TOKEN", raising=False)
    monkeypatch.setenv("REVIEW_RECEIPT_DIR", str(tmp_path / "receipt-no-job-token"))
    (tmp_path / "receipt-no-job-token").mkdir()
    with pytest.raises(SystemExit, match="CI_JOB_TOKEN is required"):
        submit_review.main()


def test_gitlab_simplified_intake_rejects_bots_non_api_sources_and_unprotected_branch(
    gitlab_context: dict[str, str],
    gitlab_job: dict,
    payload: dict[str, str],
    tmp_path: Path,
) -> None:
    bot_job = gitlab_job | {"user": gitlab_job["user"] | {"bot": True}}
    with pytest.raises(ValueError, match="bot and service accounts"):
        submit_review.receive_gitlab(
            gitlab_context,
            {"inputs": payload},
            tmp_path,
            job=bot_job,
            protected_branches=PROTECTED_BRANCHES,
        )

    no_bot_flag = gitlab_job | {"user": {"id": ACTOR_ID, "username": ACTOR}}
    with pytest.raises(ValueError, match="bot and service accounts"):
        submit_review.receive_gitlab(
            gitlab_context,
            {"inputs": payload},
            tmp_path,
            job=no_bot_flag,
            protected_branches=PROTECTED_BRANCHES,
        )

    inactive_job = gitlab_job | {"user": gitlab_job["user"] | {"state": "blocked"}}
    with pytest.raises(ValueError, match="active"):
        submit_review.receive_gitlab(
            gitlab_context,
            {"inputs": payload},
            tmp_path,
            job=inactive_job,
            protected_branches=PROTECTED_BRANCHES,
        )

    for bad_source in ("push", "web", "trigger", "merge_request_event"):
        bad_job = gitlab_job | {"pipeline": gitlab_job["pipeline"] | {"source": bad_source}}
        with pytest.raises(ValueError):
            submit_review.receive_gitlab(
                gitlab_context | {"CI_PIPELINE_SOURCE": bad_source},
                {"inputs": payload},
                tmp_path,
                job=bad_job,
                protected_branches=PROTECTED_BRANCHES,
            )

    with pytest.raises(ValueError, match="protected default branch"):
        submit_review.receive_gitlab(
            gitlab_context | {"CI_COMMIT_REF_PROTECTED": "false"},
            {"inputs": payload},
            tmp_path,
            job=gitlab_job,
            protected_branches=PROTECTED_BRANCHES,
        )
    with pytest.raises(ValueError, match="must be protected"):
        submit_review.receive_gitlab(
            gitlab_context,
            {"inputs": payload},
            tmp_path,
            job=gitlab_job,
            protected_branches=[],
        )
    assert list(tmp_path.iterdir()) == []


def test_gitlab_repeat_submission_is_idempotent_and_rejects_conflict(
    saved: Path,
    gitlab_context: dict[str, str],
    gitlab_job: dict,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from livingproof_evaluator_mcp import review_report

    monkeypatch.setattr(review_report, "_default_assembler", _fake_assembler)
    monkeypatch.setattr(review_report, "_verify_installed_view", lambda _out: {"version": "0.0.0"})
    run_id = verify_run(saved).id
    digest = sha256((saved / "run.json").read_bytes()).hexdigest()

    staged_root = tmp_path / "producer-artifact"
    copy_golden(staged_root / "staged-results")
    r1_zip = _zip_directory(staged_root)

    producer_job = {
        "id": 6001,
        "name": "stage-results",
        "status": "success",
        "tag": False,
        "ref": "main",
        "artifacts_file": {"filename": "artifacts.zip"},
        "commit": {"id": SHA},
        "pipeline": {
            "id": 9101,
            "project_id": PROJECT_ID,
            "ref": "main",
            "sha": SHA,
            "source": "push",
            "status": "success",
        },
        "user": {"id": 888, "username": "ci-bot", "bot": True},
    }
    intake_job_rec = gitlab_job | {
        "id": 6002,
        "name": "submit-review",
        "status": "success",
        "artifacts_file": {"filename": "artifacts.zip"},
        "pipeline": {
            "id": 9102,
            "project_id": PROJECT_ID,
            "ref": "main",
            "sha": SHA,
            "source": "api",
            "status": "success",
            "user": {"id": ACTOR_ID, "username": ACTOR},
        },
    }

    review_payload = {
        "run_id": run_id,
        "run_sha256": digest,
        "request_id": "idempotent-req-1",
        "verdict": "PASS",
        "rationale": "Checked Burger hallway video and MCAP.",
        "assisting_client": "claude",
    }
    receipt1 = tmp_path / "receipt1"
    _write_gitlab_receipt(
        receipt1,
        gitlab_context | {"CI_JOB_ID": "6002", "CI_PIPELINE_ID": "9102"},
        intake_job_rec,
        review_payload,
    )

    zips: dict[str, bytes] = {f"/projects/{PROJECT_ID}/jobs/6001/artifacts": r1_zip}
    pipelines = [producer_job["pipeline"]]
    pipeline_jobs_map = {9101: [producer_job]}

    def fake_json(url: str, _hdr: dict[str, str]):
        suffix = url.removeprefix(f"{SERVER_URL}/api/v4")
        if suffix == f"/projects/{PROJECT_ID}":
            return _project_record(), ""
        if suffix == f"/projects/{PROJECT_ID}/protected_branches?per_page=100&page=1":
            return PROTECTED_BRANCHES, ""
        if (
            suffix
            == f"/projects/{PROJECT_ID}/pipelines?ref=main&status=success&per_page=100&page=1"
        ):
            return list(pipelines), ""
        for pid, pjobs in pipeline_jobs_map.items():
            if (
                suffix
                == f"/projects/{PROJECT_ID}/pipelines/{pid}/jobs?include_retried=true&per_page=100&page=1"
            ):
                return list(pjobs), ""
            if suffix == f"/projects/{PROJECT_ID}/pipelines/{pid}":
                return pjobs[0]["pipeline"], ""
        raise AssertionError(f"Unexpected REST call: {suffix}")

    def make_store():
        return gitlab_ci.GitLabStore(
            PROJECT_PATH,
            server_url=SERVER_URL,
            project_id=PROJECT_ID,
            default_branch="main",
            producer_job="stage-results",
            intake_job="submit-review",
            auth_headers={"JOB-TOKEN": "job-tok"},
            json_fetcher=fake_json,
            bytes_fetcher=lambda url, _hdr: zips[url.removeprefix(f"{SERVER_URL}/api/v4")],
        )

    out1 = tmp_path / "pub1"
    snap1 = review_publication.prepare(
        make_store(),
        receipt1,
        out1,
        original_workflow="stage-results",
        receiver_workflow="submit-review",
        gitlab_server_url=SERVER_URL,
    )
    assert snap1 == f"{run_id}-r2"
    staged_dir = tmp_path / "staged-r2"
    res_dir, site_dir = review_publication.stage_gitlab_review_artifacts(out1, snap1, staged_dir)
    assert (res_dir / "runs" / run_id / "run.json").is_file()
    assert (site_dir / "_receipts" / "000002" / "accepted-review.json").is_file()
    guide_text = (
        res_dir / "runs" / run_id / "evaluators/ai-agent/output/review-instructions-v3.md"
    ).read_text(encoding="utf-8")
    assert "save_pipeline" in guide_text and "mcp" in guide_text

    pipelines.append(intake_job_rec["pipeline"])
    pipeline_jobs_map[9102] = [intake_job_rec]
    zips[f"/projects/{PROJECT_ID}/jobs/6002/artifacts"] = _zip_directory(staged_dir)

    receipt_repeat = tmp_path / "receipt-repeat"
    _write_gitlab_receipt(
        receipt_repeat,
        gitlab_context | {"CI_JOB_ID": "6003", "CI_PIPELINE_ID": "9103"},
        intake_job_rec | {"id": 6003, "pipeline": intake_job_rec["pipeline"] | {"id": 9103}},
        review_payload,
    )
    assert (
        review_publication.prepare(
            make_store(),
            receipt_repeat,
            tmp_path / "pub-repeat",
            original_workflow="stage-results",
            receiver_workflow="submit-review",
            gitlab_server_url=SERVER_URL,
        )
        is None
    )

    receipt_conflict = tmp_path / "receipt-conflict"
    _write_gitlab_receipt(
        receipt_conflict,
        gitlab_context | {"CI_JOB_ID": "6004", "CI_PIPELINE_ID": "9104"},
        intake_job_rec | {"id": 6004, "pipeline": intake_job_rec["pipeline"] | {"id": 9104}},
        review_payload | {"verdict": "FAIL"},
    )
    with pytest.raises(ValueError, match="different review already claims"):
        review_publication.prepare(
            make_store(),
            receipt_conflict,
            tmp_path / "pub-conflict",
            original_workflow="stage-results",
            receiver_workflow="submit-review",
            gitlab_server_url=SERVER_URL,
        )

    hist_out = tmp_path / "gl-hist"
    loaded = gitlab_ci.load_gitlab_default_branch_history(
        make_store(), hist_out, job_name="stage-results"
    )
    assert loaded["runs"] == [run_id]


def test_gitlab_history_overlays_nested_staged_review_artifacts(
    saved: Path,
    gitlab_context: dict[str, str],
    gitlab_job: dict,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A submit-review archive that stores revision 2 under review-artifacts/ is published."""
    from livingproof_evaluator_mcp import review_report

    monkeypatch.setattr(review_report, "_default_assembler", _fake_assembler)
    monkeypatch.setattr(review_report, "_verify_installed_view", lambda _out: {"version": "0.0.0"})
    run_id = verify_run(saved).id
    digest = sha256((saved / "run.json").read_bytes()).hexdigest()

    producer_root = tmp_path / "producer-artifact"
    copy_golden(producer_root / "staged-results")
    producer_job = {
        "id": 7001,
        "name": "stage-results",
        "status": "success",
        "tag": False,
        "ref": "main",
        "artifacts_file": {"filename": "artifacts.zip"},
        "commit": {"id": SHA},
        "pipeline": {
            "id": 9201,
            "project_id": PROJECT_ID,
            "ref": "main",
            "sha": SHA,
            "source": "push",
            "status": "success",
        },
        "user": {"id": 888, "username": "ci-bot", "bot": True},
    }
    intake_job_rec = gitlab_job | {
        "id": 7002,
        "name": "submit-review",
        "status": "success",
        "artifacts_file": {"filename": "artifacts.zip"},
        "pipeline": {
            "id": 9202,
            "project_id": PROJECT_ID,
            "ref": "main",
            "sha": SHA,
            "source": "api",
            "status": "success",
            "user": {"id": ACTOR_ID, "username": ACTOR},
        },
    }
    receipt = tmp_path / "receipt"
    _write_gitlab_receipt(
        receipt,
        gitlab_context | {"CI_JOB_ID": "7002", "CI_PIPELINE_ID": "9202"},
        intake_job_rec,
        {
            "run_id": run_id,
            "run_sha256": digest,
            "request_id": "nested-staged-1",
            "verdict": "ADVISORY",
            "rationale": "Record the approved advisory.",
            "assisting_client": "Dot",
        },
    )

    pipelines = [producer_job["pipeline"]]
    jobs = {9201: [producer_job]}
    zips = {f"/projects/{PROJECT_ID}/jobs/7001/artifacts": _zip_directory(producer_root)}

    def fake_json(url: str, _hdr: dict[str, str]):
        suffix = url.removeprefix(f"{SERVER_URL}/api/v4")
        if suffix == f"/projects/{PROJECT_ID}":
            return _project_record(), ""
        if suffix == f"/projects/{PROJECT_ID}/protected_branches?per_page=100&page=1":
            return PROTECTED_BRANCHES, ""
        if (
            suffix
            == f"/projects/{PROJECT_ID}/pipelines?ref=main&status=success&per_page=100&page=1"
        ):
            return list(pipelines), ""
        for pid, pjobs in jobs.items():
            if suffix == (
                f"/projects/{PROJECT_ID}/pipelines/{pid}/jobs?include_retried=true&per_page=100&page=1"
            ):
                return list(pjobs), ""
            if suffix == f"/projects/{PROJECT_ID}/pipelines/{pid}":
                return pjobs[0]["pipeline"], ""
        raise AssertionError(f"Unexpected REST call: {suffix}")

    def make_store():
        return gitlab_ci.GitLabStore(
            PROJECT_PATH,
            server_url=SERVER_URL,
            project_id=PROJECT_ID,
            default_branch="main",
            producer_job="stage-results",
            intake_job="submit-review",
            auth_headers={"JOB-TOKEN": "job-tok"},
            json_fetcher=fake_json,
            bytes_fetcher=lambda url, _hdr: zips[url.removeprefix(f"{SERVER_URL}/api/v4")],
        )

    prepared = tmp_path / "prepared"
    snap = review_publication.prepare(
        make_store(),
        receipt,
        prepared,
        original_workflow="stage-results",
        receiver_workflow="submit-review",
        gitlab_server_url=SERVER_URL,
    )
    assert snap == f"{run_id}-r2"
    staged = tmp_path / "job-archive" / "review-artifacts"
    review_publication.stage_gitlab_review_artifacts(
        prepared, snap, staged, site_prefix="livingproof-review-site-"
    )
    assert (staged / f"livingproof-review-site-{run_id}-r2").is_dir()

    pipelines.append(intake_job_rec["pipeline"])
    jobs[9202] = [intake_job_rec]
    zips[f"/projects/{PROJECT_ID}/jobs/7002/artifacts"] = _zip_directory(tmp_path / "job-archive")

    baseline = tmp_path / "baseline"
    copy_golden(baseline)
    rebuild_index(baseline)
    overlay = review_history._overlay_gitlab_revisions(
        baseline,
        tmp_path / "overlaid",
        store=make_store(),
        intake_job="submit-review",
    )
    assert overlay.overlaid_runs == [run_id]
    shown = verify_run(tmp_path / "overlaid" / "runs" / run_id)
    assert shown.manifest["revision"] == 2
    assert any(
        entry["id"] == "human-review-" + entry["id"].removeprefix("human-review-")
        and entry["id"].startswith("human-review-")
        for entry in shown.manifest["evaluators"]
    )


def _make_clone_run_store(base: Path, name: str, run_id: str) -> Path:
    store = base / name
    src = golden_run(copy_golden(base / f"{name}-src"))
    manifest = json.loads((src / "run.json").read_text(encoding="utf-8"))
    manifest["id"] = run_id
    target = store / "runs" / run_id
    shutil.copytree(src, target)
    (target / "run.json").write_text(json.dumps(manifest), encoding="utf-8")
    verify_run(target)
    rebuild_index(store)
    return store


def test_gitlab_history_and_review_assembly_preserve_more_available(tmp_path: Path) -> None:
    id1 = "0193a8f0-0000-7000-8000-000000000001"
    id2 = "0193a8f0-0000-7000-8000-000000000002"
    id3 = "0193a8f0-0000-7000-8000-000000000003"
    store1 = _make_clone_run_store(tmp_path, "r1", id1)
    store2 = _make_clone_run_store(tmp_path, "r2", id2)
    store3 = _make_clone_run_store(tmp_path, "r3", id3)

    job1 = {
        "id": 8001,
        "name": "stage-results",
        "status": "success",
        "tag": False,
        "ref": "main",
        "artifacts_file": {"filename": "artifacts.zip"},
        "commit": {"id": SHA},
        "pipeline": {
            "id": 9301,
            "project_id": PROJECT_ID,
            "ref": "main",
            "sha": SHA,
            "source": "push",
            "status": "success",
        },
        "user": {"id": 888, "username": "ci-bot", "bot": True},
    }
    job2 = job1 | {"id": 8002, "pipeline": job1["pipeline"] | {"id": 9302}}
    zips = {
        f"/projects/{PROJECT_ID}/jobs/8001/artifacts": _zip_directory(store1),
        f"/projects/{PROJECT_ID}/jobs/8002/artifacts": _zip_directory(store2),
    }

    def fake_json(url: str, _hdr: dict[str, str]):
        path = url.removeprefix(f"{SERVER_URL}/api/v4").split("?", 1)[0]
        if path == f"/projects/{PROJECT_ID}":
            return {
                "id": PROJECT_ID,
                "path_with_namespace": PROJECT_PATH,
                "default_branch": "main",
            }, ""
        if path == f"/projects/{PROJECT_ID}/pipelines":
            return [job2["pipeline"], job1["pipeline"]], ""
        if path == f"/projects/{PROJECT_ID}/pipelines/9301":
            return job1["pipeline"], ""
        if path == f"/projects/{PROJECT_ID}/pipelines/9302":
            return job2["pipeline"], ""
        if path == f"/projects/{PROJECT_ID}/pipelines/9301/jobs":
            return [job1], ""
        if path == f"/projects/{PROJECT_ID}/pipelines/9302/jobs":
            return [job2], ""
        if path == f"/projects/{PROJECT_ID}/protected_branches":
            return PROTECTED_BRANCHES, ""
        raise AssertionError(url)

    def make_store() -> gitlab_ci.GitLabStore:
        return gitlab_ci.GitLabStore(
            PROJECT_PATH,
            server_url=SERVER_URL,
            project_id=PROJECT_ID,
            default_branch="main",
            producer_job="stage-results",
            intake_job="submit-review",
            auth_headers={"JOB-TOKEN": "job-tok"},
            json_fetcher=fake_json,
            bytes_fetcher=lambda url, _hdr: zips[url.removeprefix(f"{SERVER_URL}/api/v4")],
        )

    # 1. load_gitlab_default_branch_history writes more_available=True when trimming past limit.
    hist_out = tmp_path / "gl-hist-cap"
    loaded = gitlab_ci.load_gitlab_default_branch_history(
        make_store(), hist_out, job_name="stage-results", limit=1
    )
    assert loaded["runs"] == [id2]
    assert loaded["more_available"] is True
    assert sorted(p.name for p in (hist_out / "runs").iterdir()) == [id2]
    hist_index = json.loads((hist_out / "index.json").read_text(encoding="utf-8"))
    assert (hist_index["limit"], hist_index["count"], hist_index["more_available"]) == (1, 1, True)
    assert hist_index["source"] == loaded["source"]

    # 2. _select_gitlab_history_results preserves more_available on collision and eviction.
    gl_source = loaded["source"]

    def capped_loader(_repo: str, out: Path, **_kw) -> None:
        (out / "runs").mkdir(parents=True)
        shutil.copytree(store1 / "runs" / id1, out / "runs" / id1)
        shutil.copytree(store2 / "runs" / id2, out / "runs" / id2)
        rebuild_index(out, limit=2, source=gl_source, more_available=True)

    collide_sel, collide_src = review_history.select_history_results(
        PROJECT_PATH,
        tmp_path / "work-gl-collide",
        current_results=store2,
        limit=2,
        loader=capped_loader,
        provider="gitlab",
    )
    assert collide_src == review_history.DEFAULT_BRANCH_HISTORY
    c_index = json.loads((collide_sel / "index.json").read_text(encoding="utf-8"))
    assert (c_index["limit"], c_index["more_available"], c_index["source"]) == (
        2,
        True,
        gl_source,
    )

    evict_sel, _ = review_history.select_history_results(
        PROJECT_PATH,
        tmp_path / "work-gl-evict",
        current_results=store3,
        limit=2,
        loader=capped_loader,
        provider="gitlab",
    )
    e_index = json.loads((evict_sel / "index.json").read_text(encoding="utf-8"))
    assert [entry["id"] for entry in e_index["runs"]] == [id2, id3]
    assert (e_index["limit"], e_index["more_available"], e_index["source"]) == (
        2,
        True,
        gl_source,
    )

    # 3. _overlay_gitlab_revisions and _assemble_review_site preserve limit/source/more_available.
    def no_jobs_json(url: str, _hdr: dict[str, str]):
        path = url.removeprefix(f"{SERVER_URL}/api/v4").split("?", 1)[0]
        if path == f"/projects/{PROJECT_ID}":
            return {
                "id": PROJECT_ID,
                "path_with_namespace": PROJECT_PATH,
                "default_branch": "main",
            }, ""
        if path == f"/projects/{PROJECT_ID}/pipelines":
            return [], ""
        if path == f"/projects/{PROJECT_ID}/protected_branches":
            return PROTECTED_BRANCHES, ""
        raise AssertionError(url)

    empty_store = gitlab_ci.GitLabStore(
        PROJECT_PATH,
        server_url=SERVER_URL,
        project_id=PROJECT_ID,
        default_branch="main",
        producer_job="stage-results",
        intake_job="submit-review",
        auth_headers={"JOB-TOKEN": "job-tok"},
        json_fetcher=no_jobs_json,
        bytes_fetcher=lambda url, _hdr: (_ for _ in ()).throw(AssertionError(url)),
    )
    overlaid = tmp_path / "gl-overlaid"
    overlay = review_history._overlay_gitlab_revisions(
        collide_sel, overlaid, store=empty_store, intake_job="submit-review"
    )
    ov_index = json.loads((overlaid / "index.json").read_text(encoding="utf-8"))
    assert (ov_index["limit"], ov_index["more_available"], ov_index["source"]) == (
        2,
        True,
        gl_source,
    )

    site_out = tmp_path / "gl-site"
    review_history._assemble_review_site(
        overlaid,
        overlay,
        site_out,
        public_report_root="https://example.gitlab.io/reports",
        submission_workflow=PIPELINE_URL,
        assembler=_fake_assembler,
        verify_view=False,
        gitlab_server_url=SERVER_URL,
        intake_job="submit-review",
    )
    site_index = json.loads((site_out / "index.json").read_text(encoding="utf-8"))
    assert (site_index["limit"], site_index["more_available"], site_index["source"]) == (
        2,
        True,
        gl_source,
    )

    from livingproof_results import conformance_problems

    for folder in (hist_out, collide_sel, evict_sel, overlaid, site_out):
        assert conformance_problems(folder) == [], folder

    # 4. load_gitlab_default_branch_history with len(seen) == limit records more_available=False.
    hist_exact = tmp_path / "gl-hist-exact"
    exact_loaded = gitlab_ci.load_gitlab_default_branch_history(
        make_store(), hist_exact, job_name="stage-results", limit=2
    )
    assert exact_loaded["runs"] == [id1, id2]
    assert exact_loaded["more_available"] is False
    exact_index = json.loads((hist_exact / "index.json").read_text(encoding="utf-8"))
    assert (exact_index["limit"], exact_index["count"], exact_index["more_available"]) == (
        2,
        2,
        False,
    )

    # 5. _select_gitlab_history_results with current_results=None caps past limit and sets True.
    def two_untrimmed_loader(_repo: str, out: Path, **_kw) -> None:
        (out / "runs").mkdir(parents=True)
        shutil.copytree(store1 / "runs" / id1, out / "runs" / id1)
        shutil.copytree(store2 / "runs" / id2, out / "runs" / id2)
        rebuild_index(out, limit=2, source=gl_source)

    class _ExplodingStore:
        repo = PROJECT_PATH

        def default_branch(self) -> str:
            raise AssertionError("default_branch() must not be called when in_source exists")

    capped_only, _ = review_history.select_history_results(
        PROJECT_PATH,
        tmp_path / "work-gl-cap-only",
        limit=1,
        loader=two_untrimmed_loader,
        provider="gitlab",
        store=_ExplodingStore(),
    )
    cap_index = json.loads((capped_only / "index.json").read_text(encoding="utf-8"))
    assert [entry["id"] for entry in cap_index["runs"]] == [id2]
    assert (cap_index["limit"], cap_index["more_available"], cap_index["source"]) == (
        1,
        True,
        gl_source,
    )

    # 6. _overlay_gitlab_revisions preserves distinct in_source without calling default_branch().
    distinct_source = {"kind": "gitlab-ci-artifacts", "location": "other/repo", "ref": "release"}
    distinct_in = tmp_path / "distinct-in"
    (distinct_in / "runs").mkdir(parents=True)
    shutil.copytree(store1 / "runs" / id1, distinct_in / "runs" / id1)
    rebuild_index(distinct_in, limit=1, source=distinct_source, more_available=True)

    def no_jobs_exploding_branch(url: str, _hdr: dict[str, str]):
        path = url.removeprefix(f"{SERVER_URL}/api/v4").split("?", 1)[0]
        if path == f"/projects/{PROJECT_ID}":
            raise AssertionError("project_info/default_branch must not run when in_source exists")
        if path.startswith(f"/projects/{PROJECT_ID}/pipelines"):
            return [], ""
        if path == f"/projects/{PROJECT_ID}/protected_branches":
            return PROTECTED_BRANCHES, ""
        raise AssertionError(url)

    no_branch_store = gitlab_ci.GitLabStore(
        PROJECT_PATH,
        server_url=SERVER_URL,
        project_id=PROJECT_ID,
        producer_job="stage-results",
        intake_job="submit-review",
        auth_headers={"JOB-TOKEN": "job-tok"},
        json_fetcher=no_jobs_exploding_branch,
        bytes_fetcher=lambda url, _hdr: (_ for _ in ()).throw(AssertionError(url)),
    )
    distinct_out = tmp_path / "distinct-out"
    review_history._overlay_gitlab_revisions(
        distinct_in,
        distinct_out,
        store=no_branch_store,
        intake_job="submit-review",
        artifacts=[],
    )
    d_index = json.loads((distinct_out / "index.json").read_text(encoding="utf-8"))
    assert (d_index["limit"], d_index["more_available"], d_index["source"]) == (
        1,
        True,
        distinct_source,
    )

    # 7. _assemble_review_site handles len(overlay.runs) < in_limit and missing index.json.
    short_overlay = review_history._OverlayResult(runs=[id1], overlaid_runs=[], baseline_runs=[id1])
    short_site = tmp_path / "short-site"
    review_history._assemble_review_site(
        collide_sel,
        short_overlay,
        short_site,
        public_report_root="https://example.gitlab.io/reports",
        submission_workflow=PIPELINE_URL,
        assembler=_fake_assembler,
        verify_view=False,
        gitlab_server_url=SERVER_URL,
        intake_job="submit-review",
    )
    s_index = json.loads((short_site / "index.json").read_text(encoding="utf-8"))
    assert (s_index["limit"], s_index["count"], s_index["more_available"]) == (2, 1, False)

    no_index_in = tmp_path / "no-index-in"
    (no_index_in / "runs").mkdir(parents=True)
    shutil.copytree(store1 / "runs" / id1, no_index_in / "runs" / id1)
    no_index_site = tmp_path / "no-index-site"
    review_history._assemble_review_site(
        no_index_in,
        short_overlay,
        no_index_site,
        public_report_root="https://example.gitlab.io/reports",
        submission_workflow=PIPELINE_URL,
        assembler=_fake_assembler,
        verify_view=False,
        gitlab_server_url=SERVER_URL,
        intake_job="submit-review",
    )
    ni_index = json.loads((no_index_site / "index.json").read_text(encoding="utf-8"))
    assert (ni_index["limit"], ni_index["source"], ni_index["more_available"]) == (
        None,
        None,
        False,
    )

    # 8. _read_index_descriptor rejects corrupt JSON and symlinks with clear errors.
    corrupt = tmp_path / "corrupt-idx"
    corrupt.mkdir()
    (corrupt / "index.json").write_text("{bad", encoding="utf-8")
    with pytest.raises(review_history.ReviewHistoryError, match="corrupt-idx"):
        review_history._read_index_descriptor(corrupt)
    sym_dir = tmp_path / "sym-idx"
    sym_dir.mkdir()
    (sym_dir / "index.json").symlink_to(hist_exact / "index.json")
    with pytest.raises(review_history.ReviewHistoryError, match="regular file"):
        review_history._read_index_descriptor(sym_dir)
