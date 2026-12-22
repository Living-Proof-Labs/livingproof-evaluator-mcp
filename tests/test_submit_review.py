# SPDX-License-Identifier: Apache-2.0
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from livingproof_evaluator_mcp import submit_review


@pytest.fixture
def context():
    return {
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REPOSITORY": "Living-Proof-Labs/livingproof-evaluator-mcp",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_RUN_ID": "27",
        "GITHUB_WORKFLOW_REF": f"Living-Proof-Labs/livingproof-evaluator-mcp/{submit_review.WORKFLOW}@refs/heads/main",
        "GITHUB_ACTOR": "aroller",
        "GITHUB_ACTOR_ID": "312949",
        "GITHUB_TRIGGERING_ACTOR": "aroller",
    }


@pytest.fixture
def payload():
    return {
        "run_id": "01a262d6-8ef7-7460-90a3-986c13a3f1a0",
        "run_sha256": "a" * 64,
        "request_id": "review:shift-7.attempt_1",
        "verdict": "ADVISORY",
        "rationale": "  First finding\nSecond finding: “text” and <example>  ",
    }


@pytest.mark.parametrize("verdict", ["PASS", "FAIL", "ADVISORY"])
def test_retains_valid_payload_without_resolving_run(payload, verdict):
    payload = payload | {
        "run_id": "01b789ab-cdef-7123-b456-0123456789ab",
        "request_id": "new-review-request",
        "verdict": verdict,
    }
    assert submit_review.validated_review({"inputs": payload, "outside": "not an input"}) == payload


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("GITHUB_ACTOR", "someone-else"),
        ("GITHUB_ACTOR_ID", ""),
        ("GITHUB_TRIGGERING_ACTOR", "someone-else"),
        ("GITHUB_RUN_ATTEMPT", "2"),
        ("GITHUB_REPOSITORY", "another/repo"),
        ("GITHUB_REF", "refs/heads/other"),
        ("GITHUB_EVENT_NAME", "push"),
    ],
)
def test_refuse_untrusted_provenance(context, payload, key, value, tmp_path):
    with pytest.raises(ValueError):
        submit_review.receive(context | {key: value}, {"inputs": payload}, tmp_path)


@pytest.mark.parametrize(
    "changes",
    [
        {"extra": "not a declared input"},
        {"actor": "another-reviewer", "actor_id": "12345"},
        {"assisting_client": "<script>"},
        {"assisting_client": "fake\nreport"},
        {"assisting_client": " spaced "},
        {"assisting_client": "x" * 49},
        {"run_id": "not-a-run-id"},
        {"run_id": "01b789ab-cdef-4123-b456-0123456789ab"},
        {"run_id": "01B789AB-CDEF-7123-B456-0123456789AB"},
        {"request_id": "../escape"},
        {"request_id": "r" * 129},
        {"verdict": "UNKNOWN"},
        {"verdict": False},
        {"rationale": "  "},
        {"rationale": "x" * 2001},
        {"rationale": "text\x00"},
        {"dry_run": ""},
        {"dry_run": "maybe"},
        {"dry_run": "true"},
        {"run_sha256": "b" * 63},
    ],
)
def test_refuse_invalid_payload(payload, changes):
    with pytest.raises(ValueError):
        submit_review.validated_review({"inputs": payload | changes})


def test_runner_writes_only_the_exact_receipt(context, payload, tmp_path):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"inputs": payload, "outside": "not an input"}), encoding="utf-8")
    env = os.environ | context | {"GITHUB_EVENT_PATH": str(event), "RUNNER_TEMP": str(tmp_path)}
    command = [sys.executable, str(Path(submit_review.__file__))]
    target = tmp_path / "submitted-payload.json"
    rejected = subprocess.run(
        command, env=env | {"GITHUB_ACTOR_ID": ""}, capture_output=True, check=False
    )
    assert rejected.returncode != 0
    assert not target.exists()
    result = subprocess.run(command, env=env, capture_output=True, check=True)
    original = target.read_bytes()
    assert json.loads(original) == payload
    assert b"First finding" not in result.stdout + result.stderr
    assert subprocess.run(command, env=env, capture_output=True, check=False).returncode != 0
    assert target.read_bytes() == original


def test_receiver_accepts_another_authenticated_github_user(context, payload, tmp_path):
    authenticated = context | {
        "GITHUB_ACTOR": "another-reviewer",
        "GITHUB_ACTOR_ID": "12345",
        "GITHUB_TRIGGERING_ACTOR": "another-reviewer",
    }
    assert submit_review.receive(authenticated, {"inputs": payload}, tmp_path)


def test_omitted_or_blank_bundle_keeps_payload(payload):
    assert submit_review.validated_review({"inputs": payload | {"review_bundle": ""}}) == payload


@pytest.mark.parametrize("client", ["roboto", "New Robotics_AI 2.0", "x", "x" * 48])
def test_saves_reported_client_exactly_without_a_provider_registry(payload, client):
    selected = payload | {"assisting_client": client}
    assert submit_review.validated_review({"inputs": selected}) == selected


def test_runner_binds_new_receipt_to_caller_and_exact_payload(context, payload, tmp_path):
    from hashlib import sha256

    event = tmp_path / "event.json"
    event.write_text(json.dumps({"inputs": payload | {"assisting_client": "claude"}}))
    env = (
        os.environ
        | context
        | {
            "GITHUB_EVENT_PATH": str(event),
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_RUN_ID": "27",
            "GITHUB_WORKFLOW_REF": context["GITHUB_WORKFLOW_REF"],
        }
    )
    subprocess.run(
        [sys.executable, str(Path(submit_review.__file__))],
        env=env,
        capture_output=True,
        check=True,
    )
    raw = (tmp_path / "submitted-payload.json").read_bytes()
    meta = json.loads((tmp_path / "accepted-review.json").read_bytes())
    assert json.loads(raw) == payload | {"assisting_client": "claude"}
    assert meta["actor"] == "aroller"
    assert meta["actor_id"] == context["GITHUB_ACTOR_ID"]
    assert meta["payload_sha256"] == sha256(raw).hexdigest()
    assert meta["workflow_run_id"] == "27"
    assert "assisting_client" not in meta


def test_dry_run_validates_without_writing_receipt_or_bundle(context, payload, tmp_path):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"inputs": payload | {"dry_run": "true"}}))
    env = os.environ | context | {"GITHUB_EVENT_PATH": str(event), "RUNNER_TEMP": str(tmp_path)}
    command = [sys.executable, str(Path(submit_review.__file__))]
    result = subprocess.run(command, env=env, capture_output=True, check=True)
    assert b"No review was recorded" in result.stdout
    assert list(tmp_path.iterdir()) == [event]
    event.write_text(
        json.dumps({"inputs": payload | {"dry_run": "true", "review_bundle": "invalid"}})
    )
    assert subprocess.run(command, env=env, capture_output=True, check=False).returncode != 0
    assert list(tmp_path.iterdir()) == [event]
    event.write_text(json.dumps({"inputs": payload | {"dry_run": "false"}}))
    subprocess.run(command, env=env, capture_output=True, check=True)
    assert json.loads((tmp_path / "submitted-payload.json").read_bytes())["dry_run"] == "false"
    assert (tmp_path / "accepted-review.json").is_file()
