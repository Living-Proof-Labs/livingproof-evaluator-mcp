# SPDX-License-Identifier: Apache-2.0
"""Exercise the released loader and offline side records against the same evidence bytes."""

import json
import os
import subprocess
import sys
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from importlib.resources import files
from pathlib import Path
from uuid import UUID

import pytest
from jsonschema import Draft202012Validator
from livingproof_evaluator_schema import SCHEMA_ROOT
from livingproof_results import verify_run
from referencing import Registry, Resource

from livingproof_evaluator_mcp.advisory_state import Callback, accept, judgment
from livingproof_evaluator_mcp.results_advisory import request_from_run

DESCRIPTOR = Path(__file__).parent / "fixtures" / "mcp-offline-evaluator.json"
NOW = datetime(2026, 12, 10, 10, tzinfo=UTC)
DEADLINE = NOW + timedelta(minutes=1)
REQUEST_ID = UUID("00000000-0000-4000-8000-000000000001")


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def validate(name, value):
    schemas = {p.name: load(p) for p in SCHEMA_ROOT.iterdir() if p.name.endswith(".schema.json")}
    registry = Registry().with_resources(
        (schema["$id"], Resource.from_contents(schema)) for schema in schemas.values()
    )
    Draft202012Validator(schemas[name], registry=registry).validate(value)


def save(path, value):
    path.write_text(json.dumps(value, sort_keys=True, default=str), encoding="utf-8")


def tree(root):
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def verify_fixture(root, config, output, descriptors):
    cli = Path(sys.executable).with_name("livingproof")
    args = [
        str(cli),
        "verifier",
        "run",
        "--config",
        str(config),
        "--output",
        str(output),
        "--robot",
        "",
        "--sim",
        "",
    ]
    for descriptor in descriptors:
        args += ["--evaluator", str(descriptor)]
    env = {key: value for key, value in os.environ.items() if not key.startswith("LIVINGPROOF_")}
    result = subprocess.run(
        args, cwd=root, env=env, text=True, capture_output=True, timeout=30, check=False
    )
    assert result.returncode == 0, result.stdout + result.stderr
    (directory,) = (output / "runs").iterdir()
    return verify_run(directory)


def test_installed_descriptor_and_separate_offline_lifecycle(tmp_path):
    grader = tmp_path / "grader.json"
    grade_mock = files("livingproof_evaluator_mock") / "descriptors" / "mock-evaluator-pass.json"
    grade_descriptor = {**load(grade_mock), "grading": "robot"}
    validate("implementation.schema.json", grade_descriptor)
    save(grader, grade_descriptor)
    config = tmp_path / "verifier.json"
    save(
        config,
        {
            "format": "livingproof-verifier-config/2.0.0",
            "trial": {"name": "mcp-offline-fixture"},
            "evaluators": [],
        },
    )
    original = verify_fixture(tmp_path, config, tmp_path / "original", [grader])
    original_bytes = tree(original.folder)
    request = request_from_run(
        original.folder, request_id=REQUEST_ID, opened_at=NOW, deadline=DEADLINE
    )
    states = tmp_path / "advisory-records"
    states.mkdir()
    save(states / "request.json", asdict(request))
    correlation = {"run_id": request.run_id, "request_id": str(request.request_id)}
    save(states / "pending.json", {**correlation, **asdict(judgment(request, NOW))})
    assert load(states / "pending.json") == {**correlation, "status": "pending", "verdict": "PASS"}

    # This is a separate synthetic Verifier run to invoke the synchronous ABI.
    # There is no hook for invoking an evaluator asynchronously on an existing run.
    # Keep the synthetic advisory fixture separate from the saved graded run.
    implementation = load(DESCRIPTOR)
    validate("implementation.schema.json", implementation)
    demo = verify_fixture(tmp_path, config, tmp_path / "descriptor-proof", [DESCRIPTOR])
    assert [(record["id"], record["grading"]) for record in demo.manifest["evaluators"]] == [
        (implementation["id"], "none")
    ]
    (artifact,) = demo.find(role="evaluator-result", producer=implementation["id"])
    output = demo.path(artifact)
    (evidence_artifact,) = demo.find(role="evidence-manifest")
    evidence = demo.path(evidence_artifact)
    evidence_bytes = evidence.read_bytes()
    advisory = load(output)
    validate("evaluator-result.schema.json", advisory)
    assert advisory["format"] == implementation["result"]
    assert advisory["evaluator"]["id"] == implementation["id"]
    assert advisory["inputs"] == [
        {
            "role": "evidence-manifest",
            "uri": evidence.name,
            "sha256": sha256(evidence_bytes).hexdigest(),
        }
    ]
    assert "No provider was contacted." in advisory["advisory"]["details"]
    # The local test harness supplies trusted callback correlation, not the descriptor.
    callback = Callback(
        request.run_id, REQUEST_ID, request.run_sha256, sha256(output.read_bytes()).hexdigest()
    )
    with pytest.raises(ValueError, match="different run, request, or manifest"):
        accept(request, replace(callback, request_id=UUID(int=2)), NOW)
    receipt = accept(request, callback, NOW)
    save(states / "callback.json", asdict(receipt))
    final = judgment(request, DEADLINE, receipt=receipt)
    save(states / "judgment.json", {**correlation, **asdict(final)})
    assert load(states / "judgment.json") == {
        **correlation,
        "status": "complete",
        "verdict": "PASS",
    }
    accepted = tree(states)
    assert accept(request, callback, DEADLINE, existing=receipt) is receipt
    assert tree(states) == accepted
    assert asdict(judgment(request, DEADLINE)) == {"status": "timed_out", "verdict": "PASS"}
    with pytest.raises(ValueError, match="deadline has passed"):
        accept(request, callback, DEADLINE)

    assert evidence.read_bytes() == evidence_bytes
    assert tree(original.folder) == original_bytes


