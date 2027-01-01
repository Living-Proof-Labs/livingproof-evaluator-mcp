# SPDX-License-Identifier: Apache-2.0
"""Bind a mock report handoff to one successful review receiver and its receipt."""

import argparse
import json
import os
import re
from hashlib import sha256
from pathlib import Path

from livingproof_results import rebuild_index, select_latest_snapshot, verify_run

from .gitlab_ci import (
    GITLAB_DEFAULT_INTAKE_JOB,
    GITLAB_DEFAULT_SERVER,
    GITLAB_INTAKE_PIPELINE_SOURCES,
    PROVIDER_GITHUB,
    PROVIDER_GITLAB,
    gitlab_submission_url,
    require_provider,
    validate_gitlab_job,
)
from .report_reviews import _read_receipt, compose
from .review_publication import Store, gh, snapshot
from .submit_review import ID, RUN_ID, WORKFLOW

HANDOFF = "mock-review-handoff-"
PRODUCER = ".github/workflows/verify-and-report.yml"
REPORT = "mock-report-"


def _same_repository(record, repository, repository_id):
    return (
        record.get("id") == repository_id
        and str(record.get("full_name", "")).casefold() == repository.casefold()
    )


def select_handoff(run, artifacts, *, run_id, repository, repository_id):
    """Select an immutable artifact from this exact completed first attempt."""
    actor = run.get("actor") or {}
    trigger = run.get("triggering_actor") or {}
    if (
        type(run_id) is not int
        or run_id < 1
        or run.get("id") != run_id
        or run.get("path") != WORKFLOW
        or run.get("event") != "workflow_dispatch"
        or run.get("head_branch") != "main"
        or run.get("run_attempt") != 1
        or run.get("status") != "completed"
        or run.get("conclusion") != "success"
        or not _same_repository(run.get("repository") or {}, repository, repository_id)
        or not _same_repository(run.get("head_repository") or {}, repository, repository_id)
        or not ID.fullmatch(str(actor.get("id")))
        or actor.get("id") != trigger.get("id")
        or actor.get("login") != trigger.get("login")
    ):
        raise ValueError("The review receiver is not a successful, trusted first attempt on main.")
    matches = [entry for entry in artifacts if entry.get("name") == f"{HANDOFF}{run_id}"]
    if not matches:
        return None  # Dry runs and legacy G1 reviews emit no mock handoff.
    if len(matches) != 1:
        raise ValueError("The review receiver did not produce a unique handoff.")
    (artifact,) = matches
    producer = artifact.get("workflow_run") or {}
    if (
        not ID.fullmatch(str(artifact.get("id")))
        or artifact.get("expired") is not False
        or producer.get("id") != run_id
        or producer.get("repository_id") != repository_id
        or producer.get("head_repository_id") != repository_id
        or producer.get("head_branch") != "main"
        or not run.get("head_sha")
        or producer.get("head_sha") != run["head_sha"]
    ):
        raise ValueError("The review handoff artifact does not belong to its receiver.")
    return artifact


def select_gitlab_handoff(
    job,
    pipeline_jobs=None,
    *,
    job_id,
    project_id,
    default_branch,
    protected_branches=None,
    intake_job=GITLAB_DEFAULT_INTAKE_JOB,
    expected_actor=None,
    expected_actor_id=None,
):
    """Validate a successful API-dispatched GitLab review intake job on a protected branch."""
    validated_job, pipeline, user = validate_gitlab_job(
        job,
        pipeline_jobs,
        project_id=project_id,
        default_branch=default_branch,
        job_name=intake_job,
        require_manual=False,
        allowed_sources=GITLAB_INTAKE_PIPELINE_SOURCES,
        allowed_statuses=frozenset({"success"}),
        expected_job_id=job_id,
        expected_actor=expected_actor,
        expected_actor_id=expected_actor_id,
        check_first_attempt=False,
        require_pipeline_user=True,
        reject_bot=True,
        require_protected=True,
        protected_branches=protected_branches,
    )
    return {
        "id": validated_job["id"],
        "pipeline_id": pipeline["id"],
        "actor": {"id": user["id"], "login": user["username"]},
    }


def _handoff_submission_url(repository, *, provider=PROVIDER_GITHUB, gitlab_server_url=None):
    require_provider(provider)
    if provider == PROVIDER_GITLAB:
        return gitlab_submission_url(
            repository, server_url=gitlab_server_url or GITLAB_DEFAULT_SERVER
        )
    return f"https://github.com/{repository}/actions/workflows/submit-review.yml"


def validate_handoff_receipt(
    folder: Path,
    *,
    receiver,
    repository,
    reviewed_run,
    reviewed_digests,
    provider: str = PROVIDER_GITHUB,
    gitlab_server_url: str | None = None,
    intake_job: str | None = None,
):
    """Authenticate receipt identity and checksum before composing a successor."""
    require_provider(provider)
    url = _handoff_submission_url(
        repository, provider=provider, gitlab_server_url=gitlab_server_url
    )
    meta, payload, _ = _read_receipt(
        folder,
        reviewed_run,
        reviewed_digests,
        url,
        gitlab_server_url=gitlab_server_url,
        intake_job=intake_job,
    )
    if (
        meta["workflow_run_id"] != str(receiver["id"])
        or meta["actor_id"] != str(receiver["actor"]["id"])
        or meta["actor"] != receiver["actor"]["login"]
    ):
        raise ValueError("The review receipt identity does not match the receiver.")
    if provider == PROVIDER_GITLAB and (
        "pipeline_id" not in receiver or meta.get("pipeline_id") != str(receiver["pipeline_id"])
    ):
        raise ValueError("The review receipt pipeline ID does not match the receiver.")
    return payload


