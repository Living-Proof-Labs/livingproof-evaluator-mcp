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


def _step_block(text: str, name: str) -> str:
    match = re.search(
        rf"^      - name: {re.escape(name)}\n(.*?)(?=^      - |\Z)",
        text,
        re.MULTILINE | re.DOTALL,
    )
    assert match is not None, f"missing step: {name}"
    return match.group(1)


def _job_block(text: str, job: str) -> str:
    match = re.search(
        rf"^  {re.escape(job)}:\n(.*?)(?=^  [a-z0-9-]+:|\Z)",
        text,
        re.MULTILINE | re.DOTALL,
    )
    assert match is not None, f"missing job: {job}"
    return match.group(1)


def test_versioned_reports_publish_and_preserve_previous() -> None:
    report_prefix = "Living-Proof-Labs/report-action@"
    release_text = (WORKFLOWS / "release.yml").read_text()
    deploy_text = _job_block(release_text, "deploy-docs")
    assert "needs: [build-manual, human-review-preview, release]" in deploy_text
    assert "needs.build-manual.result == 'success'" in deploy_text

    download_block = _step_block(
        deploy_text, "Download the installed mock report for versioned publication"
    )
    assert "needs.human-review-preview.result == 'success'" in download_block
    assert "needs.human-review-preview.outputs.installed-report-id != ''" in download_block
    assert "path: ${{ runner.temp }}/mcp-release-viewer" in download_block

    publish_block = _step_block(deploy_text, "Publish versioned release reports")
    preserve_block = _step_block(deploy_text, "Preserve published versioned reports")
    pin_match = re.search(rf"uses:\s+{re.escape(report_prefix)}([0-9a-f]{{40}})\b", publish_block)
    assert pin_match is not None
    pin = pin_match.group(1)
    assert "viewer-dir: ${{ runner.temp }}/mcp-release-viewer" in publish_block
    assert "report-version: ${{ needs.release.outputs.version }}" in publish_block
    assert "output: ${{ runner.temp }}/release-manual/reports" in publish_block
    assert "needs.human-review-preview.result == 'success'" in publish_block
    assert "needs.human-review-preview.outputs.installed-report-id != ''" in publish_block
    assert "needs.human-review-preview.result != 'success'" in preserve_block
    assert "needs.human-review-preview.outputs.installed-report-id == ''" in preserve_block
    assert "preserve-previous: 'true'" in preserve_block

    image_pattern = (
        r"image: ghcr\.io/living-proof-labs/livingproof:"
        r"([0-9]+\.[0-9]+\.[0-9]+@sha256:[0-9a-f]{64})\b"
    )
    for block in (publish_block, preserve_block):
        assert f"uses: {report_prefix}{pin}" in block
        assert "previous-site: https://docs.livingprooflabs.com/livingproof-evaluator-mcp/" in block
        assert "upload-artifact: 'false'" in block
        assert re.search(image_pattern, block) is not None
        assert "reporter-version:" not in block
        assert "results-version:" not in block

    publish_idx = deploy_text.index("- name: Publish versioned release reports")
    preserve_idx = deploy_text.index("- name: Preserve published versioned reports")
    assemble_idx = deploy_text.index("- name: Assemble the release manual with open PR previews")
    hallway_idx = deploy_text.index("- name: Add the retained G1 hallway reports")
    assert publish_idx < assemble_idx < hallway_idx
    assert preserve_idx < assemble_idx < hallway_idx

    build_manual_text = _job_block(release_text, "build-manual")
    assert "needs: [release, publish]" in build_manual_text
    assert "human-review-preview" not in build_manual_text
    assert "MCP_PREVIEW_REPORT" not in build_manual_text
    assert "Download the installed mock report from this release run" not in build_manual_text

    manual_text = (WORKFLOWS / "manual.yml").read_text()
    assert "actions: read" not in manual_text
    assert "MCP_PREVIEW_REPORT" not in manual_text
    assert "mcp-installed-view-preview" not in manual_text

    previews_text = (WORKFLOWS / "manual-previews.yml").read_text()
    preview_build = _step_block(previews_text, "Build released manual from verified tag")
    assert "MANUAL_VERSION: ${{ steps.release.outputs.version }}" in preview_build
    assert "SOURCE_COMMIT: ${{ steps.release.outputs.commit }}" in preview_build

    preview_preserve = _step_block(previews_text, "Preserve published versioned reports")
    assert f"uses: {report_prefix}{pin}" in preview_preserve
    assert "preserve-previous: 'true'" in preview_preserve
    assert (
        "previous-site: https://docs.livingprooflabs.com/livingproof-evaluator-mcp/"
        in preview_preserve
    )
    assert "output: ${{ github.workspace }}/artifacts/manual/html/reports" in preview_preserve
    assert "upload-artifact: 'false'" in preview_preserve
    assert re.search(image_pattern, preview_preserve) is not None
    assert "reporter-version:" not in preview_preserve
    assert "results-version:" not in preview_preserve
    assert previews_text.index(
        "- name: Preserve published versioned reports"
    ) < previews_text.index("- name: Assemble the released manual and open PR previews")


