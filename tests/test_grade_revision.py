# SPDX-License-Identifier: Apache-2.0
"""Review revisions are graded by Verifier's grade-revision (livingproof-verifier#101)."""

import json
import shutil
from hashlib import sha256
from importlib.metadata import version

import pytest
from livingproof_results import Run, copy_golden, golden_run, verify_run
from packaging.version import Version
from test_report_reviews import WORKFLOW_URL, _snapshot, make_receipt
from test_review_history import PUBLIC_ROOT, REPO, _fake_assembler, _FakeStore

from livingproof_evaluator_mcp import report_reviews
from livingproof_evaluator_mcp.report_reviews import OFFER, compose
from livingproof_evaluator_mcp.review_history import prepare_history
from livingproof_evaluator_mcp.review_publication import RECEIVER, SITE
from livingproof_evaluator_mcp.review_report import build


def test_contract_packages_support_participation_and_grade_revision():
    assert Version(version("livingproof-results")) >= Version("4.8.0")
    from livingproof_verifier.update_evaluator import grade_revision

    assert callable(grade_revision)


def keeps_original_evidence(source, candidate) -> bool:
    """Independent oracle: original automated grade, artifacts and evaluator rows intact."""
    manifest, original = candidate.manifest, source.manifest
    return (
        candidate.id == source.id
        and manifest.get("automated_verdict", manifest["verdict"]) == original["verdict"]
        and manifest["artifacts"][: len(original["artifacts"])] == original["artifacts"]
        and manifest["evaluators"][: len(original["evaluators"])] == original["evaluators"]
        and all(
            candidate.path(artifact).read_bytes() == source.path(artifact).read_bytes()
            for artifact in source.artifacts
        )
    )


class ComposeSpy:
    """Record which Verifier successor function composed a revision, and its bundle."""

    def __init__(self, monkeypatch, module):
        self.calls = []
        self.bundles = []
        original = getattr(module, "grade_revision", None)
        if original is None:
            return

        def spy(previous, bundle, output):
            self.calls.append("grade_revision")
            self.bundles.append(json.loads(bundle.read_bytes()))
            return original(previous, bundle, output)

        monkeypatch.setattr(module, "grade_revision", spy)
        legacy = getattr(module, "update_evaluators", None)
        if legacy is not None:

            def legacy_spy(previous, bundle, output):
                self.calls.append("update_evaluators")
                return legacy(previous, bundle, output)

            monkeypatch.setattr(module, "update_evaluators", legacy_spy)


@pytest.fixture
def saved(tmp_path):
    return golden_run(copy_golden(tmp_path / "results"))


def revise(saved, output, receipt, revision, previous=None):
    compose(
        saved,
        output,
        [receipt],
        revision=revision,
        previous_run=previous,
        public_run_url=f"{PUBLIC_ROOT}/run/{verify_run(saved).id}/",
        submission_workflow=WORKFLOW_URL,
    )
    return verify_run(output)


def entries(run):
    return {entry["id"]: entry for entry in run.manifest["evaluators"]}


def reviews(run):
    return [e for e in run.manifest["evaluators"] if e["id"].startswith("human-review-")]


def digest(folder):
    return sha256((folder / "run.json").read_bytes()).hexdigest()


def test_offer_is_instructional_without_a_verdict_in_preview_and_revision(saved, tmp_path):
    preview = tmp_path / "preview"
    compose(saved, preview, submission_workflow=WORKFLOW_URL)
    receipt = tmp_path / "receipt"
    make_receipt(receipt, saved, "dot", "offer-review", "PASS")
    r2 = revise(saved, tmp_path / "r2", receipt, 2)
    for run in (verify_run(preview), r2):
        offer = entries(run)[OFFER]
        assert offer["participation"] == "instructional"
        assert "verdict" not in offer
        assert run.manifest["verdict"] == "PASS"
    assert r2.manifest["automated_verdict"] == "PASS"
    assert r2.artifact("evaluators/ai-agent/output/review-instructions-v3.md").role == (
        "review-instructions"
    )


