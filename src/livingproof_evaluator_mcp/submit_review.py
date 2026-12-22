# SPDX-License-Identifier: Apache-2.0
"""Receive a human-authorized review in the repository that owns the results."""

import json
import os
import re
import shutil
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

if __package__:
    from .review_bundle import decode_bundle
else:
    from review_bundle import decode_bundle

WORKFLOW = ".github/workflows/submit-review.yml"
FORMAT = "livingproof-accepted-review/2"
ACCOUNT = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
ID = re.compile(r"[1-9][0-9]*")
DIGEST = re.compile(r"[a-f0-9]{64}")

VERDICTS = frozenset({"PASS", "FAIL", "ADVISORY"})
FIELDS = frozenset({"run_id", "run_sha256", "request_id", "verdict", "rationale"})
BUNDLE_FIELD = "review_bundle"
CLIENT_FIELD = "assisting_client"
CLIENTS = {
    "dot": "Dot",
    "chatgpt": "ChatGPT",
    "claude": "Claude",
    "grok": "Grok",
    "antigravity": "Antigravity Remote",
    "roboto": "Roboto",
}
RUN_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")


def _validate_payload(event):
    """Validate shared review fields after the receiver verifies the caller."""
    inputs = event.get("inputs") if isinstance(event, dict) else None
    if (
        not isinstance(inputs, dict)
        or not FIELDS <= inputs.keys() <= FIELDS | {BUNDLE_FIELD, CLIENT_FIELD, "dry_run"}
        or any(not isinstance(value, str) for value in inputs.values())
    ):
        raise ValueError(
            "Send run_id, run_sha256, request_id, verdict, and rationale, plus optional "
            "assisting_client, review_bundle, and dry_run."
        )
    if not RUN_ID.fullmatch(inputs["run_id"]):
        raise ValueError("Use the lowercase UUIDv7 run ID from the Results manifest.")
    if not REQUEST_ID.fullmatch(inputs["request_id"]):
        raise ValueError("Use a request ID of 1–128 letters, numbers, or . _ : - characters.")
    if inputs["verdict"] not in VERDICTS:
        raise ValueError("Choose PASS, FAIL, or ADVISORY.")
    rationale = inputs["rationale"]
    if not (
        rationale.strip()
        and len(rationale) <= 2000
        and all(character.isprintable() or character in "\r\n\t" for character in rationale)
    ):
        raise ValueError("Provide a nonempty rationale of at most 2,000 characters.")
    if inputs.get(CLIENT_FIELD) not in (None, "", *CLIENTS):
        raise ValueError("Choose a supported assisting client or leave it blank.")
    return {
        key: value for key, value in inputs.items() if key in FIELDS or key == "dry_run" or value
    }


def write_receipt(folder, payload):
    encoded_bundle = payload.get(BUNDLE_FIELD)
    files = decode_bundle(encoded_bundle) if encoded_bundle else {}
    target = folder / "submitted-payload.json"
    bundle_folder = folder / "review-bundle"
    if target.exists() or (files and bundle_folder.exists()):
        raise ValueError("A receipt is already present.")
    if files:
        bundle_folder.mkdir()
    try:
        for relative, content in files.items():
            path = bundle_folder / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        with target.open("x", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=True, indent=2)
            handle.write("\n")
    except OSError:
        if files:
            shutil.rmtree(bundle_folder)
        raise


def validated_review(event, *, allow_dry_run=False):
    payload = _validate_payload(event)
    mode = payload.get("dry_run", "false")
    if mode not in {"true", "false"} or (mode == "true" and not allow_dry_run):
        raise ValueError("Use true or false for dry_run; dry runs are not accepted reviews.")
    if not DIGEST.fullmatch(payload["run_sha256"]):
        raise ValueError("Use the lowercase SHA-256 of the exact saved run.json bytes.")
    return payload


def receive(context, event, folder):
    repo = context.get("GITHUB_REPOSITORY", "")
    workflow_run_id = context.get("GITHUB_RUN_ID", "")
    actor = context.get("GITHUB_ACTOR", "")
    actor_id = context.get("GITHUB_ACTOR_ID", "")
    if (
        context.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
        or context.get("GITHUB_RUN_ATTEMPT") != "1"
        or context.get("GITHUB_REF") != "refs/heads/main"
        or context.get("GITHUB_WORKFLOW_REF") != f"{repo}/{WORKFLOW}@refs/heads/main"
        or not ID.fullmatch(workflow_run_id)
    ):
        raise ValueError("Use the first dispatch attempt of submit-review.yml on main.")
    if (
        not ID.fullmatch(actor_id)
        or not ACCOUNT.fullmatch(actor)
        or actor != context.get("GITHUB_TRIGGERING_ACTOR")
    ):
        raise ValueError("GitHub must identify the human account that dispatched this review.")

    payload = validated_review(event, allow_dry_run=True)
    if payload.get("dry_run") == "true":
        if payload.get(BUNDLE_FIELD):
            decode_bundle(payload[BUNDLE_FIELD])
        return False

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
    return True


def main():
    try:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
        accepted = receive(os.environ, event, Path(os.environ["RUNNER_TEMP"]))
    except (KeyError, OSError, ValueError) as exc:
        raise SystemExit(f"Review submission rejected: {exc}") from exc
    if output := os.environ.get("GITHUB_OUTPUT"):
        with open(output, "a", encoding="utf-8") as handle:
            handle.write(f"accepted={'true' if accepted else 'false'}\n")
    if accepted:
        print("Recorded the review submission. The saved run was not changed.")
    else:
        print("Dry run passed authorization and payload validation. No review was recorded.")


if __name__ == "__main__":
    main()
