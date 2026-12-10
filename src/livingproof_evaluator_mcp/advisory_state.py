# SPDX-License-Identifier: Apache-2.0
"""Offline advisory lifecycle; no Verifier protocol, transport, or file writes."""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

Verdict = Literal["PASS", "FAIL", "INCONCLUSIVE"]


def _digest(value: str) -> None:
    if re.fullmatch(r"[a-f0-9]{64}", value) is None:
        raise ValueError("Expected a lowercase SHA-256 digest")


def _aware(value: datetime) -> None:
    if value.utcoffset() is None:
        raise ValueError("Expected a timezone-aware timestamp")


@dataclass(frozen=True)
class Request:
    """Identity of an advisory request against an exact original Results manifest."""

    run_id: str
    request_id: UUID
    run_sha256: str
    verdict: Verdict
    opened_at: datetime
    deadline: datetime

    def __post_init__(self) -> None:
        _digest(self.run_sha256)
        _aware(self.opened_at)
        _aware(self.deadline)
        if self.deadline <= self.opened_at:
            raise ValueError("Deadline must follow request creation")


@dataclass(frozen=True)
class Callback:
    """Identifies a separately validated advisory result, not a new run manifest."""

    run_id: str
    request_id: UUID
    run_sha256: str
    result_sha256: str


@dataclass(frozen=True)
class Receipt:
    callback: Callback
    received_at: datetime


@dataclass(frozen=True)
class Judgment:
    status: Literal["pending", "complete", "timed_out"]
    verdict: Verdict


def _match(request: Request, callback: Callback) -> None:
    if (callback.run_id, callback.request_id, callback.run_sha256) != (
        request.run_id,
        request.request_id,
        request.run_sha256,
    ):
        raise ValueError("Callback is for a different run, request, or manifest")
    _digest(callback.result_sha256)


def _check_time(request: Request, now: datetime) -> None:
    _aware(now)
    if now < request.opened_at:
        raise ValueError("Timestamp precedes request creation")


def _check_receipt(request: Request, receipt: Receipt, now: datetime) -> None:
    _match(request, receipt.callback)
    _check_time(request, receipt.received_at)
    if receipt.received_at >= request.deadline or receipt.received_at > now:
        raise ValueError("Receipt timestamp is outside the accepted window")


def accept(
    request: Request, callback: Callback, now: datetime, *, existing: Receipt | None = None
) -> Receipt:
    """Return a receipt, or the prior receipt for an identical replay.

    The caller authenticates the sender, validates advisory content and safely
    persists side records. It supplies the local receive time, never a time
    claimed by the sender. No grading policy is applied here.
    """
    _check_time(request, now)
    _match(request, callback)
    if existing is not None:
        _check_receipt(request, existing, now)
        if callback != existing.callback:
            raise ValueError("A different response was already accepted")
        return existing
    if now >= request.deadline:
        raise ValueError("Advisory deadline has passed")
    return Receipt(callback, now)


def judgment(request: Request, now: datetime, *, receipt: Receipt | None = None) -> Judgment:
    """Summarize advisory progress without changing the deterministic verdict."""
    _check_time(request, now)
    if receipt is not None:
        _check_receipt(request, receipt, now)
        return Judgment("complete", request.verdict)
    if now >= request.deadline:
        return Judgment("timed_out", request.verdict)
    return Judgment("pending", request.verdict)
