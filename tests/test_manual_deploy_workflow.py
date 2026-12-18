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
    shared = "Living-Proof-Labs/living-proof-labs.github.io/.github/actions"

    def pinned_actions(workflow: str, action: str) -> list[str]:
        content = (WORKFLOWS / workflow).read_text()
        prefix = re.escape(f"{shared}/{action}")
        pins = re.findall(rf"^\s*(?:- )?uses:\s+{prefix}@([^\s#]+)", content, re.MULTILINE)
        assert pins and all(re.fullmatch(r"[0-9a-f]{40}", pin) for pin in pins), (workflow, action)
        return pins

    pins = pinned_actions("manual.yml", "build-manual")

    for name in ("manual-previews.yml", "release.yml"):
        text = (WORKFLOWS / name).read_text()
        assert not re.search(r"uses:\s+actions/deploy-pages@", text), name
        pins.extend(pinned_actions(name, "publish-pr-previews"))
        pins.extend(pinned_actions(name, "deploy-pages"))
        assert f"artifact-name: {expected_preview}" in text, name
        assert f"name: {expected_with_g1}" in text, name
        assert f"artifact_name: {expected_with_g1}" in text, name
    assert len(set(pins)) == 1, "Shared manual actions must use the same publisher commit"
