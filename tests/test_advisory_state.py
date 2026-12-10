# SPDX-License-Identifier: Apache-2.0
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest

from livingproof_evaluator_mcp.advisory_state import Callback, Receipt, Request, accept, judgment

NOW = datetime(2026, 12, 10, 10, tzinfo=UTC)
DEADLINE = NOW + timedelta(minutes=1)
REQUEST_ID = UUID("00000000-0000-4000-8000-000000000001")
OTHER_ID = UUID("00000000-0000-4000-8000-000000000002")


def digest(payload):
    return sha256(payload).hexdigest()


def fake_callback(request, result=b"synthetic observation"):
    return Callback(request.run_id, request.request_id, request.run_sha256, digest(result))


@pytest.mark.parametrize("verdict", ["PASS", "FAIL", "INCONCLUSIVE"])
def test_advisory_does_not_change_verdict_or_write_original(tmp_path, verdict):
    run = tmp_path / "run.json"
    evidence = tmp_path / "observation.txt"
    disk = {run: b'{"id":"synthetic-run"}', evidence: b"synthetic evidence"}
    for path, data in disk.items():
        path.write_bytes(data)
    request = Request("synthetic-run", REQUEST_ID, digest(run.read_bytes()), verdict, NOW, DEADLINE)
    waiting = judgment(request, NOW)
    assert (waiting.status, waiting.verdict) == ("pending", verdict)
    receipt = accept(request, fake_callback(request), NOW)
    final = judgment(request, DEADLINE, receipt=receipt)
    assert (final.status, final.verdict) == ("complete", verdict)
    assert {path: path.read_bytes() for path in tmp_path.iterdir()} == disk


@pytest.fixture
def request_record():
    return Request("synthetic-run", REQUEST_ID, digest(b"run"), "PASS", NOW, DEADLINE)


def test_identical_replay_is_noop_even_after_deadline_and_conflict_is_rejected(request_record):
    callback = fake_callback(request_record)
    receipt = accept(request_record, callback, NOW)
    assert accept(request_record, callback, DEADLINE, existing=receipt) is receipt
    with pytest.raises(ValueError, match="already accepted"):
        accept(request_record, fake_callback(request_record, b"new"), NOW, existing=receipt)


@pytest.mark.parametrize(
    ("field", "value"),
    [("run_id", "another-run"), ("request_id", OTHER_ID), ("run_sha256", "a" * 64)],
)
def test_rejects_wrong_correlation(request_record, field, value):
    callback = replace(fake_callback(request_record), **{field: value})
    with pytest.raises(ValueError, match="different run"):
        accept(request_record, callback, NOW)


def test_deadline_finalizes_without_fabricating_a_result(request_record):
    report = judgment(request_record, DEADLINE)
    assert (report.status, report.verdict) == ("timed_out", "PASS")
    with pytest.raises(ValueError, match="deadline has passed"):
        accept(request_record, fake_callback(request_record), DEADLINE)


def test_rejects_invalid_clock_or_untrusted_restored_receipt(request_record):
    callback = fake_callback(request_record)
    with pytest.raises(ValueError, match="timezone-aware"):
        judgment(request_record, NOW.replace(tzinfo=None))
    with pytest.raises(ValueError, match="precedes"):
        accept(request_record, callback, NOW - timedelta(seconds=1))
    with pytest.raises(ValueError, match="outside the accepted window"):
        judgment(request_record, DEADLINE, receipt=Receipt(callback, DEADLINE))


def test_rejects_noncanonical_result_digest(request_record):
    callback = replace(fake_callback(request_record), result_sha256="F" * 64)
    with pytest.raises(ValueError, match="SHA-256"):
        accept(request_record, callback, NOW)


def test_deadline_and_receipt_use_instants_across_daylight_saving_fold():
    tz = ZoneInfo("America/New_York")
    opened = datetime(2026, 11, 1, 1, 50, tzinfo=tz, fold=0)
    before_deadline = datetime(2026, 11, 1, 1, 0, tzinfo=tz, fold=1)
    deadline = datetime(2026, 11, 1, 1, 10, tzinfo=tz, fold=1)
    request = Request("synthetic-run", REQUEST_ID, digest(b"run"), "PASS", opened, deadline)
    assert judgment(request, before_deadline).status == "pending"
    assert judgment(request, deadline).status == "timed_out"
    receipt = accept(request, fake_callback(request), before_deadline)
    assert receipt.received_at == before_deadline.astimezone(UTC)
    assert judgment(request, deadline, receipt=receipt).status == "complete"
    with pytest.raises(ValueError, match="deadline has passed"):
        accept(request, fake_callback(request), deadline)


def test_rejects_non_results_verdict(request_record):
    with pytest.raises(ValueError, match="original Results verdict"):
        replace(request_record, verdict="PENDING")