def test_approved_grading_fail_review_lowers_the_revision_grade(saved, tmp_path, monkeypatch):
    import livingproof_verifier.update_evaluator as successor

    spy = ComposeSpy(monkeypatch, successor)
    original = _snapshot(saved)
    receipt = tmp_path / "receipt"
    make_receipt(receipt, saved, "claude", "grading-fail", "FAIL")
    r2_dir = tmp_path / "r2"
    r2 = revise(saved, r2_dir, receipt, 2)

    assert spy.calls == ["grade_revision"]
    bundle_offer, bundle_review = spy.bundles[0]
    assert bundle_offer["evaluator"]["participation"] == "instructional"
    assert "verdict" not in bundle_offer["evaluator"]
    assert bundle_review["evaluator"]["participation"] == "grading"
    assert (r2.manifest["revision"], r2.manifest["verdict"]) == (2, "FAIL")
    assert r2.manifest["automated_verdict"] == "PASS"
    assert r2.manifest["predecessor_sha256"] == digest(saved)
    (review,) = reviews(r2)
    assert (review["participation"], review["verdict"]) == ("grading", "FAIL")
    assert keeps_original_evidence(verify_run(saved), r2)
    assert _snapshot(saved) == original
    for path, content in original.items():
        if path.name != "run.json":
            assert (r2_dir / path).read_bytes() == content


def test_advisory_review_is_advisory_and_does_not_change_the_grade(saved, tmp_path):
    receipt = tmp_path / "receipt"
    make_receipt(receipt, saved, "chatgpt", "advisory", "ADVISORY")
    r2 = revise(saved, tmp_path / "r2", receipt, 2)
    (review,) = reviews(r2)
    assert review["participation"] == "advisory"
    assert review["verdict"] == "INCONCLUSIVE"
    assert r2.manifest["verdict"] == "PASS"
    assert r2.manifest["automated_verdict"] == "PASS"


def test_preview_with_receipts_records_participation_without_grading(saved, tmp_path):
    receipt = tmp_path / "receipt"
    make_receipt(receipt, saved, "claude", "preview-fail", "FAIL")
    preview = tmp_path / "preview"
    compose(saved, preview, [receipt], submission_workflow=WORKFLOW_URL)
    run = verify_run(preview)
    assert reviews(run)[0]["participation"] == "grading"
    assert "revision" not in run.manifest


def test_chained_revisions_add_the_offer_once_and_chain_predecessors(saved, tmp_path):
    first = tmp_path / "first"
    make_receipt(first, saved, "dot", "chain-advisory", "ADVISORY")
    r2_dir = tmp_path / "r2"
    r2 = revise(saved, r2_dir, first, 2)
    assert r2.manifest["verdict"] == "PASS"
    r2_bytes = _snapshot(r2_dir)

    second = tmp_path / "second"
    make_receipt(second, r2_dir, "claude", "chain-fail", "FAIL")
    r3_dir = tmp_path / "r3"
    r3 = revise(saved, r3_dir, second, 3, previous=r2_dir)

    third = tmp_path / "third"
    make_receipt(third, r3_dir, "chatgpt", "chain-advisory-2", "ADVISORY")
    r4 = revise(saved, tmp_path / "r4", third, 4, previous=r3_dir)

    for run in (r2, r3, r4):
        assert [e["id"] for e in run.manifest["evaluators"]].count(OFFER) == 1
        assert keeps_original_evidence(verify_run(saved), run)
    assert r2.manifest["predecessor_sha256"] == digest(saved)
    assert r3.manifest["predecessor_sha256"] == digest(r2_dir)
    assert r4.manifest["predecessor_sha256"] == digest(r3_dir)
    assert [r.manifest["revision"] for r in (r2, r3, r4)] == [2, 3, 4]
    assert [r.manifest["verdict"] for r in (r2, r3, r4)] == ["PASS", "FAIL", "FAIL"]
    assert {r.manifest["automated_verdict"] for r in (r2, r3, r4)} == {"PASS"}
    assert [e["participation"] for e in reviews(r4)] == ["advisory", "grading", "advisory"]
    assert _snapshot(r2_dir) == r2_bytes


