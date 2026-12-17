# SPDX-License-Identifier: Apache-2.0
"""Verify manual publishing and deployment workflows use shared deploy-pages safely."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def test_manual_deploy_uses_shared_action_and_attempt_scoped_artifacts() -> None:
    expected_preview = "github-pages-${{ github.run_attempt }}"
    expected_with_g1 = "github-pages-with-g1-${{ github.run_attempt }}"
    pin = "d63892a3d2549c6e33910d9dae64e5a5d989ad8e"
    shared = "Living-Proof-Labs/living-proof-labs.github.io/.github/actions"

    manual = (WORKFLOWS / "manual.yml").read_text()
    assert f"{shared}/build-manual@{pin}" in manual

    for name in ("manual-previews.yml", "release.yml"):
        text = (WORKFLOWS / name).read_text()
        assert not re.search(r"uses:\s+actions/deploy-pages@", text), name
        assert f"{shared}/publish-pr-previews@{pin}" in text, name
        assert f"{shared}/deploy-pages@{pin}" in text, name
        assert f"artifact-name: {expected_preview}" in text, name
        assert f"name: {expected_with_g1}" in text, name
        assert f"artifact_name: {expected_with_g1}" in text, name
