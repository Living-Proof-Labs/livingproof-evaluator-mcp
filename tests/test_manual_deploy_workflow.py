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


def test_versioned_reports_publish_and_preserve_previous() -> None:
    import yaml

    report_prefix = "Living-Proof-Labs/report-action@"
    release = yaml.safe_load((WORKFLOWS / "release.yml").read_text())
    deploy_job = release["jobs"]["deploy-docs"]
    assert set(deploy_job["needs"]) == {"build-manual", "human-review-preview", "release"}
    deploy_steps = deploy_job["steps"]
    publish_step = next(
        s for s in deploy_steps if s.get("name") == "Publish versioned release reports"
    )
    assert publish_step["uses"].startswith(report_prefix)
    pin = publish_step["uses"].removeprefix(report_prefix)
    assert re.fullmatch(r"[0-9a-f]{40}", pin)
    assert publish_step["with"]["output"] == "${{ runner.temp }}/release-manual/reports"
    assert publish_step["with"]["report-version"] == "${{ needs.release.outputs.version }}"
    assert (
        publish_step["with"]["previous-site"]
        == "https://docs.livingprooflabs.com/livingproof-evaluator-mcp/"
    )
    assert publish_step["with"]["upload-artifact"] == "false"
    for name in ("Publish versioned release reports", "Preserve published versioned reports"):
        ra_step = next(s for s in deploy_steps if s.get("name") == name)
        assert ra_step["uses"] == f"{report_prefix}{pin}"
        assert ra_step["with"]["reporter-version"] == "5.23.0"
        assert ra_step["with"]["results-version"] == "4.11.3"
    deploy_names = [s.get("name") for s in deploy_steps]
    assert deploy_names.index("Publish versioned release reports") < deploy_names.index(
        "Assemble the release manual with open PR previews"
    )
    assert deploy_names.index("Preserve published versioned reports") < deploy_names.index(
        "Assemble the release manual with open PR previews"
    )
    assert deploy_names.index(
        "Assemble the release manual with open PR previews"
    ) < deploy_names.index("Add the retained G1 hallway reports")

    previews = yaml.safe_load((WORKFLOWS / "manual-previews.yml").read_text())
    preview_steps = previews["jobs"]["publish"]["steps"]
    preserve = next(
        s for s in preview_steps if s.get("name") == "Preserve published versioned reports"
    )
    assert preserve["uses"] == f"{report_prefix}{pin}"
    assert preserve["with"]["preserve-previous"] == "true"
    assert preserve["with"]["reporter-version"] == "5.23.0"
    assert preserve["with"]["results-version"] == "4.11.3"
    assert preserve["with"]["output"] == "${{ github.workspace }}/artifacts/manual/html/reports"
    assert preserve["with"]["upload-artifact"] == "false"
    preview_names = [s.get("name") for s in preview_steps]
    assert preview_names.index("Preserve published versioned reports") < preview_names.index(
        "Assemble the released manual and open PR previews"
    )