@pytest.mark.parametrize(
    ("extra", "accepted"),
    [
        ({}, True),
        ({"host_health": {"path": "observation/host-health.json"}}, True),
        ({"host_health": {"path": "../host-health.json"}}, False),
        ({"host_health": {"path": "observation/host-health.json", "extra": 1}}, False),
        ({"trial": {"name": "mcp-offline-fixture"}}, False),
    ],
)
def test_fixture_module_accepts_only_exact_synthetic_evidence(tmp_path, extra, accepted):
    evidence = tmp_path / "evidence.json"
    output = tmp_path / "result.json"
    module = load(DESCRIPTOR)["entrypoint"]["module"]
    save(
        evidence,
        {"format": "livingproof-hallway-evidence/2.0.0", "id": "mcp-offline-fixture", **extra},
    )
    original = evidence.read_bytes()
    result = subprocess.run(
        [sys.executable, "-I", "-m", module, str(evidence), "--out", str(output)],
        cwd=tmp_path,
        timeout=10,
        check=False,
    )
    assert result.returncode == (0 if accepted else 2)
    assert output.exists() is accepted
    assert evidence.read_bytes() == original
    if accepted:
        advisory = load(output)
        assert advisory["inputs"] == [
            {
                "role": "evidence-manifest",
                "uri": evidence.name,
                "sha256": sha256(original).hexdigest(),
            }
        ]
        assert "verdict" not in advisory
        assert "No provider was contacted." in advisory["advisory"]["details"]
        assert not (tmp_path / "observation").exists()


def test_fixture_module_refuses_nonfixture_input_or_output_overwrite(tmp_path):
    evidence = tmp_path / "evidence.json"
    output = tmp_path / "result.json"
    module = load(DESCRIPTOR)["entrypoint"]["module"]
    cmd = [sys.executable, "-I", "-m", module, str(evidence), "--out"]

    save(evidence, {})
    result = subprocess.run([*cmd, str(output)], cwd=tmp_path, timeout=10, check=False)
    assert result.returncode == 2
    assert not output.exists()
    save(evidence, {"format": "livingproof-hallway-evidence/2.0.0", "id": "mcp-offline-fixture"})
    original = evidence.read_bytes()
    result = subprocess.run([*cmd, str(evidence)], cwd=tmp_path, timeout=10, check=False)
    assert result.returncode == 2
    assert evidence.read_bytes() == original


def test_human_preview_uses_saved_pass_without_rewriting_results(tmp_path):
    config = tmp_path / "verifier.json"
    save(
        config,
        {
            "format": "livingproof-verifier-config/2.0.0",
            "trial": {"name": "preview"},
            "evaluators": [],
        },
    )
    grader = files("livingproof_evaluator_mock") / "descriptors" / "mock-evaluator-pass.json"
    source = tmp_path / "saved-report"
    original = verify_fixture(tmp_path, config, source, [grader])
    assert original.manifest["verdict"] == "PASS"
    (source / "index.html").write_text("original viewer", encoding="utf-8")
    (source / "style.css").write_text("/* original stylesheet */", encoding="utf-8")
    before = tree(source)

    repo = Path(__file__).resolve().parents[1]
    fixture = load(repo / "tests/fixtures/human-evaluation-preview.json")
    fixture["rationale"] += " <script>not executable</script>"
    sample = tmp_path / "synthetic-review.json"
    save(sample, fixture)
    output = tmp_path / "preview"
    subprocess.run(
        [
            sys.executable,
            str(repo / "tools/human-review-preview.py"),
            "--report",
            str(source),
            "--fixture",
            str(sample),
            "--output",
            str(output),
        ],
        check=True,
        capture_output=True,
        timeout=10,
    )

    record = load(output / "human-evaluation.json")
    assert record["run_id"] == original.id
    assert record["run_sha256"] == sha256((original.folder / "run.json").read_bytes()).hexdigest()
    page = (output / "index.html").read_text(encoding="utf-8")
    assert "ADVISORY" in page and "PASS" in page and "Synthetic example" in page
    assert "<script>" not in page and "&lt;script&gt;not executable" in page
    assert 'href="report/index.html"' in page and 'href="report/style.css"' in page
    assert tree(source) == before == tree(output / "report")
