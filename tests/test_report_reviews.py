# SPDX-License-Identifier: Apache-2.0
import base64
import io
import json
import zipfile
from hashlib import sha256
from importlib.metadata import entry_points
from pathlib import Path

import pytest
from click.testing import CliRunner
from jsonschema import Draft202012Validator
from livingproof_evaluator_schema import SCHEMA_ROOT
from livingproof_results import copy_golden, golden_run, verify_run
from referencing import Registry, Resource

from livingproof_evaluator_mcp import submit_review
from livingproof_evaluator_mcp.cli import evaluator_mcp
from livingproof_evaluator_mcp.report_reviews import _evaluator_version, compose
from livingproof_evaluator_mcp.review_bundle import decode_bundle
from livingproof_evaluator_mcp.submit_review import FORMAT, WORKFLOW

REPOSITORY = "Example/robot-reports"
WORKFLOW_URL = f"https://github.com/{REPOSITORY}/actions/workflows/submit-review.yml"


@pytest.mark.parametrize(
    ("package_version", "semver"),
    [("0.1.dev1", "0.1.0-dev.1"), ("1.6.1.dev1", "1.6.1-dev.1"), ("1.6.1", "1.6.1")],
)
def test_evaluator_version_normalizes_hatch_development_builds(package_version, semver):
    assert _evaluator_version(package_version) == semver


@pytest.fixture
def saved(tmp_path):
    return golden_run(copy_golden(tmp_path / "results"))