def _legacy_r2(saved, target):
    """Write an r2 the way the previous release did: update-evaluator, INCONCLUSIVE offer."""
    from livingproof_verifier.update_evaluator import update_evaluators

    source = verify_run(saved)
    stage = target.parent / "legacy-bundle"
    files = {
        "evaluators/ai-agent/result.json": b'{"legacy": "offer"}\n',
        "evaluators/ai-agent/output/source-run.json": (saved / "run.json").read_bytes(),
        "evaluators/human-review-legacy/result.json": b'{"legacy": "review"}\n',
        "evaluators/human-review-legacy/output/human-review.json": b'{"review": {}}\n',
    }
    bundle = []
    for evaluator_id, verdict in ((OFFER, "INCONCLUSIVE"), ("human-review-legacy", "FAIL")):
        declared = []
        for name, data in files.items():
            if not name.startswith(f"evaluators/{evaluator_id}/"):
                continue
            path = stage / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            declared.append(
                {
                    "path": name,
                    "role": "evaluator-result"
                    if name.endswith("result.json")
                    else "evaluator-output",
                    "title": name,
                    "description": name,
                }
            )
        bundle.append(
            {
                "evaluator": {
                    "id": evaluator_id,
                    "title": evaluator_id,
                    "version": "2.10.2",
                    "verdict": verdict,
                    "grading": "none",
                },
                "files": declared,
            }
        )
    index = stage / "bundle.json"
    index.write_text(json.dumps(bundle))
    update_evaluators(source.folder, index, target)
    return verify_run(target)


def test_legacy_late_reviews_are_not_promoted_by_a_later_revision(saved, tmp_path):
    legacy_dir = tmp_path / "legacy-r2"
    legacy = _legacy_r2(saved, legacy_dir)
    assert legacy.manifest["revision"] == 2
    assert "participation" not in entries(legacy)["human-review-legacy"]
    legacy_bytes = _snapshot(legacy_dir)

    receipt = tmp_path / "receipt"
    make_receipt(receipt, legacy_dir, "dot", "after-legacy", "ADVISORY")
    r3 = revise(saved, tmp_path / "r3", receipt, 3, previous=legacy_dir)
    stored = entries(r3)
    assert stored["human-review-legacy"] == entries(legacy)["human-review-legacy"]
    assert stored[OFFER] == entries(legacy)[OFFER]
    assert "participation" not in stored["human-review-legacy"]
    # The legacy FAIL review stays non-grading; only the automated PASS counts.
    assert r3.manifest["verdict"] == "PASS"
    assert r3.manifest["automated_verdict"] == "PASS"
    assert r3.manifest["predecessor_sha256"] == digest(legacy_dir)
    assert _snapshot(legacy_dir) == legacy_bytes


def _rewrite(folder, change):
    manifest = json.loads((folder / "run.json").read_bytes())
    change(manifest)
    (folder / "run.json").write_text(json.dumps(manifest, indent=2) + "\n")


def test_integrity_check_allows_a_changed_overall_grade_but_not_changed_originals(saved, tmp_path):
    receipt = tmp_path / "receipt"
    make_receipt(receipt, saved, "claude", "integrity-fail", "FAIL")
    r2_dir = tmp_path / "r2"
    r2 = revise(saved, r2_dir, receipt, 2)
    source = verify_run(saved)
    assert r2.manifest["verdict"] != source.manifest["verdict"]
    assert keeps_original_evidence(source, r2)

    def altered_automated(manifest):
        manifest["automated_verdict"] = "FAIL"

    def altered_original_row(manifest):
        manifest["evaluators"][0]["title"] = "Rewritten"

    def dropped_automated(manifest):
        del manifest["automated_verdict"]

    for number, change in enumerate((altered_automated, altered_original_row, dropped_automated)):
        copy = tmp_path / f"tampered-{number}"
        shutil.copytree(r2_dir, copy)
        _rewrite(copy, change)
        assert not keeps_original_evidence(
            source, Run(copy, json.loads((copy / "run.json").read_bytes()))
        )

    evidence = tmp_path / "tampered-evidence"
    shutil.copytree(r2_dir, evidence)
    artifact = source.artifacts[0]
    (evidence / artifact.path).write_bytes(b"changed")
    assert not keeps_original_evidence(
        source, Run(evidence, json.loads((evidence / "run.json").read_bytes()))
    )


def test_successor_refuses_a_predecessor_whose_automated_verdict_changed(saved, tmp_path):
    receipt = tmp_path / "receipt"
    make_receipt(receipt, saved, "dot", "base", "PASS")
    r2_dir = tmp_path / "r2"
    revise(saved, r2_dir, receipt, 2)
    tampered = tmp_path / "tampered-r2"
    shutil.copytree(r2_dir, tampered)
    _rewrite(tampered, lambda manifest: manifest.update(automated_verdict="FAIL"))
    later = tmp_path / "later"
    make_receipt(later, tampered, "claude", "after-tamper", "PASS")
    with pytest.raises(ValueError, match="does not continue the same verified original run"):
        revise(saved, tmp_path / "r3", later, 3, previous=tampered)
    assert not (tmp_path / "r3").exists()


