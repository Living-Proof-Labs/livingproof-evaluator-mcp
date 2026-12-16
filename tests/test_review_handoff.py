# SPDX-License-Identifier: Apache-2.0
import json
from hashlib import sha256

import pytest
from livingproof_results import copy_golden, golden_run, verify_run

from livingproof_evaluator_mcp import submit_review
from livingproof_evaluator_mcp.review_handoff import (
    PRODUCER,
    REPORT,
    compose_mock_revision,
    select_handoff,
    snapshot_artifacts,
    validate_handoff_receipt,
)

REPO = "Living-Proof-Labs/livingproof-evaluator-mcp"
REPO_ID = 1102
RECEIVER_ID = 27
RUN = "01a262d6-8ef7-7460-90a3-986c13a3f1a0"
DIGEST = "a" * 64
ACTOR = {"id": 7, "login": "test-reviewer"}


@pytest.fixture
def receiver():
    repository = {"id": REPO_ID, "full_name": REPO}
    return {
        "id": RECEIVER_ID,
        "path": submit_review.WORKFLOW,
        "event": "workflow_dispatch",
        "head_branch": "main",
        "head_sha": "1" * 40,
        "run_attempt": 1,
        "status": "completed",
        "conclusion": "success",
        "repository": repository,
        "head_repository": repository,
        "actor": ACTOR,
        "triggering_actor": ACTOR,
    }


@pytest.fixture
def artifact():
    return {
        "id": 92,
        "name": f"mock-review-handoff-{RECEIVER_ID}",
        "expired": False,
        "workflow_run": {
            "id": RECEIVER_ID,
            "repository_id": REPO_ID,
            "head_repository_id": REPO_ID,
            "head_branch": "main",
            "head_sha": "1" * 40,
        },
    }


def select(receiver, *artifacts):
    return select_handoff(
        receiver, artifacts, run_id=RECEIVER_ID, repository=REPO, repository_id=REPO_ID
    )


def test_select_exact_artifact_and_skip_legacy_only_delivery(receiver, artifact):
    old = artifact | {"name": f"submitted-payload-{RECEIVER_ID}"}
    assert select(receiver, old) is None
    assert select(receiver, old, artifact) == artifact


@pytest.mark.parametrize(
    "override",
    [
        {"status": "in_progress", "conclusion": None},
        {"conclusion": "failure"},
        {"run_attempt": 2},
        {"event": "pull_request"},
        {"head_branch": "pr/preview"},
        {"path": ".github/workflows/other.yml"},
        {"head_repository": {"id": 345, "full_name": "fork/evaluator"}},
        {"triggering_actor": {"id": 9, "login": "someone-else"}},
    ],
)
def test_reject_ineligible_receiver(receiver, artifact, override):
    with pytest.raises(ValueError, match="trusted first attempt"):
        select(receiver | override, artifact)


@pytest.mark.parametrize(
    "override",
    [{"id": 22}, {"head_sha": "2" * 40}, {"head_repository_id": 345}],
)
def test_reject_mismatched_artifact_producer(receiver, artifact, override):
    modified = artifact | {"workflow_run": artifact["workflow_run"] | override}
    with pytest.raises(ValueError, match="does not belong"):
        select(receiver, modified)


def test_reject_ambiguous_or_expired_artifact(receiver, artifact):
    with pytest.raises(ValueError, match="unique"):
        select(receiver, artifact, artifact | {"id": 93})
    with pytest.raises(ValueError, match="does not belong"):
        select(receiver, artifact | {"expired": True})


def test_bind_receipt_to_receiver_actor_uuid_and_manifest_bytes(receiver, tmp_path):
    context = {
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REPOSITORY": REPO,
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_RUN_ID": str(RECEIVER_ID),
        "GITHUB_WORKFLOW_REF": f"{REPO}/{submit_review.WORKFLOW}@refs/heads/main",
        "GITHUB_ACTOR": ACTOR["login"],
        "GITHUB_ACTOR_ID": str(ACTOR["id"]),
        "GITHUB_TRIGGERING_ACTOR": ACTOR["login"],
    }
    payload = {
        "run_id": RUN,
        "run_sha256": DIGEST,
        "request_id": "mock-handoff-check",
        "verdict": "ADVISORY",
        "rationale": "Synthetic routing check only. No robot verdict.",
    }
    assert submit_review.receive(context, {"inputs": payload}, tmp_path)

    def read(*, upstream=receiver, run=RUN, digests=frozenset({DIGEST})):
        return validate_handoff_receipt(
            tmp_path, receiver=upstream, repository=REPO, reviewed_run=run, reviewed_digests=digests
        )

    assert read() == payload
    with pytest.raises(ValueError, match="another saved run"):
        read(run="01a262d6-8ef7-7460-90a3-986c13a3f1a1")
    with pytest.raises(ValueError, match="reviewed run.json"):
        read(digests={"b" * 64})
    with pytest.raises(ValueError, match="identity"):
        read(upstream=receiver | {"id": 28})
    with pytest.raises(ValueError, match="identity"):
        read(upstream=receiver | {"actor": ACTOR | {"id": 8}})
    target = tmp_path / "submitted-payload.json"
    raw = target.read_bytes()
    target.write_bytes(raw + b" ")
    with pytest.raises(ValueError, match="checksum"):
        read()
    target.write_bytes(raw)
    metadata = json.loads((tmp_path / "accepted-review.json").read_bytes())
    assert metadata["payload_sha256"] == sha256(raw).hexdigest()


