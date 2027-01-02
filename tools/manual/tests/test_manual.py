# SPDX-License-Identifier: Apache-2.0
"""Verify the repository manual, including the content carried over from the README."""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import subprocess
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[3]
MANUAL = ROOT / "artifacts/manual"
HTML = MANUAL / "html"
PREFIX = "/livingproof-evaluator-mcp/"


def test_complete_manual_and_exact_source() -> None:
    for name in (
        "index.html",
        "overview.html",
        "docs/contribute.html",
        "tasks.html",
        "version.html",
        "build.json",
        "assets/brand.css",
    ):
        assert (HTML / name).is_file(), name
    if (ROOT / "LICENSE").is_file():
        assert (HTML / "LICENSE.html").is_file()
    build = json.loads((HTML / "build.json").read_text())
    expected_commit = (
        os.environ.get("SOURCE_COMMIT")
        or subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    )
    expected_version = os.environ.get("MANUAL_VERSION") or None
    assert build["source_commit"] == expected_commit
    assert build["repository"] == "livingproof-evaluator-mcp"
    assert build["version"] == expected_version
    assert build["edition"] == ("release" if expected_version else "development")
    assert (
        build["sources"]["README.md"]
        == hashlib.sha256((ROOT / "README.md").read_bytes()).hexdigest()
    )
    brand_path = Path(os.environ.get("DOCS_BRAND_CSS") or MANUAL / "brand.css")
    assert (HTML / "assets/brand.css").read_bytes() == brand_path.read_bytes()


def test_review_manual_and_agent_only_design() -> None:
    landing = (HTML / "index.html").read_text()
    overview = (HTML / "overview.html").read_text()
    assert 'href="overview.html"' in landing
    assert 'href="docs/human-review-submission.html"' in landing
    assert "saved run" in landing
    review = (HTML / "docs/human-review-submission.html").read_text()
    assert "submit-review.yml" in review and "dry_run: true" in review
    assert "Agent-only evaluation design" in overview
    assert len(re.findall(r'<[^>]+class="[^"]*\bmermaid\b[^"]*"[^>]*>', overview)) == 2
    assert "Authorize the evaluator" in overview
    assert "Publish final judgment" in overview


def test_every_local_link_resolves() -> None:
    broken = []
    for page in HTML.rglob("*.html"):
        rel = page.relative_to(HTML).as_posix()
        for match in re.finditer(r'(?:href|src)="([^"]+)"', page.read_text()):
            url = urlsplit(match[1])
            if url.scheme or url.netloc or not url.path:
                continue
            path = unquote(url.path)
            if path.startswith("/"):
                if not path.startswith(PREFIX):
                    broken.append(f"{rel} -> {match[1]}")
                    continue
                target = path.removeprefix(PREFIX) or "index.html"
            else:
                target = posixpath.normpath(posixpath.join(posixpath.dirname(rel), path))
            resolved = HTML / target
            if resolved.is_dir():
                resolved = resolved / "index.html"
            if not resolved.exists():
                broken.append(f"{rel} -> {match[1]}")
    assert broken == []


def test_installed_report_is_copied_when_supplied() -> None:
    preview_dir = os.environ.get("MCP_PREVIEW_REPORT")
    landing = (HTML / "index.html").read_text()
    report = HTML / "system-test"
    link = 'href="system-test/index.html"'
    if not preview_dir:
        assert link not in landing
        assert not report.exists()
        return
    assert link in landing
    assert "Open AI Agent to review the run." in landing

    def digests(root: Path) -> dict[Path, str]:
        return {
            path.relative_to(root): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in root.rglob("*")
            if path.is_file()
        }

    expected = digests(Path(preview_dir))
    assert expected and digests(report) == expected


def test_customer_screenshots_are_published_and_linked() -> None:
    static = ROOT / "docs/static"
    images = (
        "posted-human-agent-review.png",
        "ai-agent-panel.png",
        "review-evaluator-row.png",
    )
    for name in (*images, "NOTICE.txt"):
        assert (static / name).is_file(), name
        assert (HTML / "static" / name).read_bytes() == (static / name).read_bytes(), name
    for name in images:
        assert (static / name).read_bytes().startswith(b"\x89PNG\r\n\x1a\n"), name
    landing = (HTML / "index.html").read_text()
    walkthrough = (HTML / "docs/review-a-run.html").read_text()
    for name in images:
        assert f'src="static/{name}"' in landing, name
        assert f'src="../static/{name}"' in walkthrough, name
    assert 'href="docs/review-a-run.html"' in landing
    assert 'href="docs/review-dry-run.html"' in landing
    assert 'href="docs/contribute.html"' in landing
    assert "reports/g1-hallway/" in landing
    obsolete = "https://docs.livingprooflabs.com/livingproof-evaluator-mcp/system-test/index.html"
    assert obsolete not in (ROOT / "docs/index.md").read_text()
    for page in HTML.rglob("*.html"):
        assert obsolete not in page.read_text(), page
    assert 'href="https://docs.livingprooflabs.com/livingproof-evaluator-mcp/reports/"' in landing
    for page in HTML.rglob("*.html"):
        for figure in re.findall(r"<figure\b.*?</figure>", page.read_text(), re.DOTALL):
            assert "style=" not in figure, page
