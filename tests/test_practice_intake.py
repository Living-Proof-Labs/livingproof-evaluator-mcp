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
        "GITHUB_RUN_ID": "123456",
        "GITHUB_SHA": "a" * 40,
    }


@pytest.fixture
def inputs():
    return {
        "run_id": "01a262d6-8ef7-7460-90a3-986c13a3f1a0",
        "request_id": "practice-01",
        "verdict": "ADVISORY",
        "rationale": "The mock observation does not grade robot behavior.",
    }


@pytest.mark.parametrize(
    ("request_id", "verdict"),
    [
        ("practice-01", "PASS"),
        ("practice-02", "FAIL"),
        ("practice-03", "ADVISORY"),
    ],
)
def test_practice_verdicts(context, inputs, request_id, verdict):
    record = practice_intake.validate(
        context, {"inputs": inputs | {"request_id": request_id, "verdict": verdict}}
    )
    assert record["verdict"] == verdict
    assert record["request_id"] == request_id
    assert record["reviewer"] == {"github_login": "aroller", "github_actor_id": 312949}
    assert record["fixture"]["kind"] == "mock"
    assert record["source"]["workflow_run_id"] == 123456


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("GITHUB_ACTOR", "someone-else"),
        ("GITHUB_ACTOR_ID", "999"),
        ("GITHUB_TRIGGERING_ACTOR", "someone-else"),
        ("GITHUB_RUN_ATTEMPT", "2"),
        ("GITHUB_REF", "refs/heads/other"),
        ("GITHUB_REPOSITORY", "another/repo"),
        ("GITHUB_EVENT_NAME", "push"),
    ],
)
def test_reject_wrong_provenance(context, inputs, key, value):
    with pytest.raises(ValueError):
        practice_intake.validate(context | {key: value}, {"inputs": inputs})


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("run_id", "another-run"),
        ("request_id", "unassigned"),
        ("verdict", "pass"),
        ("rationale", "\n"),
        ("rationale", "multiple\nlines"),
        ("rationale", "x" * 301),
        ("reviewer", "aroller"),
    ],
)
def test_reject_wrong_inputs(context, inputs, key, value):
    with pytest.raises(ValueError):
        practice_intake.validate(context, {"inputs": inputs | {key: value}})


def test_exact_runner_entry_point_writes_one_new_file(context, inputs, tmp_path):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"inputs": inputs | {"verdict": "unknown"}}), encoding="utf-8")
    env = os.environ | context | {"GITHUB_EVENT_PATH": str(event), "RUNNER_TEMP": str(tmp_path)}
    command = [sys.executable, str(Path(practice_intake.__file__))]
    target = tmp_path / "livingproof-practice-review.json"
    assert subprocess.run(command, env=env, capture_output=True, check=False).returncode != 0
    assert not target.exists()

    rationale = "Quote: $(not-a-command) and <not-a-tag>"
    event.write_text(json.dumps({"inputs": inputs | {"rationale": rationale}}), encoding="utf-8")
    subprocess.run(command, env=env, check=True)
    original = target.read_bytes()
    assert json.loads(original)["rationale"] == rationale
    assert subprocess.run(command, env=env, capture_output=True, check=False).returncode != 0
    assert target.read_bytes() == original


def test_capture_is_exact_and_separate_from_branch_rejection(context, inputs, tmp_path):
    payload = inputs | {"rationale": "  Kept exactly: “mock” and <text>  "}
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"inputs": payload, "unrelated": {"omit": True}}))
    env = (
        os.environ
        | context
        | {
            "GITHUB_REF": "refs/heads/keel/practice",
            "GITHUB_EVENT_PATH": str(event),
            "RUNNER_TEMP": str(tmp_path),
        }
    )
    command = [sys.executable, str(Path(practice_intake.__file__))]
    capture = subprocess.run(
        [*command, "--capture-payload"], env=env, check=True, capture_output=True
    )
    captured = tmp_path / "submitted-payload.json"
    assert json.loads(captured.read_bytes()) == payload
    assert b"<text>" not in capture.stdout + capture.stderr
    assert subprocess.run(command, env=env, capture_output=True, check=False).returncode != 0
    assert not (tmp_path / "livingproof-practice-review.json").exists()
    assert json.loads(captured.read_bytes()) == payload


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("GITHUB_ACTOR_ID", "999"),
        ("GITHUB_TRIGGERING_ACTOR", "someone-else"),
        ("GITHUB_RUN_ATTEMPT", "2"),
        ("GITHUB_REPOSITORY", "another/repo"),
        ("GITHUB_EVENT_NAME", "push"),
    ],
)
def test_refuse_capture_with_untrusted_provenance(context, inputs, key, value):
    with pytest.raises(ValueError):
        practice_intake.capture_payload(context | {key: value}, {"inputs": inputs})


@pytest.mark.parametrize(
    "change",
    [
        {"extra": "not a declared input"},
        {"rationale": "mock" + " " * 300},
        {"rationale": "\t" + "mock"},
        {"verdict": False},
        {"run_id": "a different run"},
    ],
)
def test_refuse_capture_of_unexpected_inputs(context, inputs, change):
    with pytest.raises(ValueError):
        practice_intake.capture_payload(context, {"inputs": inputs | change})
