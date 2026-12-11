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
    evidence = tmp_path / "evidence.json"
    save(evidence, {"format": "livingproof-mcp-offline-fixture/1"})
    evidence_bytes = evidence.read_bytes()
    grader = tmp_path / "grader.json"
    grade_mock = files("livingproof_evaluator_mock") / "descriptors" / "mock-evaluator-pass.json"
    grade_descriptor = {**load(grade_mock), "grading": "robot"}
    validate("implementation.schema.json", grade_descriptor)
    save(grader, grade_descriptor)
    config = tmp_path / "verifier.json"
    save(
        config,
        {
            "format": "livingproof-verifier-config/1.0.0",
            "trial": {"name": "offline-fixture", "evidence_manifest": evidence.name},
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
    # Keep this fixture out of graded runs: Verifier 11.6.0 combines even "none"
    # evaluator verdicts into its aggregate, and a valid advisory has no verdict.
    implementation = load(DESCRIPTOR)
    validate("implementation.schema.json", implementation)
    demo = verify_fixture(tmp_path, config, tmp_path / "descriptor-proof", [DESCRIPTOR])
    assert [(record["id"], record["grading"]) for record in demo.manifest["evaluators"]] == [
        (implementation["id"], "none")
    ]
    (artifact,) = demo.find(role="evaluator-result", evaluator=implementation["id"])
    output = demo.path(artifact)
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


def test_fixture_module_refuses_nonfixture_input_or_output_overwrite(tmp_path):
    evidence = tmp_path / "evidence.json"
    output = tmp_path / "result.json"
    module = load(DESCRIPTOR)["entrypoint"]["module"]
    cmd = [sys.executable, "-I", "-m", module, str(evidence), "--out"]

    save(evidence, {})
    result = subprocess.run([*cmd, str(output)], cwd=tmp_path, timeout=10, check=False)
    assert result.returncode == 2
    assert not output.exists()
    save(evidence, {"format": "livingproof-mcp-offline-fixture/1"})
    original = evidence.read_bytes()
    result = subprocess.run([*cmd, str(evidence)], cwd=tmp_path, timeout=10, check=False)
    assert result.returncode == 2
    assert evidence.read_bytes() == original


def test_human_preview_uses_saved_pass_without_rewriting_results(tmp_path):
    evidence = tmp_path / "evidence.json"
    save(evidence, {})
    config = tmp_path / "verifier.json"
    save(
        config,
        {
            "format": "livingproof-verifier-config/1.0.0",
            "trial": {"name": "preview", "evidence_manifest": evidence.name},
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
    guide = (output / "review-instructions-v1.md").read_bytes()
    discovery = load(output / "review-manifest.json")
    assert discovery["review_guide"] == {
        "version": 1,
        "path": "review-instructions-v1.md",
        "sha256": sha256(guide).hexdigest(),
    }
    assert guide == (repo / "docs/review-instructions-v1.md").read_bytes()
    assert discovery["mode"] == "read-only-preview"
    assert discovery["run_id"] == original.id
    assert (output / discovery["saved_run"]).read_bytes() == (
        original.folder / "run.json"
    ).read_bytes()
    assert 'rel="describedby" type="text/markdown" href="review-instructions-v1.md"' in page
    assert 'href="review-manifest.json"' in page
    assert tree(source) == before == tree(output / "report")