def test_renovate_tracks_versioned_report_images() -> None:
    """Renovate must extract report-action image pins and keep them on stable full tags."""
    import json

    renovate = json.loads((ROOT / "renovate.json").read_text(encoding="utf-8"))
    image_re = re.compile(
        r"^[ \t]+image:[ \t]+(ghcr\.io/living-proof-labs/livingproof:"
        r"([0-9]+\.[0-9]+\.[0-9]+)@(sha256:[0-9a-f]{64}))[ \t]*$",
        re.MULTILINE,
    )
    rules = [
        rule
        for rule in renovate.get("packageRules", [])
        if "custom.regex" in rule.get("matchManagers", [])
        and "docker" in rule.get("matchDatasources", [])
        and "ghcr.io/living-proof-labs/livingproof" in rule.get("matchPackageNames", [])
    ]
    assert len(rules) == 1
    raw_allowed = rules[0]["allowedVersions"]
    assert raw_allowed.startswith("/") and raw_allowed.endswith("/")
    allowed = re.compile(raw_allowed[1:-1])
    assert allowed.search("17.9.39") is not None
    assert allowed.search("17.9.39-development") is None
    assert allowed.search("latest") is None

    targets = {
        ".github/workflows/release.yml": 2,
        ".github/workflows/manual-previews.yml": 1,
    }
    extracted_refs: set[str] = set()
    for rel_path, expected_count in targets.items():
        text = (ROOT / rel_path).read_text(encoding="utf-8")
        assert "reporter-version:" not in text
        assert "results-version:" not in text
        expected = image_re.findall(text)
        assert len(expected) == expected_count
        matched = []
        for manager in renovate.get("customManagers", []):
            file_patterns = [
                re.compile(p.strip("/")) for p in manager.get("managerFilePatterns", [])
            ]
            if not any(p.fullmatch(rel_path) for p in file_patterns):
                continue
            for pattern in manager.get("matchStrings", []):
                py_pattern = pattern.replace("(?<", "(?P<")
                for m in re.finditer(py_pattern, text):
                    matched.append((manager, m.groupdict()))
        assert len(matched) == expected_count
        for (manager, groups), (full_ref, ver, digest) in zip(matched, expected, strict=True):
            assert manager["depNameTemplate"] == "ghcr.io/living-proof-labs/livingproof"
            assert manager["datasourceTemplate"] == "docker"
            assert manager["versioningTemplate"] == "docker"
            assert groups["currentValue"] == ver
            assert groups["currentDigest"] == digest
            assert allowed.search(ver) is not None
            extracted_refs.add(full_ref)
    assert len(extracted_refs) == 1, "All versioned-report image pins must match"