def make_receipt(path, saved, client, request, verdict, *, run_id=None):
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+XNo0AAAAASUVORK5CYII="
    )
    package = io.BytesIO()
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("text/review.md", "# Review\n\n![Annotation](media/snapshot.png)\n")
        archive.writestr("text/media/snapshot.png", png)
    payload = {
        "run_id": run_id or verify_run(saved).id,
        "run_sha256": sha256((saved / "run.json").read_bytes()).hexdigest(),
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
                "format": FORMAT,
                "repository": REPOSITORY,
                "workflow": WORKFLOW,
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
    guide = run.artifact("evaluators/ai-agent/output/review-instructions-v3.md")
    assert guide.role == "review-instructions"
    assert {a.path for a in run.artifacts if a.role == "review-instructions"} == {
        "evaluators/ai-agent/output/review-instructions-v3.md"
    }
    assert guide.producer == "ai-agent"
    assert guide.title == "Review instructions"
    assert guide.description == "How to review this run and approve an exact submission."
    assert guide.size_bytes == len(run.path(guide).read_bytes())
    assert run.manifest["evaluators"][-1]["title"] == "AI Agent"
    assert json.loads((result / "evaluators/ai-agent/output/offer.json").read_text()) == {
        "run_url": None
    }
    offer_result = json.loads((result / "evaluators/ai-agent/result.json").read_text())
    _result_schema().validate(offer_result)
    details = offer_result["descriptor"]["details_copy"]
    assert details.startswith("Required before submitting: read review-instructions-v3.md")
    assert "inspect the MCAP directly" in details
    assert "exact review to the user for explicit approval" in details
    assert offer_result["descriptor"]["facts"][0]["label"] == "Review guide"


def test_multiple_reviews_appear_as_separate_nongrading_results(saved, tmp_path):
    original = _snapshot(saved)
    old = verify_run(saved)
    receipt_a = tmp_path / "a"
    first = make_receipt(receipt_a, saved, "chatgpt", "review-a", "ADVISORY")
    receipt_b = tmp_path / "b"
    make_receipt(receipt_b, saved, "claude", "review-b", "FAIL")
    result = tmp_path / "composed"
    url = f"https://reports.example/demo/print/{old.id}/"
    compose(
        saved, result, [receipt_a, receipt_b], public_run_url=url, submission_workflow=WORKFLOW_URL
    )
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


@pytest.mark.parametrize(
    ("client", "label"),
    [("roboto", "Roboto"), ("New Robotics_AI 2.0", "New Robotics_AI 2.0")],
)
def test_reported_client_keeps_github_submitter_and_original_grade(saved, tmp_path, client, label):
    source = verify_run(saved)
    source_snapshot = _snapshot(saved)
    actor = "keel-agent-lpl"
    receipt = tmp_path / "receipt"
    receipt.mkdir()
    payload = {
        "run_id": source.id,
        "run_sha256": sha256((saved / "run.json").read_bytes()).hexdigest(),
        "request_id": "roboto-practice-advisory",
        "verdict": "ADVISORY",
        "rationale": "Practice advisory only; no robot grade.",
        "assisting_client": client,
        "dry_run": "false",
    }
    context = {
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REPOSITORY": REPOSITORY,
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_RUN_ID": "42",
        "GITHUB_WORKFLOW_REF": f"{REPOSITORY}/{WORKFLOW}@refs/heads/main",
        "GITHUB_ACTOR": actor,
        "GITHUB_ACTOR_ID": "12345",
        "GITHUB_TRIGGERING_ACTOR": actor,
    }
    assert submit_review.receive(context, {"inputs": payload}, receipt)
    out = tmp_path / "composed"
    compose(saved, out, [receipt], submission_workflow=WORKFLOW_URL)
    run = verify_run(out)
    assert run.id == source.id
    assert run.manifest["verdict"] == source.manifest["verdict"]
    entry = run.manifest["evaluators"][-1]
    assert entry["grading"] == "none"
    result = json.loads((out / "evaluators" / entry["id"] / "result.json").read_text())
    assert result["descriptor"]["title"] == f"keel-agent-lpl + {label}"
    assert _snapshot(saved) == source_snapshot


def test_wrong_run_or_duplicate_or_altered_receipt_does_not_write_report(saved, tmp_path):
    out = tmp_path / "output"
    wrong = tmp_path / "wrong"
    make_receipt(
        wrong, saved, "claude", "same", "FAIL", run_id="01b789ab-cdef-7123-b456-0123456789ab"
    )
    with pytest.raises(ValueError, match="another saved run"):
        compose(saved, out, [wrong], submission_workflow=WORKFLOW_URL)
    right = tmp_path / "right"
    make_receipt(right, saved, "claude", "same", "FAIL")
    with pytest.raises(ValueError, match="request ID"):
        compose(saved, out, [right, right], submission_workflow=WORKFLOW_URL)
    (right / "submitted-payload.json").write_text("{}")
    with pytest.raises(ValueError, match="checksum"):
        compose(saved, out, [right], submission_workflow=WORKFLOW_URL)
    assert not out.exists()


@pytest.mark.parametrize("kind", ["run", "print"])
def test_accepts_relative_run_or_print_url(saved, tmp_path, kind):
    old = verify_run(saved)
    out = tmp_path / f"relative-{kind}"
    relative = f"{kind}/{old.id}/"
    compose(saved, out, public_run_url=relative, submission_workflow=WORKFLOW_URL)
    assert json.loads((out / "evaluators/ai-agent/output/offer.json").read_text()) == {
        "run_url": relative
    }


@pytest.mark.parametrize(
    "url",
    [
        "https://abc.test/run/other/",
        "http://abc.test/",
        "https://abc.test/private?token=1",
        "run/other/",
        "../run/01a27775-6e83-7439-85ef-38b866ac833a/",
        "/run/01a27775-6e83-7439-85ef-38b866ac833a/",
        "//evil.test/run/01a27775-6e83-7439-85ef-38b866ac833a/",
        "run/01a27775-6e83-7439-85ef-38b866ac833a/?token=1",
        "run/01a27775-6e83-7439-85ef-38b866ac833a/#frag",
    ],
)
def test_refuses_mismatched_or_unshareable_handoff(saved, tmp_path, url):
    with pytest.raises(ValueError, match="shareable HTTPS"):
        compose(saved, tmp_path / "never", public_run_url=url)


def test_guide_uses_only_the_workflow_configured_by_report_owner(saved, tmp_path):
    expected = "https://github.com/Example/robot-reports/actions/workflows/submit-review.yml"
    for n, candidate in enumerate(
        [
            expected.replace("github.com", "github.com.evil.invalid"),
            expected.replace("submit-", "practice-"),
            expected + "?ref=some-branch",
        ]
    ):
        out = tmp_path / str(n)
        with pytest.raises(ValueError, match="report owner's submit-review"):
            compose(saved, out, submission_workflow=candidate)
        assert not out.exists()
    out = tmp_path / "configured"
    compose(saved, out, submission_workflow=expected)
    guide = (out / "evaluators/ai-agent/output/review-instructions-v3.md").read_text()
    assert expected in guide
    assert "practice-review" not in guide
    assert "personal test plugin" not in guide
    assert "run_sha256" in guide and "source-run.json" in guide
    assert "Approve and send this draft" in guide
    for requirement in (
        "Borrowed",
        "MCAP",
        "auth_callback",
        "api.githubcopilot.com/mcp/x/actions",
        "actions_run_trigger",
        "What will be sent",
        "Improve the draft",
        "dry_run",
        "unique receipt",
    ):
        assert requirement in guide
    assert "449249770" not in guide
    assert "01a26a00-0000-7000-8000-000000000007" not in guide
    draft = tmp_path / "draft-only"
    compose(saved, draft)
    guide = (draft / "evaluators/ai-agent/output/review-instructions-v3.md").read_text()
    assert "Prepare a draft only" in guide
    assert expected not in guide


def test_real_receipt_binds_review_to_workflow_and_manifest(saved, tmp_path):
    from livingproof_evaluator_mcp.submit_review import WORKFLOW, receive

    repo = "Example/robot-reports"
    workflow_url = f"https://github.com/{repo}/actions/workflows/submit-review.yml"
    context = {
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REPOSITORY": repo,
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_RUN_ID": "42",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_WORKFLOW_REF": f"{repo}/{WORKFLOW}@refs/heads/main",
        "GITHUB_ACTOR": "reviewer",
        "GITHUB_TRIGGERING_ACTOR": "reviewer",
        "GITHUB_ACTOR_ID": "123",
    }
    review = {
        "run_id": verify_run(saved).id,
        "run_sha256": sha256((saved / "run.json").read_bytes()).hexdigest(),
        "request_id": "review-a",
        "verdict": "ADVISORY",
        "rationale": "Evidence supports an advisory.",
        "assisting_client": "chatgpt",
    }
    receipts = tmp_path / "receipt"
    receipts.mkdir()

    for overrides in (
        {"GITHUB_ACTOR_ID": "not-a-github-id"},
        {"GITHUB_TRIGGERING_ACTOR": "other"},
        {"GITHUB_RUN_ATTEMPT": "2"},
        {"GITHUB_REF": "refs/heads/preview"},
        {"GITHUB_WORKFLOW_REF": f"{repo}/.github/workflows/practice-review.yml@refs/heads/main"},
    ):
        with pytest.raises(ValueError):
            receive(context | overrides, {"inputs": review}, receipts)
        assert not list(receipts.iterdir())

    wrong_bytes = tmp_path / "wrong-bytes"
    wrong_bytes.mkdir()
    receive(context, {"inputs": review | {"run_sha256": "0" * 64}}, wrong_bytes)
    with pytest.raises(ValueError, match="reviewed run.json bytes"):
        compose(saved, tmp_path / "wrong-output", [wrong_bytes], submission_workflow=workflow_url)

    receive(context, {"inputs": review}, receipts)
    with pytest.raises(ValueError, match="configured submission workflow"):
        compose(
            saved,
            tmp_path / "wrong-repo",
            [receipts],
            submission_workflow=workflow_url.replace("Example/", "Other/"),
        )
    out = tmp_path / "verified"
    compose(saved, out, [receipts], submission_workflow=workflow_url)
    composed = verify_run(out)
    assert composed.manifest["verdict"] == verify_run(saved).manifest["verdict"]
    result = json.loads(
        (out / "evaluators" / composed.manifest["evaluators"][-1]["id"] / "result.json").read_text()
    )
    assert result["descriptor"]["title"] == "reviewer + ChatGPT"


@pytest.mark.parametrize("use_published_manifest", [False, True])
def test_successor_preserves_prior_bytes_after_publisher_upgrade(
    saved, tmp_path, monkeypatch, use_published_manifest
):
    original = _snapshot(saved)
    base_verdict = verify_run(saved).manifest["verdict"]
    first = tmp_path / "first"
    second = tmp_path / "second"
    make_receipt(first, saved, "dot", "first-review", "PASS")
    r2 = tmp_path / "r2"
    r3 = tmp_path / "r3"
    compose(saved, r2, [first], revision=2, submission_workflow=WORKFLOW_URL)
    prior = _snapshot(r2)
    assert (
        verify_run(r2).artifact("evaluators/ai-agent/output/review-instructions-v3.md").role
        == "review-instructions"
    )
    reviewed = r2 if use_published_manifest else saved
    make_receipt(second, reviewed, "claude", "second-review", "ADVISORY")
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    (unrelated / "run.json").write_bytes((r2 / "run.json").read_bytes() + b" ")
    bad = tmp_path / "bad"
    make_receipt(
        bad, unrelated, "claude", "wrong-manifest", "ADVISORY", run_id=verify_run(saved).id
    )
    with pytest.raises(ValueError, match="does not match the reviewed run.json"):
        compose(saved, r3, [bad], revision=3, previous_run=r2, submission_workflow=WORKFLOW_URL)
    assert not r3.exists()
    monkeypatch.setattr("livingproof_evaluator_mcp.report_reviews.version", lambda _: "99.0.0")
    compose(saved, r3, [second], revision=3, previous_run=r2, submission_workflow=WORKFLOW_URL)

    successor = verify_run(r3)
    assert (
        successor.artifact("evaluators/ai-agent/output/review-instructions-v3.md").role
        == "review-instructions"
    )
    assert successor.manifest["revision"] == 3
    assert successor.manifest["verdict"] == base_verdict
    assert successor.id == verify_run(saved).id
    assert [record["title"] for record in successor.manifest["evaluators"][-2:]] == [
        "aroller + Dot",
        "aroller + Claude",
    ]
    assert successor.manifest["evaluators"][-1]["version"] == "99.0.0"
    assert _snapshot(saved) == original
    assert _snapshot(r2) == prior
    for path, content in prior.items():
        if path.name != "run.json":
            assert (r3 / path).read_bytes() == content

    result_folder = r3 / "evaluators" / successor.manifest["evaluators"][-1]["id"]
    result = json.loads((result_folder / "result.json").read_bytes())
    receipt = json.loads((result_folder / "output" / "human-review.json").read_bytes())
    reviewed_bytes = (reviewed / "run.json").read_bytes()
    assert receipt["review"]["run_sha256"] == sha256(reviewed_bytes).hexdigest()
    reviewed_path = result_folder / "output" / "reviewed-run.json"
    if use_published_manifest:
        assert reviewed_path.read_bytes() == reviewed_bytes
        assert result["inputs"][-1]["sha256"] == sha256(reviewed_bytes).hexdigest()
        assert result["inputs"][-1]["role"] == "reviewed-run"
    else:
        assert not reviewed_path.exists()


def test_dispatch_inputs_expose_review_prerequisites():
    workflow = Path(__file__).resolve().parents[1] / ".github/workflows/submit-review.yml"
    inputs = (
        workflow.read_text(encoding="utf-8")
        .split("    inputs:", 1)[1]
        .split("\npermissions:", 1)[0]
    )
    verdict = inputs.split("      verdict:", 1)[1].split("      rationale:", 1)[0]
    rationale = inputs.split("      rationale:", 1)[1].split("      assisting_client:", 1)[0]
    assert "review-instructions-v3.md" in verdict
    assert "decode MCAP when required" in verdict
    assert "exact review payload and mode" in rationale
    assert "approval before dispatching" in rationale


def test_review_guide_matches_receipt_artifacts_and_retention():
    root = Path(__file__).resolve().parents[1]
    guide = (root / "src/livingproof_evaluator_mcp/review-instructions-v3.md").read_text(
        encoding="utf-8"
    )
    intake = (root / ".github/actions/human-evaluation-intake/action.yml").read_text(
        encoding="utf-8"
    )
    workflow = (root / ".github/workflows/submit-review.yml").read_text(encoding="utf-8")

    def step_block(text: str, name: str) -> str:
        marker = f"      - name: {name}\n"
        _, rest = text.split(marker, 1)
        return rest.split("\n      - name:", 1)[0].split("\n    - name:", 1)[0]

    def intake_step_block(text: str, name: str) -> str:
        marker = f"    - name: {name}\n"
        _, rest = text.split(marker, 1)
        return rest.split("\n    - name:", 1)[0]

    accepted_step = intake_step_block(
        intake, "Retain the accepted review receipt in this repository"
    )
    assert "if: steps.receive.outputs.accepted == 'true'" in accepted_step
    assert "name: accepted-review-${{ github.run_id }}" in accepted_step
    assert "submitted-payload.json" in accepted_step
    assert "accepted-review.json" in accepted_step
    assert "review-bundle/" in accepted_step
    assert "retention-days: 90" in accepted_step

    mock_step = step_block(workflow, "Hand the mock review to Verify and report")
    assert "if: steps.route.outputs.mock == 'true'" in mock_step
    assert "name: mock-review-handoff-${{ github.run_id }}" in mock_step
    assert "submitted-payload.json" in mock_step
    assert "accepted-review.json" in mock_step
    assert "review-bundle/" not in mock_step
    assert "retention-days: 14" in mock_step

    legacy_step = step_block(workflow, "Retain the legacy submitted payload")
    assert "if: ${{ !inputs.dry_run && steps.route.outputs.mock != 'true' }}" in legacy_step
    assert "name: submitted-payload-${{ github.run_id }}" in legacy_step
    assert "submitted-payload.json" in legacy_step
    assert "accepted-review.json" in legacy_step
    assert "review-bundle/" in legacy_step
    assert "retention-days: 14" in legacy_step

    normalized = " ".join(guide.split())
    retention_section = normalized.split("## Confirm and submit", 1)[1].split("| Input |", 1)[0]
    assert (
        "`accepted-review-<GitHub Actions run ID>` (requested retention: 90 days)"
        in retention_section
    )
    assert (
        "mock runs also upload `mock-review-handoff-<GitHub Actions run ID>` for 14 days "
        "(containing `submitted-payload.json` and `accepted-review.json`, without extracted "
        "`review-bundle/` files)" in retention_section
    )
    assert (
        "non-mock runs also upload the legacy `submitted-payload-<GitHub Actions run ID>` "
        "artifact for 14 days (including any extracted `review-bundle/` files)" in retention_section
    )

    real_bullet = normalized.split("- **Real submission:**", 1)[1].split("- **Dry run:**", 1)[0]
    assert "`accepted-review-<GitHub Actions run ID>`" in real_bullet
    assert (
        "`mock-review-handoff-<GitHub Actions run ID>` (without extracted `review-bundle/` files)"
        in real_bullet
    )
    assert (
        "`submitted-payload-<GitHub Actions run ID>` artifact (including any extracted "
        "`review-bundle/` files)" in real_bullet
    )
    assert "`submitted-payload.json`" in real_bullet
    assert "`accepted-review.json`" in real_bullet
    assert (
        "any files under `review-bundle/` in `accepted-review-<GitHub Actions run ID>`"
        in real_bullet
    )
