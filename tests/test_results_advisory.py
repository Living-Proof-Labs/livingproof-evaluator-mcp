# SPDX-License-Identifier: Apache-2.0
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import UUID

import pytest
from livingproof_results import Run, RunVerificationError, copy_golden, golden_run, verify_run

from livingproof_evaluator_mcp.advisory_state import Callback, accept, judgment
from livingproof_evaluator_mcp.results_advisory import request_from_run

NOW = datetime(2026, 12, 10, 10, tzinfo=UTC)
DEADLINE = NOW + timedelta(minutes=1)
REQUEST_ID = UUID("00000000-0000-4000-8000-000000000001")


@pytest.fixture
def original_run(tmp_path):
    return golden_run(copy_golden(tmp_path / "results"))


def new_request(folder):
    return request_from_run(folder, request_id=REQUEST_ID, opened_at=NOW, deadline=DEADLINE)


def snapshot(folder):
    return {p.relative_to(folder): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def test_installed_results_fixture_passes_through_offline_advisory(original_run):
    before = snapshot(original_run)
    original = verify_run(original_run)
    pending = new_request(original_run)
    assert pending.run_id == original.id
    assert pending.verdict == original.manifest["verdict"]
    assert pending.run_sha256 == sha256((original_run / "run.json").read_bytes()).hexdigest()
    assert judgment(pending, NOW).status == "pending"
    assert judgment(pending, DEADLINE).status == "timed_out"

    # The fake returns a separate result digest and repeats the exact correlation.
    callback = Callback(
        pending.run_id, REQUEST_ID, pending.run_sha256, sha256(b"fake result").hexdigest()
    )
    receipt = accept(pending, callback, NOW)
    assert accept(pending, callback, DEADLINE, existing=receipt) is receipt
    final = judgment(pending, DEADLINE, receipt=receipt)
    assert (final.status, final.verdict) == ("complete", original.manifest["verdict"])
    assert snapshot(original_run) == before


def test_hashes_exact_manifest_bytes_instead_of_reencoding(original_run):
    manifest = original_run / "run.json"
    before = new_request(original_run)
    manifest.write_bytes(manifest.read_bytes() + b" \n")
    after = new_request(original_run)
    assert (after.run_id, after.verdict) == (before.run_id, before.verdict)
    assert after.run_sha256 != before.run_sha256
    assert after.run_sha256 == sha256(manifest.read_bytes()).hexdigest()


def test_refuses_bad_evidence_through_released_results_check(original_run):
    run = verify_run(original_run)
    evidence = run.path(run.artifacts[0])
    evidence.write_bytes(evidence.read_bytes() + b"tampered")
    with pytest.raises(RunVerificationError, match="sha256 mismatch"):
        new_request(original_run)


def test_refuses_symlink_manifest(original_run, tmp_path):
    manifest = original_run / "run.json"
    original = tmp_path / "original-run.json"
    manifest.rename(original)
    manifest.symlink_to(original)
    with pytest.raises(RunVerificationError, match="regular file"):
        new_request(original_run)


def test_refuses_duplicate_manifest_key(original_run):
    manifest = original_run / "run.json"
    original = manifest.read_bytes()
    manifest.write_bytes(original.replace(b"{", b'{"verdict":"FAIL",', 1))
    with pytest.raises(RunVerificationError, match="duplicate object key"):
        new_request(original_run)


def test_refuses_manifest_change_during_results_verification(original_run, monkeypatch):
    verify = Run.verify

    def verify_then_edit(instance):
        verified = verify(instance)
        manifest = original_run / "run.json"
        manifest.write_bytes(manifest.read_bytes() + b" ")
        return verified

    monkeypatch.setattr(Run, "verify", verify_then_edit)
    with pytest.raises(RunVerificationError, match="changed during verification"):
        new_request(original_run)
