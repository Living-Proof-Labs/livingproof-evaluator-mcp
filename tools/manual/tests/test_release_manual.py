# SPDX-License-Identifier: Apache-2.0
"""Test the workflow's last gate against an authenticated main-ref response."""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize(
    ("response", "ref", "token", "expected"),
    [
        ("current", "main", "test-token", "current=true"),
        ("stale", "main", "test-token", "current=false"),
        ("invalid", "main", "test-token", None),
        ("error", "main", "test-token", None),
        ("current", "feature", "test-token", None),
        ("current", "main", "", None),
    ],
)
def test_pages_freshness_uses_authenticated_current_main(
    tmp_path, response, ref, token, expected
):
    workflow = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())
    deploy = workflow["jobs"]["deploy-docs"]
    freshness, publish = deploy["steps"][-2:]
    assert deploy["concurrency"]["cancel-in-progress"] is False
    assert freshness["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert publish["if"] == "steps.freshness.outputs.current == 'true'"

    gh = tmp_path / "gh"
    gh.write_text(
        "#!/usr/bin/env bash\n"
        "set -eu\n"
        'test "$GH_TOKEN" = test-token\n'
        'test "$*" = "api repos/$GITHUB_REPOSITORY/git/ref/heads/main --jq .object.sha"\n'
        'case "$MOCK_RESPONSE" in\n'
        '  current) echo "$GITHUB_SHA";;\n'
        "  stale) echo bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb;;\n"
        "  invalid) echo missing;;\n"
        "  error) exit 1;;\n"
        "esac\n"
    )
    gh.chmod(0o755)
    output = tmp_path / "output"
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "GITHUB_REF": f"refs/heads/{ref}",
        "GITHUB_REPOSITORY": "Living-Proof-Labs/livingproof-evaluator-mcp",
        "GITHUB_SHA": "a" * 40,
        "GITHUB_OUTPUT": str(output),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "GH_TOKEN": token,
        "MOCK_RESPONSE": response,
    }
    result = subprocess.run(["bash", "-c", freshness["run"]], env=env, check=False)
    if expected is None:
        assert result.returncode != 0
        assert not output.exists()
    else:
        assert result.returncode == 0
        assert output.read_text() == expected + "\n"
