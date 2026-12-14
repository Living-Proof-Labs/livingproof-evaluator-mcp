# SPDX-License-Identifier: Apache-2.0
"""Retain the submitted fields of an authorized evaluation request."""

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

REPOSITORY = "Living-Proof-Labs/livingproof-evaluator-mcp"
REVIEWER = ("aroller", "312949")
VERDICTS = frozenset({"PASS", "FAIL", "ADVISORY"})
FIELDS = frozenset({"run_id", "request_id", "verdict", "rationale"})
BUNDLE_FIELD = "review_bundle"
CLIENT_FIELD = "assisting_client"
CLIENTS = {
    "chatgpt": "ChatGPT",
    "claude": "Claude",
    "grok": "Grok",
    "antigravity": "Antigravity Remote",
}
RECEIPT_FORMAT = "livingproof-accepted-review/1"
INTAKE = ".github/workflows/practice-review.yml"
# Match the published Living Proof Results v2 run manifest ID.
RUN_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")


def capture_payload(context, event):
    """Check caller and input shape, without judging or resolving the submitted run."""
    if (
        context.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
        or context.get("GITHUB_REPOSITORY") != REPOSITORY
        or context.get("GITHUB_RUN_ATTEMPT") != "1"
    ):
        raise ValueError("Use a first-attempt dispatch in the authorized repository.")
    actor, actor_id = REVIEWER
    if (
        context.get("GITHUB_ACTOR") != actor
        or context.get("GITHUB_ACTOR_ID") != actor_id
        or context.get("GITHUB_TRIGGERING_ACTOR") != actor
    ):
        raise ValueError("This workflow accepts only the designated GitHub reviewer.")

    return validate_payload(event)


def validate_payload(event, *, extra_fields=frozenset()):
    """Validate shared review fields after the receiver verifies the caller."""
    fields = FIELDS | extra_fields
    inputs = event.get("inputs") if isinstance(event, dict) else None
    if (
        not isinstance(inputs, dict)
        or not fields <= inputs.keys() <= fields | {BUNDLE_FIELD, CLIENT_FIELD}
        or any(not isinstance(value, str) for value in inputs.values())
    ):
        raise ValueError(
            "Send run_id, request_id, verdict, rationale, and optional review_bundle and assisting_client as strings."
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
    return {key: value for key, value in inputs.items() if key in fields or value}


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


def main():
    """Write one fixed receipt without printing the payload."""
    try:
        source = Path(os.environ["GITHUB_EVENT_PATH"])
        event = json.loads(source.read_text(encoding="utf-8"))
        payload = capture_payload(os.environ, event)
        folder = Path(os.environ["RUNNER_TEMP"])
        write_receipt(folder, payload)
        run_id = os.environ.get("GITHUB_RUN_ID", "")
        if (
            re.fullmatch(r"[1-9][0-9]*", run_id)
            and os.environ.get("GITHUB_WORKFLOW_REF") == f"{REPOSITORY}/{INTAKE}@refs/heads/main"
        ):
            metadata = {
                "format": RECEIPT_FORMAT,
                "repository": REPOSITORY,
                "workflow": INTAKE,
                "workflow_run_id": run_id,
                "actor": os.environ["GITHUB_ACTOR"],
                "actor_id": os.environ["GITHUB_ACTOR_ID"],
                "accepted_at": datetime.now(UTC).isoformat(),
                "payload_sha256": sha256(
                    (folder / "submitted-payload.json").read_bytes()
                ).hexdigest(),
            }
            with (folder / "accepted-review.json").open("x", encoding="utf-8") as handle:
                json.dump(metadata, handle, indent=2)
                handle.write("\n")
    except (KeyError, OSError, ValueError) as exc:
        raise SystemExit(f"Submitted payload not saved: {exc}") from exc
    print("Captured the submitted payload. No evaluator record was written.")


if __name__ == "__main__":
    main()
