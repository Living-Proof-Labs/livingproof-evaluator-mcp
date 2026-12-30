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
    help="Directory from a verified accepted-review artifact; repeat for each review.",
)
@click.option(
    "--public-run-url",
    help="Explicitly shareable HTTPS run or printable URL; omit to disable launch links.",
)
@click.option(
    "--submission-workflow",
    help="HTTPS GitHub submit-review.yml or GitLab review pipeline URL; omit for draft-only.",
)
@click.option(
    "--gitlab-server-url",
    default=None,
    help="HTTPS origin for a self-managed GitLab server (defaults to https://gitlab.com).",
)
@click.option(
    "--intake-job",
    default=None,
    help="GitLab CI manual intake job name (defaults to submit-review).",
)
def compose_review_run(
    saved_run, output, receipt, public_run_url, submission_workflow, gitlab_server_url, intake_job
):
    """Prepare an AI Agent offer and accepted reviews for Reporter."""
    from .report_reviews import compose

    try:
        compose(
            saved_run,
            output,
            receipt,
            public_run_url=public_run_url,
            submission_workflow=submission_workflow,
            gitlab_server_url=gitlab_server_url,
            intake_job=intake_job,
        )
    except (OSError, ValueError, KeyError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Prepared a report copy at {output}. The saved run was not changed.")


@evaluator_mcp.command("prepare-review-history")
@click.option("--repo", required=True, help="Repository path (owner/name or GitLab group/project).")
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
@click.option("--provider", type=click.Choice(["github", "gitlab"]), default="github")
@click.option("--gitlab-server-url", default="https://gitlab.com")
@click.option("--api-v4-url", default="")
@click.option("--project-id", default="")
@click.option("--default-branch", default="")
@click.option("--intake-job", default="submit-review")
@click.option("--producer-job", default="verify-and-report")
def prepare_review_history(
    repo,
    results_dir,
    output,
    public_report_root,
    submission_workflow,
    original_workflow,
    site_prefix,
    provider,
    gitlab_server_url,
    api_v4_url,
    project_id,
    default_branch,
    intake_job,
    producer_job,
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
            provider=provider,
            gitlab_server_url=gitlab_server_url,
            api_v4_url=api_v4_url,
            project_id=project_id,
            default_branch=default_branch,
            intake_job=intake_job,
            producer_job=producer_job,
        )
    except (OSError, ValueError, KeyError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Prepared review-ready history for {len(ids)} run(s) at {output}.")


@evaluator_mcp.command("prepare-review-ready-history")
@click.option("--repo", required=True, help="Repository path (owner/name or GitLab group/project).")
@click.option("--output", required=True, type=click.Path(file_okay=False, path_type=Path))
@click.option(
    "--fallback-results",
    default="",
    help=(
        "This run's saved Results, used only when no default-branch history exists yet "
        "(for example a pull request in a new repository). Omit to fail instead."
    ),
)
@click.option(
    "--current-results",
    default="",
    help=(
        "Results this workflow run just saved, merged into the completed default-branch "
        "history (or used alone when no history exists yet). Omit to require the history."
    ),
)
@click.option("--history-workflow", default="verify-and-report.yml")
@click.option("--results-prefix", default="livingproof-results-")
@click.option("--limit", default=20, type=click.IntRange(1, 20), show_default=True)
@click.option("--public-report-root", default="")
@click.option("--submission-workflow", default="")
@click.option("--original-workflow", default=".github/workflows/verify-and-report.yml")
@click.option("--site-prefix", default="livingproof-report-site-")
@click.option("--provider", type=click.Choice(["github", "gitlab"]), default="github")
@click.option("--gitlab-server-url", default="https://gitlab.com")
@click.option("--api-v4-url", default="")
@click.option("--project-id", default="")
@click.option("--default-branch", default="")
@click.option("--intake-job", default="submit-review")
@click.option("--producer-job", default="verify-and-report")
def prepare_review_ready_history_command(
    repo,
    output,
    fallback_results,
    current_results,
    history_workflow,
    results_prefix,
    limit,
    public_report_root,
    submission_workflow,
    original_workflow,
    site_prefix,
    provider,
    gitlab_server_url,
    api_v4_url,
    project_id,
    default_branch,
    intake_job,
    producer_job,
):
    """Load the default-branch history, overlay reviews, and attach relative offers."""
    from .review_history import prepare_review_ready_history

    try:
        ids, source = prepare_review_ready_history(
            output,
            repo=repo,
            fallback_results=Path(fallback_results) if fallback_results.strip() else None,
            current_results=Path(current_results) if current_results.strip() else None,
            history_workflow=history_workflow,
            results_prefix=results_prefix,
            limit=limit,
            public_report_root=public_report_root,
            submission_workflow=submission_workflow,
            original_workflow=original_workflow,
            site_prefix=site_prefix,
            provider=provider,
            gitlab_server_url=gitlab_server_url,
            api_v4_url=api_v4_url,
            project_id=project_id,
            default_branch=default_branch,
            intake_job=intake_job,
            producer_job=producer_job,
        )
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Prepared review-ready history for {len(ids)} run(s) from {source} at {output}.")
