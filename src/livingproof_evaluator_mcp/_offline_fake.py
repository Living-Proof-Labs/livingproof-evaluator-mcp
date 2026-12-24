# SPDX-License-Identifier: Apache-2.0
"""Fixture-only synchronous advisory entry point. No MCP client or transport."""

import argparse
import json
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

FIXTURE = {"format": "livingproof-hallway-evidence/2.0.0", "id": "mcp-offline-fixture"}
# Verifier 20.19 adds this exact advisory reference, even without a simulator.
# The fixture does not open the referenced file or inspect host vitals.
FIXTURE_WITH_HOST_HEALTH = {**FIXTURE, "host_health": {"path": "observation/host-health.json"}}
TITLE = "Offline MCP fixture"
ICON = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16">'
    '<rect width="16" height="16" fill="none"/></svg>'
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence_manifest", type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    try:
        with args.evidence_manifest.open("rb") as handle:
            data = handle.read(4097)
        if len(data) > 4096 or json.loads(data) not in (FIXTURE, FIXTURE_WITH_HOST_HEALTH):
            return 2
        stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        result = {
            "format": "livingproof-evaluator-result/2.0.0",
            "evaluator": {
                "id": "mcp-offline-fixture",
                "version": "0.0.0",
                "execution": "deterministic",
                "display_name": TITLE,
                "publisher": "Living Proof Labs (fixture)",
                "icon": ICON,
            },
            "inputs": [
                {
                    "role": "evidence-manifest",
                    "uri": args.evidence_manifest.name,
                    "sha256": sha256(data).hexdigest(),
                }
            ],
            "timestamps": {"started_at": stamp, "completed_at": stamp},
            "descriptor": {
                "title": TITLE,
                "purpose": "Test fixture only. It checks nothing and does not grade the robot.",
                "version": "0.0.0",
                "tier": "observation",
                "icon": ICON,
                "icon_accessible_name": TITLE,
            },
            "advisory": {
                "summary": "Read the synthetic evidence fixture. No grade was produced.",
                "details": "Offline test double. No provider was contacted.",
            },
        }
        # Never overwrite an input or an existing output, including via a symlink.
        with args.out.open("x", encoding="utf-8") as handle:
            json.dump(result, handle)
    except (OSError, ValueError):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
