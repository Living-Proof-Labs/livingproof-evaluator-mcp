# SPDX-License-Identifier: Apache-2.0
"""Prevent the Trusted Publishing uploader from regressing to a nested action."""

import re
from pathlib import Path

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/publish-pypi.yml"


def test_pypi_verifies_bytes_before_calling_uploader_directly():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    publish = workflow.split("\n  publish:\n", 1)[1]
    actions = re.findall(
        r"^\s+(?:- )?uses: ([\w./-]+)@([a-f0-9]{40})(?=\s|$)", publish, re.MULTILINE
    )
    # A nested uploader can select the parent composite's Docker image.
    assert [action for action, _sha in actions] == [
        "actions/download-artifact",
        "Living-Proof-Labs/pypi-action/.github/actions/verify-pypi",
        "pypa/gh-action-pypi-publish",
    ]
    assert "checksums: ${{ needs.prepare.outputs.checksums }}" in publish
    assert "packages-dir: pypi-dist/" in publish
