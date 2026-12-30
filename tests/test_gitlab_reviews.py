# SPDX-License-Identifier: Apache-2.0
"""Tests for GitLab CI review submission, provenance checks, URLs, and history."""

from __future__ import annotations

import io
import json
import shutil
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
        "CI_PIPELINE_SOURCE": "web",
        "CI_JOB_ID": str(JOB_ID),
        "CI_JOB_NAME": "submit-review",
        "CI_JOB_MANUAL": "true",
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
        "when": "manual",
        "tag": False,
        "ref": "main",
        "retried": False,
        "commit": {"id": SHA},
        "pipeline": {
            "id": PIPELINE_ID,
            "project_id": PROJECT_ID,
            "ref": "main",
            "sha": SHA,
            "source": "web",
        },
        "user": {"id": ACTOR_ID, "username": ACTOR},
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
) -> None:
    folder.mkdir()
    assert submit_review.receive_gitlab(
        context,
        {"inputs": review_payload},
        folder,
        job=job,
        pipeline_jobs=[job],
    )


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
        pipeline_jobs=[gitlab_job],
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
        pipeline_jobs=[gitlab_job],
    )
    assert accepted is False
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("env_override", "job_override"),
    [
        ({"CI_COMMIT_BRANCH": "feature/branch", "CI_COMMIT_REF_NAME": "feature/branch"}, {}),
        ({"CI_COMMIT_TAG": "v1.0.0"}, {"tag": True}),
        ({"CI_COMMIT_REF_NAME": "other"}, {}),
        ({"CI_PIPELINE_SOURCE": "merge_request_event"}, {}),
        ({"CI_JOB_MANUAL": "false"}, {}),
        ({}, {"ref": "feature/branch"}),
        (
            {},
            {
                "pipeline": {
                    "id": PIPELINE_ID,
                    "project_id": PROJECT_ID,
                    "ref": "feature/branch",
                    "sha": SHA,
                    "source": "web",
                }
            },
        ),
        ({}, {"when": "on_success"}),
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


def test_rejects_gitlab_rerun_and_missing_api_history(
    gitlab_context: dict[str, str],
    gitlab_job: dict,
    payload: dict[str, str],
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="include_retried"):
        submit_review.receive_gitlab(
            gitlab_context, {"inputs": payload}, tmp_path, job=gitlab_job, pipeline_jobs=None
        )
    with pytest.raises(ValueError, match="include_retried"):
        submit_review.receive_gitlab(
            gitlab_context, {"inputs": payload}, tmp_path, job=None, pipeline_jobs=[gitlab_job]
        )

    retried = gitlab_job | {"retried": True}
    with pytest.raises(ValueError, match="first attempt"):
        submit_review.receive_gitlab(
            gitlab_context, {"inputs": payload}, tmp_path, job=retried, pipeline_jobs=[retried]
        )

    earlier_attempt = gitlab_job | {"id": JOB_ID - 1, "retried": True}
    with pytest.raises(ValueError, match="first attempt"):
        submit_review.receive_gitlab(
            gitlab_context,
            {"inputs": payload},
            tmp_path,
            job=gitlab_job,
            pipeline_jobs=[earlier_attempt, gitlab_job],
        )
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("env_override", "job_override"),
    [
        ({"GITLAB_USER_LOGIN": "other.user"}, {}),
        ({"GITLAB_USER_ID": "999"}, {}),
        ({"GITLAB_TRIGGERING_USER_LOGIN": "other.user"}, {}),
        ({"CI_TRIGGERING_USER_LOGIN": "other.user"}, {}),
        ({}, {"user": {"id": ACTOR_ID, "username": "other.user"}}),
        ({}, {"user": {"id": 999, "username": ACTOR}}),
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
    with pytest.raises(ValueError):
        submit_review.receive_gitlab(
            gitlab_context | env_override,
            {"inputs": payload},
            tmp_path,
            job=job,
            pipeline_jobs=[job],
        )
    assert list(tmp_path.iterdir()) == []


def test_submission_url_validation_and_self_managed_gitlab() -> None:
    assert gitlab_ci.parse_submission_url(PIPELINE_URL) == {
        "provider": "gitlab",
        "server_url": SERVER_URL,
        "repository": PROJECT_PATH,
        "url": PIPELINE_URL,
    }
    pinned = f"{SERVER_URL}/{PROJECT_PATH}/-/pipelines/{PIPELINE_ID}"
    assert gitlab_ci.parse_submission_url(pinned)["repository"] == PROJECT_PATH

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
    ):
        with pytest.raises(ValueError):
            gitlab_ci.parse_submission_url(bad)


def test_compose_accepts_gitlab_receipt_and_blocks_cross_provider_mismatch(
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


def test_gitlab_handoff_validates_receiver_and_receipt(
    saved: Path,
    gitlab_context: dict[str, str],
    gitlab_job: dict,
    tmp_path: Path,
) -> None:
    completed_job = gitlab_job | {"status": "success"}
    receiver = review_handoff.select_gitlab_handoff(
        completed_job,
        [completed_job],
        job_id=JOB_ID,
        project_id=PROJECT_ID,
        default_branch="main",
        expected_actor=ACTOR,
        expected_actor_id=ACTOR_ID,
    )
    assert receiver == {
        "id": JOB_ID,
        "pipeline_id": PIPELINE_ID,
        "actor": {"id": ACTOR_ID, "login": ACTOR},
    }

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
    with pytest.raises(ValueError, match="pipeline ID"):
        review_handoff.validate_handoff_receipt(
            receipt,
            receiver=receiver | {"pipeline_id": PIPELINE_ID + 1},
            repository=PROJECT_PATH,
            reviewed_run=source.id,
            reviewed_digests={digest},
            provider="gitlab",
        )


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


def test_gitlab_history_and_review_overlay_without_github_adapter(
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

    receipt = tmp_path / "receipt"
    _write_gitlab_receipt(
        receipt,
        gitlab_context,
        gitlab_job,
        {
            "run_id": run_id,
            "run_sha256": sha256((saved / "run.json").read_bytes()).hexdigest(),
            "request_id": "overlay-1",
            "verdict": "ADVISORY",
            "rationale": "Advisory review from GitLab.",
        },
    )
    r2_bundle = tmp_path / "r2-bundle"
    r2_results = r2_bundle / f"livingproof-results-{run_id}-r2" / "runs" / run_id
    compose(
        saved,
        r2_results,
        [receipt],
        revision=2,
        submission_workflow=PIPELINE_URL,
        public_run_url=f"run/{run_id}/",
    )
    site_dir = r2_bundle / f"livingproof-report-site-{run_id}-r2"
    site_dir.mkdir(parents=True)
    (site_dir / "index.html").write_text("<!doctype html><title>r2</title>\n", encoding="utf-8")
    r2_zip = _zip_directory(r2_bundle)

    producer_job = {
        "id": 4001,
        "name": "verify-and-report",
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
        },
        "user": {"id": ACTOR_ID, "username": ACTOR},
    }
    intake_job = gitlab_job | {
        "id": 4002,
        "status": "success",
        "artifacts_file": {"filename": "artifacts.zip"},
        "pipeline": {
            "id": 8002,
            "project_id": PROJECT_ID,
            "ref": "main",
            "sha": SHA,
            "source": "web",
        },
    }
    mr_pipeline = {
        "id": 8003,
        "project_id": PROJECT_ID,
        "ref": "main",
        "sha": SHA,
        "source": "merge_request_event",
    }

    responses = {
        f"/projects/{PROJECT_ID}/pipelines?ref=main&status=success&per_page=100&page=1": [
            producer_job["pipeline"],
            intake_job["pipeline"],
            mr_pipeline,
        ],
        f"/projects/{PROJECT_ID}/pipelines/8001/jobs?include_retried=true&per_page=100&page=1": [
            producer_job
        ],
        f"/projects/{PROJECT_ID}/pipelines/8002/jobs?include_retried=true&per_page=100&page=1": [
            intake_job
        ],
        f"/projects/{PROJECT_ID}/jobs/4001": producer_job,
        f"/projects/{PROJECT_ID}/jobs/4002": intake_job,
    }
    zips = {
        f"/projects/{PROJECT_ID}/jobs/4001/artifacts": r1_zip,
        f"/projects/{PROJECT_ID}/jobs/4002/artifacts": r2_zip,
    }

    def fake_json(url: str, headers: dict[str, str]):
        assert "PRIVATE-TOKEN" in headers
        suffix = url.removeprefix(f"{SERVER_URL}/api/v4")
        if suffix not in responses:
            raise AssertionError(f"Unexpected GitLab API call: {suffix}")
        return responses[suffix], ""

    def fake_bytes(url: str, headers: dict[str, str]) -> bytes:
        assert "PRIVATE-TOKEN" in headers
        suffix = url.removeprefix(f"{SERVER_URL}/api/v4")
        return zips[suffix]

    store = gitlab_ci.GitLabStore(
        PROJECT_PATH,
        server_url=SERVER_URL,
        project_id=PROJECT_ID,
        default_branch="main",
        auth_headers={"PRIVATE-TOKEN": "fixture"},
        json_fetcher=fake_json,
        bytes_fetcher=fake_bytes,
    )
    history_out = tmp_path / "loaded-history"
    gitlab_ci.load_gitlab_default_branch_history(store, history_out, limit=20)
    index = json.loads((history_out / "index.json").read_text(encoding="utf-8"))
    assert index["source"] == {
        "kind": "gitlab-ci-artifacts",
        "location": PROJECT_PATH,
        "ref": "main",
    }
    assert [entry["id"] for entry in index["runs"]] == [run_id]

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
    assert any(entry["id"].startswith("human-review-") for entry in shown.manifest["evaluators"])
    assert review_history.relative_offer_problems(ready_out, ids) == []

    # Listed artifact failure must raise HistoryDownloadError instead of falling back.
    broken_store = gitlab_ci.GitLabStore(
        PROJECT_PATH,
        server_url=SERVER_URL,
        project_id=PROJECT_ID,
        default_branch="main",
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
