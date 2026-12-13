# SPDX-License-Identifier: Apache-2.0
from importlib.metadata import entry_points, version

from click.testing import CliRunner
from livingproof.cli import main

from livingproof_evaluator_mcp.cli import evaluator_mcp


def test_discovery_through_umbrella_cli():
    entries = entry_points(group="livingproof.commands", name="evaluator-mcp")
    assert len(entries) == 1
    assert entries["evaluator-mcp"].load() is evaluator_mcp

    runner = CliRunner()
    listing = runner.invoke(main, ["--help"])
    assert listing.exit_code == 0, listing.output
    assert "evaluator-mcp" in listing.output
    result = runner.invoke(main, ["evaluator-mcp", "--help"])
    assert result.exit_code == 0, result.output
    assert "Prepare human-assisted evaluation reports" in result.output


def test_status_and_version_never_evaluate():
    runner = CliRunner()
    status = runner.invoke(main, ["evaluator-mcp", "status"])
    assert status.exit_code == 0, status.output
    assert "offline report composition" in status.output
    identity = runner.invoke(main, ["evaluator-mcp", "--version"])
    assert identity.exit_code == 0, identity.output
    assert version("livingproof-evaluator-mcp") in identity.output
    unsupported = runner.invoke(main, ["evaluator-mcp", "evaluate"])
    assert unsupported.exit_code == 2
    assert "No such command" in unsupported.output
