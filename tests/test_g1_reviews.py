# SPDX-License-Identifier: Apache-2.0
import pytest

from livingproof_evaluator_mcp.review_publication import (
    ORIGINAL,
    RECEIVER,
    SITE,
    candidates,
    is_replay,
)

RUN = "01a27775-6e83-7439-85ef-38b866ac833a"
OTHER = "01a2777f-10a5-7076-8cc2-b312583f9732"


def artifact(name, run, *, expired=False):
    return {"name": name, "workflow_run": {"id": run}, "expired": expired}


class Store:
    def trusted(self, run, workflow):
        return {11: ORIGINAL, 15: RECEIVER}.get(run) == workflow


def test_only_paired_revisions_from_trusted_workflows_are_candidates():
    assert ORIGINAL == ".github/workflows/verify-and-report.yml"
    assert SITE == "livingproof-report-site-"
    original = artifact(f"livingproof-results-{RUN}-r1", 11)
    successor = artifact(f"livingproof-results-{RUN}-r2", 15)
    site = artifact(f"{SITE}{RUN}-r2", 15)
    inbox = [
        artifact(f"livingproof-results-{OTHER}-r3", 15),
        artifact(f"livingproof-results-{RUN}-r4", 17),
        artifact(f"livingproof-results-{RUN}-r5", 15, expired=True),
        successor,
        original,
        site,
    ]
    assert candidates(Store(), RUN, inbox) == [
        (2, successor, site),
        (1, original, None),
    ]


def test_missing_accepted_report_does_not_silently_fall_back():
    with pytest.raises(ValueError, match="no retained report"):
        candidates(Store(), RUN, [artifact(f"livingproof-results-{RUN}-r2", 15)])


def test_exact_replay_is_noop_but_conflicting_request_is_rejected():
    previous = {"once": ({"rationale": "checked"}, "123")}
    assert is_replay(previous, "once", ({"rationale": "checked"}, "123"))
    assert not is_replay(previous, "new", ({"rationale": "checked"}, "123"))
    with pytest.raises(ValueError, match="different review"):
        is_replay(previous, "once", ({"rationale": "changed"}, "123"))


def test_custom_settings_do_not_accept_default_workflow_or_site_prefix():
    origin = ".github/workflows/qualify.yml"
    prefix = "qualification-report-site-"

    class CustomStore:
        def trusted(self, run, workflow):
            return {11: ORIGINAL, 12: origin, 15: RECEIVER}.get(run) == workflow

    original = artifact(f"livingproof-results-{RUN}-r1", 12)
    wrong = artifact(f"livingproof-results-{RUN}-r1", 11)
    successor = artifact(f"livingproof-results-{RUN}-r2", 15)
    site = artifact(f"{prefix}{RUN}-r2", 15)
    default_site = artifact(f"{SITE}{RUN}-r2", 15)
    assert candidates(
        CustomStore(),
        RUN,
        [original, wrong, successor, site, default_site],
        original_workflow=origin,
        site_prefix=prefix,
    ) == [(1, original, None), (2, successor, site)]
