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
