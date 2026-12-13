# SPDX-License-Identifier: Apache-2.0
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from livingproof_evaluator_mcp import practice_intake


@pytest.fixture
def context():
    return {
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REPOSITORY": "Living-Proof-Labs/livingproof-evaluator-mcp",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_ACTOR": "aroller",
        "GITHUB_ACTOR_ID": "312949",
        "GITHUB_TRIGGERING_ACTOR": "aroller",
    }


@pytest.fixture
def payload():
    return {
        "run_id": "01a262d6-8ef7-7460-90a3-986c13a3f1a0",
        "request_id": "review:shift-7.attempt_1",
        "verdict": "ADVISORY",
        "rationale": "  First finding\nSecond finding: “text” and <example>  ",
    }


@pytest.mark.parametrize("ref", ["refs/heads/main", "refs/heads/keel/review"])
@pytest.mark.parametrize("verdict", ["PASS", "FAIL", "ADVISORY"])
def test_retains_valid_payload_without_resolving_run(context, payload, ref, verdict):
    payload = payload | {
        "run_id": "01b789ab-cdef-7123-b456-0123456789ab",
        "request_id": "new-review-request",
        "verdict": verdict,
    }
    assert (
        practice_intake.capture_payload(
            context | {"GITHUB_REF": ref}, {"inputs": payload, "outside": "not an input"}
        )
        == payload
    )


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("GITHUB_ACTOR", "someone-else"),
        ("GITHUB_ACTOR_ID", "999"),
        ("GITHUB_TRIGGERING_ACTOR", "someone-else"),
        ("GITHUB_RUN_ATTEMPT", "2"),
        ("GITHUB_REPOSITORY", "another/repo"),
        ("GITHUB_EVENT_NAME", "push"),
    ],
)
def test_refuse_untrusted_provenance(context, payload, key, value):
    with pytest.raises(ValueError):
        practice_intake.capture_payload(context | {key: value}, {"inputs": payload})


@pytest.mark.parametrize(
    "changes",
    [
        {"extra": "not a declared input"},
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
    ],
)
def test_refuse_invalid_payload(context, payload, changes):
    with pytest.raises(ValueError):
        practice_intake.capture_payload(context, {"inputs": payload | changes})


def test_runner_writes_only_the_exact_receipt(context, payload, tmp_path):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"inputs": payload, "outside": "not an input"}), encoding="utf-8")
    env = os.environ | context | {"GITHUB_EVENT_PATH": str(event), "RUNNER_TEMP": str(tmp_path)}
    command = [sys.executable, str(Path(practice_intake.__file__))]
    target = tmp_path / "submitted-payload.json"
    rejected = subprocess.run(
        command, env=env | {"GITHUB_ACTOR_ID": "999"}, capture_output=True, check=False
    )
    assert rejected.returncode != 0
    assert not target.exists()
    result = subprocess.run(command, env=env, capture_output=True, check=True)
    original = target.read_bytes()
    assert json.loads(original) == payload
    assert b"First finding" not in result.stdout + result.stderr
    assert not (tmp_path / "livingproof-practice-review.json").exists()
    assert subprocess.run(command, env=env, capture_output=True, check=False).returncode != 0
    assert target.read_bytes() == original


def test_omitted_or_blank_bundle_keeps_legacy_receipt(context, payload):
    assert (
        practice_intake.capture_payload(context, {"inputs": payload | {"review_bundle": ""}})
        == payload
    )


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
            "GITHUB_WORKFLOW_REF": f"{practice_intake.REPOSITORY}/{practice_intake.INTAKE}@refs/heads/main",
        }
    )
    subprocess.run(
        [sys.executable, str(Path(practice_intake.__file__))],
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
