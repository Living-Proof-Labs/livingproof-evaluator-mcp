import shutil
import subprocess
from pathlib import Path

import pytest


def test_report_offers_only_dot_with_a_copy_fallback():
    view = Path(__file__).resolve().parents[1] / "src/livingproof_evaluator_mcp/view"
    panel = (view / "index.html").read_text(encoding="utf-8")
    script = (view / "view.js").read_text(encoding="utf-8")
    style = (view / "view.css").read_text(encoding="utf-8")

    assert panel.count("<a ") == 1
    assert 'id="dot"' in panel
    assert 'new URL("https://chatgpt.com/dots")' in script
    assert 'chat.searchParams.set("q", prompt)' in script
    assert 'id="prompt-copy"' in panel
    assert "#prompt-copy:not([hidden])" in style
    assert "navigator.clipboard.writeText(prompt)" in script


def test_comparison_offers_the_selected_standalone_run():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is needed to execute the browser view regression.")
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [
            node,
            str(root / "tests/dot-review-comparison.cjs"),
            str(root / "src/livingproof_evaluator_mcp/view/view.js"),
        ],
        check=True,
    )


def _view_files():
    view = Path(__file__).resolve().parents[1] / "src/livingproof_evaluator_mcp/view"
    return tuple(
        (view / name).read_text(encoding="utf-8") for name in ("index.html", "view.js", "view.css")
    )


def test_view_welcomes_dot_grok_bot_and_antigravity():
    panel, script, _ = _view_files()
    assert "<h2>Evaluate with an AI agent</h2>" in panel
    assert (
        "copy the review prompt into a Grok Bot, Antigravity, or another MCP&#8209;capable agent"
        " that can read MCAP files and watch videos." in panel
    )
    assert "Starting a conversation does not submit an evaluation." in panel
    assert "Review prompt for a Grok Bot, Antigravity, or Dot" in panel
    # Dot keeps its single direct launch link.
    assert ">Evaluate with your Dot<svg" in panel
    assert 'new URL("https://chatgpt.com/dots")' in script
    assert 'send("open", { url: dot.href })' in script
    assert "Copied. Paste it into your Grok Bot, Antigravity, or Dot." in script


def test_view_uses_reporter_theme_tokens_instead_of_browser_defaults():
    _, script, style = _view_files()
    for token in ("bg", "surface", "text", "muted", "border", "link", "font"):
        assert f'"{token}"' in script.split("function applyTheme")[1].split("colorScheme")[0]
        assert f"var(--{token}" in style
    # No raw currentColor outlines or unstyled form controls.
    assert "currentColor" not in style
    assert "border: 1px solid currentColor" not in style
    assert "text-decoration: none" in style
    assert "[hidden] { display: none !important; }" in style


def test_prompt_field_wraps_long_links_without_overflow():
    _, script, style = _view_files()
    prompt_rule = style.split("#review-prompt {")[1].split("}")[0]
    for declaration in (
        "width: 100%",
        "max-width: 100%",
        "overflow-wrap: anywhere",
        "white-space: pre-wrap",
        "resize: none",
    ):
        assert declaration in prompt_rule, declaration
    assert "*, *::before, *::after { box-sizing: border-box; }" in style
    assert "currentColor" not in prompt_rule
    # The field grows to show the whole wrapped prompt.
    assert "function fitPrompt()" in script
    assert "promptField.scrollHeight" in script