def check_revision(
    original,
    current,
    receipt,
    *,
    receiver,
    repository,
    provider: str = PROVIDER_GITHUB,
    gitlab_server_url: str | None = None,
    intake_job: str | None = None,
):
    """Check that a receipt is eligible; return None if it was already applied."""
    require_provider(provider)
    first = verify_run(original)
    latest = verify_run(current)
    first_revision = first.manifest.get("revision", 1)
    revision = latest.manifest.get("revision", 1)
    if (
        first_revision != 1
        or first.id != latest.id
        or revision < 1
        or (revision == 1 and original != current)
    ):
        raise ValueError("The review needs a verified original and latest revision of one run.")
    digests = {sha256((root / "run.json").read_bytes()).hexdigest() for root in (original, current)}
    record = "accepted-review.json"
    metadata = json.loads((receipt / record).read_bytes())
    # On replay the reviewer may have keyed to the predecessor, no longer the
    # current manifest. Accept that digest only for the same retained payload.
    payload = json.loads((receipt / "submitted-payload.json").read_bytes())
    request = payload.get("request_id")
    if isinstance(request, str):
        token = sha256(request.encode()).hexdigest()
        prefix = f"evaluators/human-review-{token[:32]}/output"
        relative = f"{prefix}/human-review.json"
        if relative in {artifact.path for artifact in latest.artifacts}:
            previous = json.loads((current / relative).read_bytes())
            actor = previous["accepted_by"]
            if (
                actor.get("provider", PROVIDER_GITHUB) != metadata.get("provider", PROVIDER_GITHUB)
                or actor.get("server_url", "") != metadata.get("server_url", "")
                or actor["actor_id"] != metadata.get("actor_id")
                or actor["payload_sha256"] != metadata.get("payload_sha256")
            ):
                raise ValueError("A different review already claims that request ID.")
            validate_handoff_receipt(
                receipt,
                receiver=receiver,
                repository=repository,
                reviewed_run=first.id,
                reviewed_digests={previous["review"]["run_sha256"]},
                provider=provider,
                gitlab_server_url=gitlab_server_url,
                intake_job=intake_job,
            )
            return None
    validate_handoff_receipt(
        receipt,
        receiver=receiver,
        repository=repository,
        reviewed_run=first.id,
        reviewed_digests=digests,
        provider=provider,
        gitlab_server_url=gitlab_server_url,
        intake_job=intake_job,
    )
    return revision + 1


def compose_mock_revision(
    original,
    current,
    output,
    receipt,
    *,
    receiver,
    repository,
    public_run_url=None,
    provider: str = PROVIDER_GITHUB,
    gitlab_server_url: str | None = None,
    intake_job: str | None = None,
):
    """Pass a new verified receipt to Verifier; return None for an exact replay."""
    require_provider(provider)
    revision = check_revision(
        original,
        current,
        receipt,
        receiver=receiver,
        repository=repository,
        provider=provider,
        gitlab_server_url=gitlab_server_url,
        intake_job=intake_job,
    )
    if revision is None:
        return None
    compose(
        original,
        output,
        [receipt],
        revision=revision,
        previous_run=current if revision > 2 else None,
        public_run_url=public_run_url,
        submission_workflow=_handoff_submission_url(
            repository, provider=provider, gitlab_server_url=gitlab_server_url
        ),
        gitlab_server_url=gitlab_server_url if provider == PROVIDER_GITLAB else None,
        intake_job=intake_job if provider == PROVIDER_GITLAB else None,
    )
    return revision


def snapshot_artifacts(artifacts, *, workflow_runs, run_id, repository, repository_id):
    """Keep only canonical artifacts from successful, same-repo main producers."""
    if not RUN_ID.fullmatch(run_id):
        raise ValueError("Expected the canonical UUIDv7 of the mock run.")
    pattern = re.compile(rf"livingproof-results-{run_id}-r([1-9][0-9]*)")
    paired = {
        (artifact["workflow_run"]["id"], artifact["name"])
        for artifact in artifacts
        if artifact.get("workflow_run") and artifact.get("expired") is False
    }
    for artifact in artifacts:
        match = pattern.fullmatch(artifact["name"])
        if not match or artifact.get("expired") is not False:
            continue
        rank = int(match[1])
        identity = artifact.get("workflow_run") or {}
        action_run = identity.get("id")
        run = workflow_runs(action_run) if action_run else {}
        if (
            run.get("id") != action_run
            or run.get("path") != PRODUCER
            or run.get("event")
            not in ({"push", "workflow_dispatch"} if rank == 1 else {"workflow_run"})
            or run.get("head_branch") != "main"
            or run.get("status") != "completed"
            or run.get("conclusion") != "success"
            or not _same_repository(run.get("repository") or {}, repository, repository_id)
            or not _same_repository(run.get("head_repository") or {}, repository, repository_id)
            or identity.get("repository_id") != repository_id
            or identity.get("head_repository_id") != repository_id
            or identity.get("head_branch") != "main"
            or not run.get("head_sha")
            or identity.get("head_sha") != run["head_sha"]
        ):
            continue
        if rank > 1 and (action_run, f"{REPORT}{run_id}-r{rank}") not in paired:
            raise ValueError("The successor Results has no retained report from its producer.")
        yield rank, artifact