def _graded_history(saved, tmp_path):
    run_id = verify_run(saved).id
    receipt = tmp_path / "graded"
    make_receipt(receipt, saved, "claude", "history-fail", "FAIL")
    rev2 = tmp_path / "rev2-results"
    revise(saved, rev2 / "runs" / run_id, receipt, 2)
    from livingproof_results import rebuild_index

    rebuild_index(rev2)
    stub = tmp_path / "site-stub"
    stub.mkdir()
    artifacts = [
        {
            "id": 401,
            "name": f"livingproof-results-{run_id}-r2",
            "workflow_run": {"id": 40},
            "expired": False,
        },
        {"id": 402, "name": f"{SITE}{run_id}-r2", "workflow_run": {"id": 40}, "expired": False},
    ]
    return run_id, rev2, _FakeStore(artifacts, {401: rev2, 402: stub}, {40: RECEIVER})


def test_history_overlays_a_graded_revision_and_shows_both_verdicts(saved, tmp_path):
    run_id, _, store = _graded_history(saved, tmp_path)
    output = tmp_path / "history"
    prepare_history(
        saved.parent.parent,
        output,
        repo=REPO,
        public_report_root=PUBLIC_ROOT,
        submission_workflow=WORKFLOW_URL,
        store=store,
        assembler=_fake_assembler,
        verify_view=False,
    )
    rendered = verify_run(output / "runs" / run_id)
    assert (rendered.manifest["revision"], rendered.manifest["verdict"]) == (2, "FAIL")
    page = (output / "run" / run_id / "index.html").read_text(encoding="utf-8")
    assert "Recorded verdict: <strong>FAIL</strong>" in page
    assert "Original automated verdict: <strong>PASS</strong>" in page


def test_history_refuses_a_revision_whose_automated_verdict_changed(saved, tmp_path):
    run_id, rev2, store = _graded_history(saved, tmp_path)
    _rewrite(
        rev2 / "runs" / run_id,
        lambda manifest: manifest.update(automated_verdict="FAIL"),
    )
    with pytest.raises(ValueError, match="original automated verdict or evidence"):
        prepare_history(
            saved.parent.parent,
            tmp_path / "history",
            repo=REPO,
            public_report_root=PUBLIC_ROOT,
            submission_workflow=WORKFLOW_URL,
            store=store,
            assembler=_fake_assembler,
            verify_view=False,
        )


def test_report_build_publishes_the_revision_grade_on_the_run_page(saved, tmp_path):
    run_id = verify_run(saved).id
    receipt = tmp_path / "receipt"
    make_receipt(receipt, saved, "claude", "build-fail", "FAIL")
    results = tmp_path / "results-out"
    site = tmp_path / "site"
    build(
        saved.parent.parent,
        site,
        public_report_root=PUBLIC_ROOT,
        submission_workflow=WORKFLOW_URL,
        receipts=[receipt],
        revision=2,
        results_output=results,
    )
    assert verify_run(results / "runs" / run_id).manifest["verdict"] == "FAIL"
    page = (site / "run" / run_id / "index.html").read_text(encoding="utf-8")
    assert "Recorded verdict: <strong>FAIL</strong>" in page
    assert "Original automated verdict: <strong>PASS</strong>" in page


def test_report_build_refuses_a_changed_automated_verdict(saved, tmp_path, monkeypatch):
    receipt = tmp_path / "receipt"
    make_receipt(receipt, saved, "claude", "build-tamper", "FAIL")
    real = report_reviews.compose

    def tampering(run_folder, output, receipts=(), **kwargs):
        real(run_folder, output, receipts, **kwargs)
        _rewrite(output, lambda manifest: manifest.update(automated_verdict="FAIL"))

    monkeypatch.setattr("livingproof_evaluator_mcp.review_report.compose", tampering)
    with pytest.raises(ValueError, match="original automated verdict or evidence"):
        build(
            saved.parent.parent,
            tmp_path / "site",
            submission_workflow=WORKFLOW_URL,
            receipts=[receipt],
            revision=2,
            results_output=tmp_path / "results-out",
        )
