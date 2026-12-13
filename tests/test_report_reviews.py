# SPDX-License-Identifier: Apache-2.0
import base64
import io
import json
import zipfile
from hashlib import sha256
from importlib.metadata import entry_points

import pytest
from click.testing import CliRunner
from jsonschema import Draft202012Validator
from livingproof_evaluator_schema import SCHEMA_ROOT
from livingproof_results import copy_golden, golden_run, verify_run
from referencing import Registry, Resource

from livingproof_evaluator_mcp.cli import evaluator_mcp
from livingproof_evaluator_mcp.practice_intake import INTAKE, RECEIPT_FORMAT, REPOSITORY
from livingproof_evaluator_mcp.report_reviews import _evaluator_version, compose
from livingproof_evaluator_mcp.review_bundle import decode_bundle


@pytest.mark.parametrize(
    ("package_version", "semver"),
    [("0.1.dev1", "0.1.0-dev.1"), ("1.6.1.dev1", "1.6.1-dev.1"), ("1.6.1", "1.6.1")],
)
def test_evaluator_version_normalizes_hatch_development_builds(package_version, semver):
    assert _evaluator_version(package_version) == semver


@pytest.fixture
def saved(tmp_path):
    return golden_run(copy_golden(tmp_path / "results"))


def make_receipt(path, run_id, client, request, verdict):
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+XNo0AAAAASUVORK5CYII="
    )
    package = io.BytesIO()
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("text/review.md", "# Review\n\n![Annotation](media/snapshot.png)\n")
        archive.writestr("text/media/snapshot.png", png)
    payload = {
        "run_id": run_id,
        "request_id": request,
        "verdict": verdict,
        "rationale": "Drift and <contact>\nobserved.",
        "assisting_client": client,
        "review_bundle": base64.b64encode(package.getvalue()).decode(),
    }
    raw = json.dumps(payload).encode()
    path.mkdir()
    (path / "submitted-payload.json").write_bytes(raw)
    (path / "accepted-review.json").write_text(
        json.dumps(
            {
                "format": RECEIPT_FORMAT,
                "repository": REPOSITORY,
                "workflow": INTAKE,
                "workflow_run_id": "42",
                "actor": "aroller",
                "actor_id": "312949",
                "accepted_at": "2026-12-13T10:00:00Z",
                "payload_sha256": sha256(raw).hexdigest(),
            }
        )
    )
    return payload


def _snapshot(path):
    return {f.relative_to(path): f.read_bytes() for f in path.rglob("*") if f.is_file()}


def _result_schema():
    docs = [json.loads(p.read_text()) for p in SCHEMA_ROOT.iterdir() if p.name.endswith(".json")]
    registry = Registry().with_resources(
        (d["$id"], Resource.from_contents(d)) for d in docs if "$id" in d
    )
    schema = next(d for d in docs if d.get("title") == "livingproof-evaluator-result/2.0.0")
    return Draft202012Validator(schema, registry=registry)


def test_offer_is_available_without_any_pending_review(saved, tmp_path):
    result = tmp_path / "composed"
    invocation = CliRunner().invoke(
        evaluator_mcp, ["compose-review-run", "--run", str(saved), "--output", str(result)]
    )
    assert invocation.exit_code == 0, invocation.output
    run = verify_run(result)
    old = verify_run(saved)
    assert run.manifest["evaluators"][:-1] == old.manifest["evaluators"]
    assert run.manifest["evaluators"][-1]["id"] == "ai-agent"
    assert len(entry_points(group="livingproof.evaluator_views", name="ai-agent")) == 1
    assert (result / "evaluators/ai-agent/output/review-instructions-v2.md").is_file()
    assert json.loads((result / "evaluators/ai-agent/output/offer.json").read_text()) == {
        "run_url": None
    }
    _result_schema().validate(json.loads((result / "evaluators/ai-agent/result.json").read_text()))


def test_multiple_reviews_appear_as_separate_nongrading_results(saved, tmp_path):
    original = _snapshot(saved)
    old = verify_run(saved)
    receipt_a = tmp_path / "a"
    first = make_receipt(receipt_a, old.id, "chatgpt", "review-a", "ADVISORY")
    receipt_b = tmp_path / "b"
    make_receipt(receipt_b, old.id, "claude", "review-b", "FAIL")
    result = tmp_path / "composed"
    url = f"https://reports.example/demo/print/{old.id}/"
    compose(saved, result, [receipt_a, receipt_b], public_run_url=url)
    run = verify_run(result)
    assert run.id == old.id
    assert run.manifest["verdict"] == old.manifest["verdict"]
    assert run.manifest["artifacts"][: len(old.artifacts)] == old.manifest["artifacts"]
    assert _snapshot(saved) == original
    for name, data in original.items():
        if name.name != "run.json":
            assert (result / name).read_bytes() == data
    by_name = {}
    for entry in run.manifest["evaluators"][-2:]:
        assert entry["grading"] == "none"
        base = result / "evaluators" / entry["id"]
        document = json.loads((base / "result.json").read_text())
        _result_schema().validate(document)
        by_name[document["descriptor"]["title"]] = (entry, base)
    assert set(by_name) == {"aroller + ChatGPT", "aroller + Claude"}
    entry, path = by_name["aroller + ChatGPT"]
    assert entry["verdict"] == "INCONCLUSIVE"  # Results cannot encode ADVISORY as a verdict.
    stored = json.loads((path / "output/human-review.json").read_text())
    assert stored["review"]["verdict"] == "ADVISORY"
    assert stored["review"]["rationale"] == first["rationale"]
    assert (
        stored["source_run_sha256"]
        == sha256(original[next(f for f in original if f.name == "run.json")]).hexdigest()
    )
    assert by_name["aroller + Claude"][0]["verdict"] == "FAIL"
    for relative, data in decode_bundle(first["review_bundle"]).items():
        assert (path / "output/bundle" / relative).read_bytes() == data


def test_wrong_run_or_duplicate_or_altered_receipt_does_not_write_report(saved, tmp_path):
    out = tmp_path / "output"
    run_id = verify_run(saved).id
    wrong = tmp_path / "wrong"
    make_receipt(wrong, "01b789ab-cdef-7123-b456-0123456789ab", "claude", "same", "FAIL")
    with pytest.raises(ValueError, match="another saved run"):
        compose(saved, out, [wrong])
    right = tmp_path / "right"
    make_receipt(right, run_id, "claude", "same", "FAIL")
    with pytest.raises(ValueError, match="request ID"):
        compose(saved, out, [right, right])
    (right / "submitted-payload.json").write_text("{}")
    with pytest.raises(ValueError, match="checksum"):
        compose(saved, out, [right])
    assert not out.exists()


@pytest.mark.parametrize(
    "url", ["https://abc.test/run/other/", "http://abc.test/", "https://abc.test/private?token=1"]
)
def test_refuses_mismatched_or_unshareable_handoff(saved, tmp_path, url):
    with pytest.raises(ValueError, match="shareable HTTPS"):
        compose(saved, tmp_path / "never", public_run_url=url)