def load_mock_snapshots(store, artifacts, *, workflow_runs, run_id, repository_id, downloads):
    """Verify archive manifests, then select the original and current snapshot."""
    verified = {}
    for revision, artifact in snapshot_artifacts(
        artifacts,
        workflow_runs=workflow_runs,
        run_id=run_id,
        repository=store.repo,
        repository_id=repository_id,
    ):
        folder = downloads / str(artifact["id"])
        store.fetch(artifact, folder)
        saved = folder / "runs" / run_id
        state = snapshot(saved)
        if (state.run_id, state.revision) != (run_id, revision):
            raise ValueError("Mock Results artifact name does not match its verified manifest.")
        verified[state] = saved
    if not verified:
        return None  # This is not a saved run owned by the standard mock workflow.
    first = select_latest_snapshot(run_id, (state for state in verified if state.revision == 1))
    latest = select_latest_snapshot(run_id, verified)
    return verified[first], verified[latest]


def write_outputs(**values):
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as handle:
        handle.writelines(f"{name}={value}\n" for name, value in values.items())


def repository_run(store, run_id):
    if run_id not in store.runs:
        store.runs[run_id] = json.loads(gh("api", f"repos/{store.repo}/actions/runs/{run_id}"))
    return store.runs[run_id]


def _receipt_run_id(receipt):
    run_id = json.loads((receipt / "submitted-payload.json").read_bytes())["run_id"]
    if not RUN_ID.fullmatch(run_id):
        raise ValueError("Expected the canonical UUIDv7 in the review handoff.")
    return run_id


def _find_run(store, receipt, folder):
    run_id = _receipt_run_id(receipt)
    originals = list(store.artifacts(f"livingproof-results-{run_id}-r1"))

    def provider(key):
        return repository_run(store, key)

    repo_id = int(os.environ["GITHUB_REPOSITORY_ID"])
    if not list(
        snapshot_artifacts(
            originals,
            workflow_runs=provider,
            run_id=run_id,
            repository=store.repo,
            repository_id=repo_id,
        )
    ):
        return None
    return load_mock_snapshots(
        store,
        list(store.artifacts()),
        workflow_runs=provider,
        run_id=run_id,
        repository_id=repo_id,
        downloads=folder,
    )


def route(store, receipt, work):
    """Select the mock route and check its save boundary before receipt transfer."""
    snapshots = _find_run(store, receipt, work)
    if snapshots is None:
        return
    receiver = {
        "id": int(os.environ["GITHUB_RUN_ID"]),
        "actor": {"id": int(os.environ["GITHUB_ACTOR_ID"]), "login": os.environ["GITHUB_ACTOR"]},
    }
    check_revision(*snapshots, receipt, receiver=receiver, repository=store.repo)
    write_outputs(mock="true")


def consume(store, work, output):
    """Re-read the current Results snapshot inside the report workflow queue."""
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
    upstream = event["workflow_run"]["id"]
    receiver = repository_run(store, upstream)
    listing = f"repos/{store.repo}/actions/runs/{upstream}/artifacts?per_page=100"
    artifacts = [
        item
        for page in json.loads(gh("api", listing, "--paginate", "--slurp"))
        for item in page["artifacts"]
    ]
    artifact = select_handoff(
        receiver,
        artifacts,
        run_id=upstream,
        repository=store.repo,
        repository_id=int(os.environ["GITHUB_REPOSITORY_ID"]),
    )
    if artifact is None:
        return
    receipt = work / "receipt"
    store.fetch(artifact, receipt)
    snapshots = _find_run(store, receipt, work / "input")
    if snapshots is None:
        raise ValueError("The trusted mock original is no longer available.")
    run_id = _receipt_run_id(receipt)
    revision = compose_mock_revision(
        *snapshots, output / "runs" / run_id, receipt, receiver=receiver, repository=store.repo
    )
    if revision is not None:
        rebuild_index(output)
        write_outputs(snapshot=f"{run_id}-r{revision}", run_id=run_id, revision=revision)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["route", "consume"])
    parser.add_argument("--work", required=True, type=Path)
    parser.add_argument("--data", required=True, type=Path)
    args = parser.parse_args()
    store = Store(os.environ["GITHUB_REPOSITORY"])
    if args.mode == "route":
        route(store, args.data, args.work)
    else:
        consume(store, args.work, args.data)


if __name__ == "__main__":
    main()
