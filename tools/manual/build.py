# SPDX-License-Identifier: Apache-2.0
"""Render repository Markdown and Task reference into a Zensical manual."""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
from importlib.metadata import version as installed_version
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "artifacts/manual"
STAGED_BRAND_CSS = OUT / "brand.css"
REPO_NAME = "livingproof-evaluator-mcp"
REPO_URL = f"https://github.com/Living-Proof-Labs/{REPO_NAME}"


def run(*args: str) -> str:
    return subprocess.check_output(args, cwd=ROOT, text=True).strip()


def load_brand_css() -> bytes:
    staged = Path(os.environ.get("DOCS_BRAND_CSS") or STAGED_BRAND_CSS)
    if not staged.is_file():
        raise FileNotFoundError(
            f"Missing staged brand.css at {staged}; stage it via build-manual or set DOCS_BRAND_CSS"
        )
    data = staged.read_bytes()
    if not data.strip():
        raise ValueError(f"Staged brand.css at {staged} is empty")
    return data


def render_tasks() -> str:
    if not (ROOT / "Taskfile.yml").exists():
        return "# Tasks\n\nNo `Taskfile.yml` is configured in this repository.\n"
    raw = run("task", "--list", "--json")
    tasks = json.loads(raw).get("tasks", [])
    lines = [
        "# Tasks",
        "",
        "Generated from `Taskfile.yml` using `task --list --json`.",
        "",
        "| Task | Description |",
        "| --- | --- |",
    ]
    for item in tasks:
        name = item.get("name", "")
        desc = (item.get("desc") or "").replace("|", "\\|").replace("\n", " ")
        lines.append(f"| `{name}` | {desc} |")
    lines.append("")
    return "\n".join(lines)


def build() -> None:
    commit = os.environ.get("SOURCE_COMMIT") or run("git", "rev-parse", "HEAD")
    dirty = bool(run("git", "status", "--porcelain"))
    version = os.environ.get("MANUAL_VERSION") or None
    preview_dir = os.environ.get("MCP_PREVIEW_REPORT")
    preview = Path(preview_dir) if preview_dir else None
    if preview is not None and not all(
        (preview / path).is_file()
        for path in ("index.html", "index.json", "evaluators/ai-agent/view/index.html")
    ):
        raise ValueError(
            "Expected an assembled system-test report with the installed AI Agent view."
        )
    if preview is not None and (
        preview.is_symlink()
        or any(
            item.is_symlink() or not (item.is_file() or item.is_dir())
            for item in preview.rglob("*")
        )
    ):
        raise ValueError("The static system-test report must contain only files and directories.")
    edition = "release" if version else "development"
    docs_label = f"Docs: v{version}" if version else "Docs: development"
    source_ref = f"v{version}" if version else commit
    source_label = source_ref if version else "candidate commit"

    source = OUT / "source"
    if source.exists():
        shutil.rmtree(source)
    source.mkdir(parents=True)

    paths = ["README.md"]
    if (ROOT / "AGENTS.md").exists():
        paths.append("AGENTS.md")
    if (ROOT / "LICENSE").exists():
        paths.append("LICENSE")
    paths += [str(p.relative_to(ROOT)) for p in sorted((ROOT / "docs").glob("*.md"))]

    mapping = {p: p for p in paths}
    mapping["README.md"] = "overview.md"
    mapping["docs/index.md"] = "index.md"
    if "LICENSE" in mapping:
        mapping["LICENSE"] = "LICENSE.md"

    record = {
        "repository": REPO_NAME,
        "source_commit": commit,
        "source_dirty": dirty,
        "version": version,
        "edition": edition,
        "docs_label": docs_label,
        "generator": "zensical==" + installed_version("zensical"),
        "sources": {},
    }

    for path, destination in mapping.items():
        text = (ROOT / path).read_text()
        record["sources"][path] = hashlib.sha256(text.encode()).hexdigest()

        def rewrite(match: re.Match[str], path: str = path, destination: str = destination) -> str:
            target = match[1]
            url = urlsplit(target)
            if url.scheme or url.netloc or not url.path or url.path.startswith("/"):
                return match[0]
            resolved = posixpath.normpath(posixpath.join(posixpath.dirname(path), url.path))
            if (
                resolved in mapping
                or (ROOT / resolved).is_file()
                and resolved.startswith("docs/static/")
            ):
                if resolved in mapping:
                    target_page = mapping[resolved]
                else:
                    target_page = "static/" + resolved.removeprefix("docs/static/")
                relative = posixpath.relpath(target_page, posixpath.dirname(destination) or ".")
                return "](" + urlunsplit(("", "", relative, url.query, url.fragment)) + ")"
            return (
                "]("
                + REPO_URL
                + "/blob/"
                + commit
                + "/"
                + resolved
                + (("#" + url.fragment) if url.fragment else "")
                + ")"
            )

        rendered = re.sub(r"\]\(([^)\s]+)\)", rewrite, text)
        if path == "docs/index.md" and preview is not None:
            rendered += (
                "\n## System-test report\n\n"
                '<a href="system-test/index.html">Open the saved mock PASS run</a> '
                "with the MCP evaluator installed. Open AI Agent to review the run.\n"
            )
        dest_file = source / destination
        dest_file.parent.mkdir(parents=True, exist_ok=True)
        dest_file.write_text(rendered)

    (source / "tasks.md").write_text(render_tasks())
    (source / "version.md").write_text(
        "\n".join(
            [
                "# Version and source",
                "",
                f"- Repository: [{REPO_NAME}]({REPO_URL})",
                f"- Source: [{source_label}]({REPO_URL}/tree/{source_ref})",
                f"- Edition: `{edition}` ({docs_label})",
                f"- Generator: `{record['generator']}`",
                "",
            ]
        )
    )

    static = ROOT / "docs/static"
    if static.is_dir():
        for item in sorted(static.rglob("*")):
            if item.is_symlink():
                raise ValueError(f"docs/static must not contain symlinks: {item}")
            if item.is_file():
                target = source / "static" / item.relative_to(static)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(item, target)
                record["sources"][item.relative_to(ROOT).as_posix()] = hashlib.sha256(
                    item.read_bytes()
                ).hexdigest()

    assets = source / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    (assets / "brand.css").write_bytes(load_brand_css())

    mkdocs_yml = (ROOT / "tools/manual/mkdocs.yml").read_text()
    if "LICENSE" not in mapping:
        mkdocs_yml = mkdocs_yml.replace("  - License: LICENSE.md\n", "")
    config_file = OUT / "mkdocs.yml"
    config_file.write_text(mkdocs_yml)

    html = OUT / "html"
    if html.exists():
        shutil.rmtree(html)

    zensical_bin = Path(sys.executable).parent / "zensical"
    subprocess.run(
        [
            str(zensical_bin),
            "build",
            "-f",
            str(config_file),
            "--clean",
        ],
        cwd=OUT,
        check=True,
    )
    site_dir = OUT / "site"
    if site_dir.exists() and not html.exists():
        site_dir.rename(html)
    if preview is not None:
        shutil.copytree(preview, html / "system-test")
    (html / "build.json").write_text(json.dumps(record, indent=2) + "\n")


if __name__ == "__main__":
    build()
