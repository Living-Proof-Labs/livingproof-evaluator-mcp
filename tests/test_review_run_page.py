# SPDX-License-Identifier: Apache-2.0
"""Verify safe inline Markdown and image rendering on the standalone no-JS run page."""

import base64
import json
import re
import time
from hashlib import sha256
from pathlib import Path

from livingproof_evaluator_mcp._safe_markdown import (
    MAX_MARKDOWN_BYTES,
    is_raster_image_artifact,
    render_safe_markdown,
)
from livingproof_evaluator_mcp.review_report import write_run_page

EVALUATOR_ID = "human-review-0123456789abcdef0123456789abcdef"
RUN_ID = "01a29000-0000-7000-8000-000000000090"


def test_render_safe_markdown_escapes_html_and_restricts_urls():
    base = f"evaluators/{EVALUATOR_ID}/output/bundle/text/review.md"
    shot = f"evaluators/{EVALUATOR_ID}/output/bundle/text/media/my shot.png"
    paren_shot = f"evaluators/{EVALUATOR_ID}/output/bundle/text/media/shot(1).png"
    svg = f"evaluators/{EVALUATOR_ID}/output/bundle/text/media/diagram.svg"
    spoof = f"evaluators/{EVALUATOR_ID}/output/bundle/text/media/spoof.html"
    notes = f"evaluators/{EVALUATOR_ID}/output/bundle/notes.md"
    outputs = {
        shot: {"path": shot, "media_type": "image/png", "title": "my shot.png"},
        paren_shot: {"path": paren_shot, "media_type": "image/png", "title": "shot(1).png"},
        svg: {"path": svg, "media_type": "image/svg+xml", "title": "diagram.svg"},
        spoof: {"path": spoof, "media_type": "image/png", "title": "spoof.html"},
        notes: {"path": notes, "media_type": "text/markdown", "title": "notes.md"},
    }
    assert is_raster_image_artifact(outputs[spoof]) is False
    source = (
        "# Review\n\n"
        "Text with **bold**, *em*, ~~old~~, `code`, foo_bar_baz, and \\<b>.\n\n"
        "<script>alert(1)</script> <img src=x onerror=alert(2)>\n\n"
        "![Shot](<media/my shot.png> 'Frame title')\n\n"
        "![Paren \\] alt](media/shot(1).png)\n\n"
        "[![Linked](media/my%20shot.png)](https://example.com/linked)\n\n"
        "![Spoof](media/spoof.html)\n\n"
        "![External](https://evil.example/pixel.png)\n\n"
        "![Vector](media/diagram.svg)\n\n"
        "[Ok](https://example.com/a) [Bad](javascript:alert(3)) [NoSlash](http:example.com) "
        "[Lead](< https://example.com/x>) [Notes](../notes.md) and **a *b* c\n\n"
        "[``x`] y``](https://example.com/code)\n\n"
        "> Quoted\n\n"
        "| A | B |\n| :--- | -: |\n| `x|y` | 2 |\n\n"
        "```text\n<b>literal</b>\n```\n"
    )
    html, used = render_safe_markdown(
        source,
        base_path=base,
        folder_prefix=f"../../runs/{RUN_ID}",
        own_outputs=outputs,
    )
    assert used == {shot, paren_shot}
    assert "<script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "&lt;img src=x onerror=alert(2)&gt;" in html
    assert "javascript:" not in html
    assert "https://evil.example/pixel.png" not in html
    assert "diagram.svg" not in html
    assert "spoof.html" not in html
    assert "[Image omitted: Spoof]" in html
    assert "[Image omitted: External]" in html
    assert "[Image omitted: Vector]" in html
    assert "<h4>Review</h4>" in html
    assert "<strong>bold</strong>" in html
    assert "<em>em</em>" in html
    assert "<del>old</del>" in html
    assert "foo_bar_baz" in html
    assert "&lt;b&gt;." in html
    assert (
        f'<figure><img src="../../runs/{RUN_ID}/evaluators/{EVALUATOR_ID}/output/bundle/text/media/my%20shot.png"'
        ' alt="Shot" title="Frame title">'
    ) in html
    assert (
        f'src="../../runs/{RUN_ID}/evaluators/{EVALUATOR_ID}/output/bundle/text/media/shot%281%29.png"'
        in html
    )
    assert '<figure><img src="' in html and 'alt="Paren ] alt"' in html
    # Linked image must not nest an inner Original file anchor inside the outer link.
    assert re.search(r"<a\b[^>]*>(?:(?!</a>).)*<a\b", html) is None
    assert 'href="https://example.com/linked"' in html
    assert 'href="https://example.com/code"' in html
    assert 'href="http:example.com"' not in html
    assert 'href="https://example.com/x"' not in html
    assert "<em>a *b</em>" not in html
    assert "**a <em>b</em> c" in html
    assert 'rel="noopener noreferrer"' in html
    assert f'href="../../runs/{RUN_ID}/{notes}"' in html
    assert "<blockquote><p>Quoted</p></blockquote>" in html
    assert "<pre><code>&lt;b&gt;literal&lt;/b&gt;</code></pre>" in html
    assert '<th scope="col" class="md-align-right">B</th>' in html
    assert '<td class="md-align-left"><code>x|y</code></td>' in html
    assert "style=" not in html


