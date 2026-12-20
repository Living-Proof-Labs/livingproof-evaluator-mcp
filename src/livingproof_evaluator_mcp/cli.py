# SPDX-License-Identifier: Apache-2.0
"""Living Proof commands for a human-assisted evaluator."""

from importlib.metadata import version
from pathlib import Path

import click


@click.group(name="evaluator-mcp")
@click.version_option(
    package_name="livingproof-evaluator-mcp", prog_name="livingproof evaluator-mcp"
)
def evaluator_mcp() -> None:
    """Prepare human-assisted evaluation reports without rerunning a robot."""


@evaluator_mcp.command("status")
def status() -> None:
    """Describe the installed evaluator without contacting a provider."""
    click.echo(
        f"livingproof-evaluator-mcp {version('livingproof-evaluator-mcp')}: offline report composition"
    )


@evaluator_mcp.command("receive-review")
def receive_review() -> None:
    """Accept one dispatched human review and write its receipt in the owning repository.

    Reads the workflow_dispatch event and GitHub caller metadata from the runner
    environment. The receipt stays in the repository that ran the workflow.
    """
    from .submit_review import main

    main()


@evaluator_mcp.command("compose-review-run")
@click.option(
    "--run",
    "saved_run",
    required=True,
    type=click.Path(exists=True, file_okay=False, path_type=Path),
)
@click.option("--output", required=True, type=click.Path(file_okay=False, path_type=Path))
@click.option(
    "--receipt",
    multiple=True,
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    help="Directory from a verified accepted-review workflow artifact; repeat for each review.",
)
@click.option(
    "--public-run-url",
    help="Explicitly shareable HTTPS run or printable URL; omit to disable launch links.",
)
@click.option(
    "--submission-workflow",
    help="GitHub URL for the report owner's submit-review.yml; omit for draft-only review.",
)
def compose_review_run(saved_run, output, receipt, public_run_url, submission_workflow):
    """Prepare an AI Agent offer and accepted reviews for Reporter."""
    from .report_reviews import compose

    try:
        compose(
            saved_run,
            output,
            receipt,
            public_run_url=public_run_url,
            submission_workflow=submission_workflow,
        )
    except (OSError, ValueError, KeyError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Prepared a report copy at {output}. The saved run was not changed.")


@evaluator_mcp.command("prepare-review-history")
@click.option("--repo", required=True, help="GitHub repository (owner/name) owning the results.")
@click.option(
    "--results-dir",
    required=True,
    type=click.Path(exists=True, file_okay=False, path_type=Path),
)
@click.option("--output", required=True, type=click.Path(file_okay=False, path_type=Path))
@click.option("--public-report-root", default="")
@click.option("--submission-workflow", default="")
@click.option("--original-workflow", default=".github/workflows/verify-and-report.yml")
@click.option("--site-prefix", default="livingproof-report-site-")
def prepare_review_history(
    repo,
    results_dir,
    output,
    public_report_root,
    submission_workflow,
    original_workflow,
    site_prefix,
):
    """Overlay stacked review revisions, attach the AI Agent offer, and assemble history."""
    from .review_history import prepare_history

    try:
        ids = prepare_history(
            results_dir,
            output,
            repo=repo,
            public_report_root=public_report_root,
            submission_workflow=submission_workflow,
            original_workflow=original_workflow,
            site_prefix=site_prefix,
        )
    except (OSError, ValueError, KeyError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Prepared review-ready history for {len(ids)} run(s) at {output}.")
