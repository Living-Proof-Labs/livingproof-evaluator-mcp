# SPDX-License-Identifier: Apache-2.0
"""The installed intake command works for any repository that owns its results."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from livingproof_evaluator_mcp import submit_review

CONSUMER = "example-owner/independent-consumer"
COMMAND = ["livingproof", "evaluator-mcp", "receive-review"]


@pytest.fixture
def runner(tmp_path):
    event = tmp_path / "event.json"
    output = tmp_path / "step-output"
    receipts = tmp_path / "receipts"
    receipts.mkdir()
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("GITHUB_", "RUNNER_"))
    } | {
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REPOSITORY": CONSUMER,
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_RUN_ID": "4102",
        "GITHUB_WORKFLOW_REF": f"{CONSUMER}/{submit_review.WORKFLOW}@refs/heads/main",
        "GITHUB_ACTOR": "reviewer-one",
        "GITHUB_ACTOR_ID": "5150",
        "GITHUB_TRIGGERING_ACTOR": "reviewer-one",
        "GITHUB_EVENT_PATH": str(event),
        "GITHUB_OUTPUT": str(output),
        "RUNNER_TEMP": str(receipts),
    }

    def dispatch(_context=None, **inputs):
        event.write_text(json.dumps({"inputs": inputs}), encoding="utf-8")
        output.write_text("", encoding="utf-8")
        result = subprocess.run(
            COMMAND, env=env | (_context or {}), capture_output=True, check=False
        )
        return (
            result,
            output.read_text(encoding="utf-8"),
            sorted(p.name for p in receipts.iterdir()),
        )

    dispatch.receipts = receipts
    return dispatch


@pytest.fixture
def payload():
    return {
        "run_id": "01b789ab-cdef-7123-b456-0123456789ab",
        "run_sha256": "c" * 64,
        "request_id": "consumer-review-1",
        "verdict": "PASS",
        "rationale": "The saved evidence supports a pass.",
    }


def test_installed_command_records_receipt_in_the_consuming_repository(runner, payload):
    result, output, files = runner(**payload)
    assert result.returncode == 0, result.stderr
    assert output == "accepted=true\n"
    assert files == ["accepted-review.json", "submitted-payload.json"]
    receipt = runner.receipts
    assert json.loads((receipt / "submitted-payload.json").read_bytes()) == payload
    metadata = json.loads((receipt / "accepted-review.json").read_bytes())
    assert metadata["repository"] == CONSUMER
    assert metadata["workflow_run_id"] == "4102"
    assert metadata["actor"] == "reviewer-one"


def test_installed_command_dry_run_records_nothing(runner, payload):
    result, output, files = runner(**payload, dry_run="true")
    assert result.returncode == 0, result.stderr
    assert output == "accepted=false\n"
    assert files == []


@pytest.mark.parametrize(
    "changes",
    [
        {"run_sha256": "not-a-digest"},
        {"run_id": "01b789ab-cdef-4123-b456-0123456789ab"},
        {"verdict": "MAYBE"},
    ],
)
def test_installed_command_rejects_invalid_request_without_receipt(runner, payload, changes):
    result, output, files = runner(**(payload | changes))
    assert result.returncode != 0
    assert "accepted=true" not in output
    assert files == []


def test_installed_command_rejects_a_workflow_outside_the_consumer(runner, payload):
    foreign = {
        "GITHUB_WORKFLOW_REF": "Living-Proof-Labs/livingproof-evaluator-mcp/"
        f"{submit_review.WORKFLOW}@refs/heads/main"
    }
    result, output, files = runner(foreign, **payload)
    assert result.returncode != 0
    assert "accepted=true" not in output
    assert files == []


ROOT = Path(__file__).resolve().parents[1]
ACTION = ROOT / ".github/actions/human-evaluation-intake/action.yml"


def action_intake_command():
    """Return the shell command the intake Action runs in its 'receive' step."""
    lines = ACTION.read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == "id: receive")
    run = next(i for i in range(start, len(lines)) if lines[i].strip().startswith("run:"))
    indent = len(lines[run]) - len(lines[run].lstrip())
    body = []
    for line in lines[run + 1 :]:
        if line.strip() and len(line) - len(line.lstrip()) <= indent:
            break
        body.append(line.strip())
    command = " ".join(part for part in body if part)
    return command.replace("$INTAKE_SOURCE", str(ROOT))


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv is required for the isolated install")
@pytest.mark.parametrize(
    ("changes", "expected_code", "expected_output", "expected_files"),
    [
        ({}, 0, "accepted=true\n", ["accepted-review.json", "submitted-payload.json"]),
        ({"dry_run": "true"}, 0, "accepted=false\n", []),
        ({"verdict": "MAYBE"}, 1, "", []),
    ],
)
def test_action_command_runs_from_an_isolated_no_project_install(
    runner, payload, tmp_path, changes, expected_code, expected_output, expected_files
):
    # Run outside the checkout with a fresh HOME so uv cannot pick up this
    # project's .venv (which has the dev-only umbrella livingproof CLI), as on
    # the runner where the Action executes.
    workdir = tmp_path / "isolated"
    workdir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    event = tmp_path / "event.json"
    output = tmp_path / "step-output"
    event.write_text(json.dumps({"inputs": payload | changes}), encoding="utf-8")
    output.write_text("", encoding="utf-8")
    base = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("GITHUB_", "RUNNER_", "VIRTUAL_ENV", "UV_"))
    }
    env = base | {
        "HOME": str(home),
        "PATH": os.pathsep.join(
            part
            for part in base.get("PATH", "").split(os.pathsep)
            if part and Path(part).resolve() != (ROOT / ".venv/bin").resolve()
        ),
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REPOSITORY": CONSUMER,
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_RUN_ID": "4102",
        "GITHUB_WORKFLOW_REF": f"{CONSUMER}/{submit_review.WORKFLOW}@refs/heads/main",
        "GITHUB_ACTOR": "reviewer-one",
        "GITHUB_ACTOR_ID": "5150",
        "GITHUB_TRIGGERING_ACTOR": "reviewer-one",
        "GITHUB_EVENT_PATH": str(event),
        "GITHUB_OUTPUT": str(output),
        "RUNNER_TEMP": str(runner.receipts),
    }
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", action_intake_command()],
        cwd=workdir,
        env=env,
        capture_output=True,
        check=False,
    )
    assert result.returncode == expected_code, result.stderr.decode()
    assert output.read_text(encoding="utf-8") == expected_output
    assert sorted(p.name for p in runner.receipts.iterdir()) == expected_files
