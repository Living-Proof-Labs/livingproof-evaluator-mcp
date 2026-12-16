# SPDX-License-Identifier: Apache-2.0
"""Exercise review revisions in CI only, with no dispatch or report deployment."""

import argparse
from hashlib import sha256
from pathlib import Path

from livingproof_results import rebuild_index, verify_run

from livingproof_evaluator_mcp.review_handoff import compose_mock_revision
from livingproof_evaluator_mcp.submit_review import WORKFLOW, receive

REPOSITORY = "Example/ci-only"
ACTOR = "synthetic-ci-review"
ACTOR_ID = "9999999"


def sample(folder, manifest, number, *, digest=None):
    folder.mkdir()
    payload = {
        "run_id": verify_run(manifest).id,
        "run_sha256": digest or sha256((manifest / "run.json").read_bytes()).hexdigest(),
        "request_id": f"ci-mock-review-{number}",
        "verdict": "ADVISORY",
        "rationale": "Synthetic CI exercise. This does not grade a robot.",
    }
    actor = {"id": int(ACTOR_ID), "login": ACTOR}
    context = {
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REPOSITORY": REPOSITORY,
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_RUN_ID": str(number),
        "GITHUB_WORKFLOW_REF": f"{REPOSITORY}/{WORKFLOW}@refs/heads/main",
        "GITHUB_ACTOR": ACTOR,
        "GITHUB_ACTOR_ID": ACTOR_ID,
        "GITHUB_TRIGGERING_ACTOR": ACTOR,
    }
    assert receive(context, {"inputs": payload}, folder)
    return folder, {"id": number, "actor": actor}


def prove(original, output):
    baseline = verify_run(original)
    assert baseline.manifest.get("revision", 1) == 1
    assert baseline.manifest["verdict"] == "PASS"
    run_id = baseline.id
    original_bytes = (original / "run.json").read_bytes()
    output.mkdir()
    r2 = output / "middle" / run_id
    final = output / "results" / "runs" / run_id
    absent = output / "no-successor"
    first = sample(output / "receipt-1", original, 1)
    second = sample(output / "receipt-2", original, 2)
    wrong = sample(output / "receipt-wrong", original, 3, digest="0" * 64)

    def apply(current, target, sample_receipt):
        receipt, receiver = sample_receipt
        return compose_mock_revision(
            original, current, target, receipt, receiver=receiver, repository=REPOSITORY
        )

    assert apply(original, r2, first) == 2
    assert apply(r2, final, second) == 3
    assert apply(final, absent, first) is None
    assert not absent.exists()
    try:
        apply(final, absent, wrong)
    except ValueError as exc:
        assert "reviewed run.json bytes" in str(exc), exc
    else:
        raise AssertionError("Accepted a mismatched review digest.")
    assert not absent.exists()

    updated = verify_run(final)
    assert updated.id == run_id
    assert updated.manifest["revision"] == 3
    assert updated.manifest["verdict"] == baseline.manifest["verdict"]
    assert (
        updated.manifest["evaluators"][: len(baseline.manifest["evaluators"])]
        == (baseline.manifest["evaluators"])
    )
    reviewers = [
        row for row in updated.manifest["evaluators"] if row["id"].startswith("human-review-")
    ]
    assert len(reviewers) == 2 and all(row["grading"] == "none" for row in reviewers)
    for artifact in baseline.artifacts:
        assert updated.path(artifact).read_bytes() == baseline.path(artifact).read_bytes()
    assert (original / "run.json").read_bytes() == original_bytes
    rebuild_index(output / "results")
    print(f"Mock {run_id}: r1 -> r2 -> r3; replay and bad digest produced no successor.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--original", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    prove(args.original, args.output)