def test_two_reviews_then_replay_never_rewrite_original(receiver, tmp_path):
    original = golden_run(copy_golden(tmp_path / "original"))
    state = verify_run(original)
    original_bytes = (original / "run.json").read_bytes()

    def receipt(path, request, basis, run_number, rationale="Synthetic mock routing check."):
        path.mkdir()
        review = {
            "run_id": state.id,
            "run_sha256": sha256((basis / "run.json").read_bytes()).hexdigest(),
            "request_id": request,
            "verdict": "ADVISORY",
            "rationale": rationale,
        }
        context = {
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_REPOSITORY": REPO,
            "GITHUB_REF": "refs/heads/main",
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_RUN_ID": str(run_number),
            "GITHUB_WORKFLOW_REF": f"{REPO}/{submit_review.WORKFLOW}@refs/heads/main",
            "GITHUB_ACTOR": ACTOR["login"],
            "GITHUB_ACTOR_ID": str(ACTOR["id"]),
            "GITHUB_TRIGGERING_ACTOR": ACTOR["login"],
        }
        assert submit_review.receive(context, {"inputs": review}, path)
        return path, receiver | {"id": run_number}

    def update(current, output, item):
        path, provenance = item
        return compose_mock_revision(
            original, current, output, path, receiver=provenance, repository=REPO
        )

    one = receipt(tmp_path / "one", "mock-review-one", original, 27)
    two = receipt(tmp_path / "two", "mock-review-two", original, 28)
    r2, r3, absent = (tmp_path / f"r{n}" for n in range(2, 5))
    assert update(original, r2, one) == 2
    assert update(r2, r3, two) == 3
    assert update(r3, absent, one) is None
    assert not absent.exists()
    conflict = receipt(tmp_path / "conflict", "mock-review-one", original, 29, "Different text.")
    with pytest.raises(ValueError, match="different review"):
        update(r3, absent, conflict)
    assert not absent.exists()
    final = verify_run(r3)
    assert (final.id, final.manifest["revision"], final.manifest["verdict"]) == (
        state.id,
        3,
        state.manifest["verdict"],
    )
    assert [
        json.loads((final.folder / artifact.path).read_bytes())["review"]["request_id"]
        for artifact in final.artifacts
        if artifact.path.endswith("/human-review.json")
    ] == sorted(
        ["mock-review-one", "mock-review-two"], key=lambda item: sha256(item.encode()).hexdigest()
    )
    for artifact in state.artifacts:
        assert (r3 / artifact.path).read_bytes() == (original / artifact.path).read_bytes()
    assert (original / "run.json").read_bytes() == original_bytes


def test_snapshot_producer_is_main_and_successful_and_has_one_report(receiver, artifact):
    original = artifact | {"name": f"livingproof-results-{RUN}-r1"}
    successor = original | {
        "id": 93,
        "name": f"livingproof-results-{RUN}-r2",
        "workflow_run": artifact["workflow_run"] | {"id": 28},
    }
    report = successor | {"id": 94, "name": f"{REPORT}{RUN}-r2"}
    original_run = receiver | {"path": PRODUCER, "event": "push"}
    successor_run = receiver | {"id": 28, "path": PRODUCER, "event": "workflow_run"}
    runs = {27: original_run, 28: successor_run}

    def collect(*entries):
        return list(
            snapshot_artifacts(
                entries,
                workflow_runs=runs.__getitem__,
                run_id=RUN,
                repository=REPO,
                repository_id=REPO_ID,
            )
        )

    assert collect(original, successor, report) == [(1, original), (2, successor)]
    with pytest.raises(ValueError, match="no retained report"):
        collect(original, successor)
    runs[28] = successor_run | {"conclusion": None, "status": "in_progress"}
    assert collect(original, successor, report) == [(1, original)]
    runs[27] = original_run | {"event": "pull_request"}
    assert collect(original, successor, report) == []


def test_downloaded_handoff_must_match_provider_digest(tmp_path, monkeypatch):
    import io
    from zipfile import ZipFile

    from livingproof_evaluator_mcp import review_publication

    buffer = io.BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr("submitted-payload.json", "{}")
    blob = buffer.getvalue()

    def fake_download(*_args, stdout, check):
        assert check
        stdout.write(blob)

    monkeypatch.setattr(review_publication.subprocess, "run", fake_download)
    store = review_publication.Store(REPO)
    with pytest.raises(ValueError, match="GitHub digest"):
        store.fetch({"id": 47, "digest": "sha256:" + "0" * 64}, tmp_path / "invalid")
    assert not (tmp_path / "invalid" / "submitted-payload.json").exists()
    store.fetch({"id": 47, "digest": "sha256:" + sha256(blob).hexdigest()}, tmp_path / "good")
    assert (tmp_path / "good" / "submitted-payload.json").read_text() == "{}"
