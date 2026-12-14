# SPDX-License-Identifier: Apache-2.0
"""Receive a human-authorized review in the repository that owns the results."""

import json
import os
import re
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

if __package__:
    from .practice_intake import validate_payload, write_receipt
else:
    from practice_intake import validate_payload, write_receipt

WORKFLOW = ".github/workflows/submit-review.yml"
FORMAT = "livingproof-accepted-review/2"
ACCOUNT = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
ID = re.compile(r"[1-9][0-9]*")
DIGEST = re.compile(r"[a-f0-9]{64}")


def validated_review(event):
    payload = validate_payload(event, extra_fields={"run_sha256"})
    if not DIGEST.fullmatch(payload["run_sha256"]):
        raise ValueError("Use the lowercase SHA-256 of the exact saved run.json bytes.")
    return payload


def receive(context, event, folder):
    repo = context.get("GITHUB_REPOSITORY", "")
    workflow_run_id = context.get("GITHUB_RUN_ID", "")
    actor = context.get("GITHUB_ACTOR", "")
    actor_id = context.get("GITHUB_ACTOR_ID", "")
    allowed = context.get("LIVINGPROOF_REVIEWER_IDS", "").split()
    if (
        context.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
        or context.get("GITHUB_RUN_ATTEMPT") != "1"
        or context.get("GITHUB_REF") != "refs/heads/main"
        or context.get("GITHUB_WORKFLOW_REF") != f"{repo}/{WORKFLOW}@refs/heads/main"
        or not ID.fullmatch(workflow_run_id)
    ):
        raise ValueError("Use the first dispatch attempt of submit-review.yml on main.")
    if (
        not allowed
        or not all(ID.fullmatch(item) for item in allowed)
        or actor_id not in allowed
        or not ACCOUNT.fullmatch(actor)
        or actor != context.get("GITHUB_TRIGGERING_ACTOR")
    ):
        raise ValueError("The dispatch must come from a configured GitHub reviewer.")

    payload = validated_review(event)
    write_receipt(folder, payload)
    metadata = {
        "format": FORMAT,
        "repository": repo,
        "workflow": WORKFLOW,
        "workflow_run_id": workflow_run_id,
        "actor": actor,
        "actor_id": actor_id,
        "accepted_at": datetime.now(UTC).isoformat(),
        "payload_sha256": sha256((folder / "submitted-payload.json").read_bytes()).hexdigest(),
    }
    with (folder / "accepted-review.json").open("x", encoding="utf-8") as handle:
        json.dump(metadata, handle, indent=2)
        handle.write("\n")


def main():
    try:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
        receive(os.environ, event, Path(os.environ["RUNNER_TEMP"]))
    except (KeyError, OSError, ValueError) as exc:
        raise SystemExit(f"Review submission rejected: {exc}") from exc
    print("Recorded the review submission. The saved run was not changed.")


if __name__ == "__main__":
    main()
