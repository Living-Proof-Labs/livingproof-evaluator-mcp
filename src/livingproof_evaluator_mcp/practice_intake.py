# SPDX-License-Identifier: Apache-2.0
"""Record a human-directed evaluation of the one public practice fixture."""

import json
import os
import re
from pathlib import Path

REPOSITORY = "Living-Proof-Labs/livingproof-evaluator-mcp"
REVIEWER = ("aroller", "312949")
FIXTURE_RUN = "01a262d6-8ef7-7460-90a3-986c13a3f1a0"
FIXTURE = {
    "kind": "mock",
    "github_run_id": 48694852962,
    "github_run_attempt": 1,
    "github_artifact_id": 16478304201,
    "sha256": "46fd11674842b283135120567ab3c4df8fe1d75393d3d236fd36a2520bb259cf",
}
REQUESTS = frozenset({"practice-01", "practice-02", "practice-03"})
VERDICTS = frozenset({"PASS", "FAIL", "ADVISORY"})
FIELDS = frozenset({"run_id", "request_id", "verdict", "rationale"})


def validate(context, event):
    """Use runner provenance for identity; never accept it from dispatch inputs."""
    if (
        context.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
        or context.get("GITHUB_REPOSITORY") != REPOSITORY
        or context.get("GITHUB_REF") != "refs/heads/main"
        or context.get("GITHUB_RUN_ATTEMPT") != "1"
    ):
        raise ValueError("Dispatch the practice workflow on main; do not rerun it.")
    actor, actor_id = REVIEWER
    if (
        context.get("GITHUB_ACTOR") != actor
        or context.get("GITHUB_ACTOR_ID") != actor_id
        or context.get("GITHUB_TRIGGERING_ACTOR") != actor
    ):
        raise ValueError("This practice workflow accepts only the designated GitHub reviewer.")
    workflow_run_id = context.get("GITHUB_RUN_ID", "")
    commit = context.get("GITHUB_SHA", "")
    if not re.fullmatch(r"[1-9][0-9]*", workflow_run_id) or not re.fullmatch(
        r"[a-f0-9]{40}", commit
    ):
        raise ValueError("GitHub workflow run provenance is missing or malformed.")

    inputs = event.get("inputs") if isinstance(event, dict) else None
    if (
        not isinstance(inputs, dict)
        or inputs.keys() != FIELDS
        or any(not isinstance(value, str) for value in inputs.values())
    ):
        raise ValueError("Send run_id, request_id, verdict, and rationale as strings.")
    if inputs["run_id"] != FIXTURE_RUN or inputs["request_id"] not in REQUESTS:
        raise ValueError("Use the documented practice run ID and one practice request ID.")
    if inputs["verdict"] not in VERDICTS:
        raise ValueError("Choose PASS, FAIL, or ADVISORY.")
    rationale = inputs["rationale"].strip()
    if not (1 <= len(rationale) <= 300 and rationale.isprintable()):
        raise ValueError("Write a public, single-line mock rationale of 1–300 characters.")

    return {
        "format": "livingproof-practice-review/1",
        "run_id": FIXTURE_RUN,
        "request_id": inputs["request_id"],
        "verdict": inputs["verdict"],
        "rationale": rationale,
        "reviewer": {"github_login": actor, "github_actor_id": int(actor_id)},
        "source": {
            "transport": "github-actions/workflow_dispatch",
            "repository": REPOSITORY,
            "workflow_run_id": int(workflow_run_id),
            "workflow_commit": commit,
        },
        "fixture": FIXTURE.copy(),
    }


def main():
    """Validate completely before writing the one fixed artifact file."""
    try:
        source = Path(os.environ["GITHUB_EVENT_PATH"])
        record = validate(os.environ, json.loads(source.read_text(encoding="utf-8")))
        target = Path(os.environ["RUNNER_TEMP"]) / "livingproof-practice-review.json"
        with target.open("x", encoding="utf-8") as handle:
            json.dump(record, handle, ensure_ascii=True, indent=2)
            handle.write("\n")
    except (KeyError, OSError, ValueError) as exc:
        raise SystemExit(f"Practice review not saved: {exc}") from exc
    print("Saved the validated practice review. Original Results were not changed.")


if __name__ == "__main__":
    main()