def test_render_safe_markdown_handles_large_unclosed_brackets_quickly():
    base = f"evaluators/{EVALUATOR_ID}/output/bundle/text/review.md"
    for source in ("[" * 60000, "[a " * 20000):
        start = time.monotonic()
        html, used = render_safe_markdown(
            source,
            base_path=base,
            folder_prefix=f"../../runs/{RUN_ID}",
            own_outputs={},
        )
        elapsed = time.monotonic() - start
        assert elapsed < 0.5, f"Bracket scan took {elapsed:.3f}s"
        assert used == set()
        assert html.startswith("<p>")


def test_write_run_page_renders_bundle_markdown_and_unreferenced_images(tmp_path: Path):
    run_root = tmp_path / "runs" / RUN_ID
    offer_dir = run_root / "evaluators" / "ai-agent" / "output"
    offer_dir.mkdir(parents=True)
    (offer_dir / "source-run.json").write_text('{"id": "x"}', encoding="utf-8")
    (offer_dir / "review-instructions-v3.md").write_text("# Guide\n", encoding="utf-8")

    review_dir = run_root / "evaluators" / EVALUATOR_ID / "output"
    md_path = review_dir / "bundle" / "text" / "review.md"
    shot_path = review_dir / "bundle" / "text" / "media" / "shot.png"
    webp_path = review_dir / "bundle" / "extra.webp"
    big_path = review_dir / "bundle" / "text" / "big.md"
    shot_path.parent.mkdir(parents=True)
    md_path.write_text("# Inline\n\n![Shot](media/shot.png)\n", encoding="utf-8")
    shot_path.write_bytes(b"\x89PNG\r\n\x1a\n")
    webp_path.write_bytes(b"RIFF\x00\x00\x00\x00WEBP")
    big_path.write_text("x" * (MAX_MARKDOWN_BYTES + 10), encoding="utf-8")
    (review_dir / "human-review.json").write_text(
        json.dumps({"review": {"verdict": "PASS", "rationale": "Checked <ok>."}}),
        encoding="utf-8",
    )

    def rel(path: Path) -> str:
        return path.relative_to(run_root).as_posix()

    manifest = {
        "evaluators": [
            {"id": "ai-agent", "title": "AI Agent"},
            {"id": EVALUATOR_ID, "title": "reviewer + ChatGPT"},
        ],
        "artifacts": [
            {
                "path": rel(md_path),
                "role": "evaluator-output",
                "producer": EVALUATOR_ID,
                "media_type": "text/markdown",
                "title": "review.md",
            },
            {
                "path": rel(shot_path),
                "role": "evaluator-output",
                "producer": EVALUATOR_ID,
                "media_type": "image/png",
                "title": "shot.png",
            },
            {
                "path": rel(webp_path),
                "role": "evaluator-output",
                "producer": EVALUATOR_ID,
                "media_type": "application/octet-stream",
                "title": "extra.webp",
            },
            {
                "path": rel(big_path),
                "role": "evaluator-output",
                "producer": EVALUATOR_ID,
                "media_type": "text/markdown",
                "title": "big.md",
            },
        ],
    }
    (run_root / "run.json").write_text(json.dumps(manifest), encoding="utf-8")

    write_run_page(tmp_path, RUN_ID, "PASS")
    page = (tmp_path / "run" / RUN_ID / "index.html").read_text(encoding="utf-8")
    assert '<head>\n<meta charset="utf-8">' in page
    assert "Content-Security-Policy" in page
    assert "default-src 'none'; img-src 'self'; style-src 'sha256-" in page
    style_match = re.search(r"<style>(.*?)</style>", page, re.DOTALL)
    assert style_match is not None
    expected_hash = base64.b64encode(sha256(style_match.group(1).encode("utf-8")).digest()).decode(
        "ascii"
    )
    assert f"style-src 'sha256-{expected_hash}'" in page
    assert "Checked &lt;ok&gt;." in page
    assert "<h4>Inline</h4>" in page
    assert page.count("bundle/text/media/shot.png") == 3  # img src, link href, link title
    assert "bundle/extra.webp" in page
    assert "Original file: review.md" in page
    assert "Original file: shot.png" in page
    assert "Original file: extra.webp" in page
    assert "exceeds the inline display limit (256 KiB)" in page
    assert "Original file: big.md" in page
