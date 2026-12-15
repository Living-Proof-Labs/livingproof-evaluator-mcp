from pathlib import Path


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
