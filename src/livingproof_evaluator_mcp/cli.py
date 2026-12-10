# SPDX-License-Identifier: Apache-2.0
"""Discoverable Living Proof command; no evaluation implementation yet."""

from importlib.metadata import version

import click


@click.group(name="evaluator-mcp")
@click.version_option(
    package_name="livingproof-evaluator-mcp", prog_name="livingproof evaluator-mcp"
)
def evaluator_mcp() -> None:
    """MCP evaluator scaffold. Evaluation is not implemented yet."""


@evaluator_mcp.command("status")
def status() -> None:
    """Describe the installed scaffold without contacting a provider."""
    click.echo(f"livingproof-evaluator-mcp {version('livingproof-evaluator-mcp')}: scaffold only")
