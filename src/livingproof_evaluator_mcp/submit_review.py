# SPDX-License-Identifier: Apache-2.0
"""Receive a human-authorized review in the repository that owns the results."""

import json
import os
import re
import shutil
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

if __package__:
    from .gitlab_ci import (
        GITLAB_DEFAULT_INTAKE_JOB,
        GITLAB_INTAKE_PIPELINE_SOURCES,
        PROVIDER_GITLAB,
        GitLabStore,
        detect_provider,
        enrich_job_with_metadata,
        gitlab_job_token_headers,
        valid_gitlab_username,
        validate_gitlab_job,
        validate_gitlab_project_path,
        validate_gitlab_server_url,
    )
    from .review_bundle import decode_bundle
else:
    from gitlab_ci import (
        GITLAB_DEFAULT_INTAKE_JOB,
        GITLAB_INTAKE_PIPELINE_SOURCES,
        PROVIDER_GITLAB,
        GitLabStore,
        detect_provider,
        enrich_job_with_metadata,
        gitlab_job_token_headers,
        valid_gitlab_username,
        validate_gitlab_job,
        validate_gitlab_project_path,
        validate_gitlab_server_url,
    )
    from review_bundle import decode_bundle

WORKFLOW = ".github/workflows/submit-review.yml"
FORMAT = "livingproof-accepted-review/2"
ACCOUNT = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
ID = re.compile(r"[1-9][0-9]*")
DIGEST = re.compile(r"[a-f0-9]{64}")

VERDICTS = frozenset({"PASS", "FAIL", "ADVISORY"})
FIELDS = frozenset({"run_id", "run_sha256", "request_id", "verdict", "rationale"})
BUNDLE_FIELD = "review_bundle"
CLIENT_FIELD = "assisting_client"
CLIENT_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9 ._-]{0,46}[A-Za-z0-9])?")
RUN_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_GITLAB_INPUT_VARS = {
    "run_id": "REVIEW_RUN_ID",
    "run_sha256": "REVIEW_RUN_SHA256",
    "request_id": "REVIEW_REQUEST_ID",
    "verdict": "REVIEW_VERDICT",
    "rationale": "REVIEW_RATIONALE",
    CLIENT_FIELD: "REVIEW_ASSISTING_CLIENT",
    BUNDLE_FIELD: "REVIEW_BUNDLE",
    "dry_run": "REVIEW_DRY_RUN",
}


def _validate_payload(event):
    """Validate shared review fields after the receiver verifies the caller."""
    inputs = event.get("inputs") if isinstance(event, dict) else None
    if (
        not isinstance(inputs, dict)
        or not FIELDS <= inputs.keys() <= FIELDS | {BUNDLE_FIELD, CLIENT_FIELD, "dry_run"}
        or any(not isinstance(value, str) for value in inputs.values())
    ):
        raise ValueError(
            "Send run_id, run_sha256, request_id, verdict, and rationale, plus optional "
            "assisting_client, review_bundle, and dry_run."
        )
    if not RUN_ID.fullmatch(inputs["run_id"]):
        raise ValueError("Use the lowercase UUIDv7 run ID from the Results manifest.")
    if not REQUEST_ID.fullmatch(inputs["request_id"]):
        raise ValueError("Use a request ID of 1–128 letters, numbers, or . _ : - characters.")
    if inputs["verdict"] not in VERDICTS:
        raise ValueError("Choose PASS, FAIL, or ADVISORY.")
    rationale = inputs["rationale"]
    if not (
        rationale.strip()
        and len(rationale) <= 2000
        and all(character.isprintable() or character in "\r\n\t" for character in rationale)
    ):
        raise ValueError("Provide a nonempty rationale of at most 2,000 characters.")
    client = inputs.get(CLIENT_FIELD)
    if client and not CLIENT_NAME.fullmatch(client):
        raise ValueError("Use a plain-text assisting client name of 1–48 characters or omit it.")
    return {
        key: value for key, value in inputs.items() if key in FIELDS or key == "dry_run" or value
    }


def write_receipt(folder, payload):
    encoded_bundle = payload.get(BUNDLE_FIELD)
    files = decode_bundle(encoded_bundle) if encoded_bundle else {}
    target = folder / "submitted-payload.json"
    bundle_folder = folder / "review-bundle"
    if target.exists() or (files and bundle_folder.exists()):
        raise ValueError("A receipt is already present.")
    if files:
        bundle_folder.mkdir()
    try:
        for relative, content in files.items():
            path = bundle_folder / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        with target.open("x", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=True, indent=2)
            handle.write("\n")
    except OSError:
        if files:
            shutil.rmtree(bundle_folder)
        raise


def validated_review(event, *, allow_dry_run=False):
    payload = _validate_payload(event)
    mode = payload.get("dry_run", "false")
    if mode not in {"true", "false"} or (mode == "true" and not allow_dry_run):
        raise ValueError("Use true or false for dry_run; dry runs are not accepted reviews.")
    if not DIGEST.fullmatch(payload["run_sha256"]):
        raise ValueError("Use the lowercase SHA-256 of the exact saved run.json bytes.")
    return payload


def _record_receipt(folder, payload, metadata):
    write_receipt(folder, payload)
    record = {
        **metadata,
        "accepted_at": datetime.now(UTC).isoformat(),
        "payload_sha256": sha256((folder / "submitted-payload.json").read_bytes()).hexdigest(),
    }
    with (folder / "accepted-review.json").open("x", encoding="utf-8") as handle:
        json.dump(record, handle, indent=2)
        handle.write("\n")
    return True


def _accept_validated_event(folder, event, metadata):
    payload = validated_review(event, allow_dry_run=True)
    if payload.get("dry_run") == "true":
        if payload.get(BUNDLE_FIELD):
            decode_bundle(payload[BUNDLE_FIELD])
        return False
    return _record_receipt(folder, payload, metadata)


def receive(context, event, folder):
    repo = context.get("GITHUB_REPOSITORY", "")
    workflow_run_id = context.get("GITHUB_RUN_ID", "")
    actor = context.get("GITHUB_ACTOR", "")
    actor_id = context.get("GITHUB_ACTOR_ID", "")
    if (
        context.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
        or context.get("GITHUB_RUN_ATTEMPT") != "1"
        or context.get("GITHUB_REF") != "refs/heads/main"
        or context.get("GITHUB_WORKFLOW_REF") != f"{repo}/{WORKFLOW}@refs/heads/main"
        or not ID.fullmatch(workflow_run_id)
    ):
        raise ValueError("Use the first dispatch attempt of submit-review.yml on main.")
    if (
        not ID.fullmatch(actor_id)
        or not ACCOUNT.fullmatch(actor)
        or actor != context.get("GITHUB_TRIGGERING_ACTOR")
    ):
        raise ValueError("GitHub must identify the human account that dispatched this review.")

    return _accept_validated_event(
        folder,
        event,
        {
            "format": FORMAT,
            "repository": repo,
            "workflow": WORKFLOW,
            "workflow_run_id": workflow_run_id,
            "actor": actor,
            "actor_id": actor_id,
        },
    )


def gitlab_event_from_env(context):
    """Build a review event dict from GitLab CI pipeline variables."""
    inputs = {}
    for field, env_name in _GITLAB_INPUT_VARS.items():
        if env_name in context:
            inputs[field] = context[env_name]
    return {"inputs": inputs}


def receive_gitlab(
    context,
    event,
    folder,
    *,
    job=None,
    pipeline_jobs=None,
    protected_branches=None,
    intake_job=GITLAB_DEFAULT_INTAKE_JOB,
):
    """Accept an API-dispatched protected default-branch GitLab CI review job."""
    if context.get("GITLAB_CI") != "true":
        raise ValueError("Run GitLab review intake inside a GitLab CI job (GITLAB_CI=true).")
    project_path = validate_gitlab_project_path(context.get("CI_PROJECT_PATH", ""))
    server_url = validate_gitlab_server_url(context.get("CI_SERVER_URL", ""))
    project_id = context.get("CI_PROJECT_ID", "")
    pipeline_id = context.get("CI_PIPELINE_ID", "")
    job_id = context.get("CI_JOB_ID", "")
    default_branch = context.get("CI_DEFAULT_BRANCH", "")
    commit_branch = context.get("CI_COMMIT_BRANCH", "")
    commit_ref = context.get("CI_COMMIT_REF_NAME", "")
    pipeline_source = context.get("CI_PIPELINE_SOURCE", "")
    actor = context.get("GITLAB_USER_LOGIN", "")
    actor_id = context.get("GITLAB_USER_ID", "")
    if (
        context.get("CI_COMMIT_REF_PROTECTED") != "true"
        or pipeline_source not in GITLAB_INTAKE_PIPELINE_SOURCES
        or not default_branch
        or commit_branch != default_branch
        or bool(context.get("CI_COMMIT_TAG"))
        or commit_ref != default_branch
        or not context.get("CI_COMMIT_SHA")
        or context.get("CI_JOB_NAME") != intake_job
        or not ID.fullmatch(project_id)
        or not ID.fullmatch(pipeline_id)
        or not ID.fullmatch(job_id)
    ):
        raise ValueError(
            f"Use an API-created {intake_job} job on the protected default branch in GitLab CI."
        )
    if not ID.fullmatch(actor_id) or not valid_gitlab_username(actor):
        raise ValueError("GitLab must identify the human account that started this review job.")
    for triggering_key in ("GITLAB_TRIGGERING_USER_LOGIN", "CI_TRIGGERING_USER_LOGIN"):
        triggering = context.get(triggering_key)
        if triggering is not None and triggering != actor:
            raise ValueError("GitLab job user does not match the user who triggered this review.")

    validate_gitlab_job(
        job,
        pipeline_jobs,
        project_id=project_id,
        default_branch=default_branch,
        job_name=intake_job,
        require_manual=False,
        allowed_sources=GITLAB_INTAKE_PIPELINE_SOURCES,
        allowed_statuses=frozenset({"running", "success"}),
        expected_job_id=job_id,
        expected_pipeline_id=pipeline_id,
        expected_source=pipeline_source,
        expected_sha=context["CI_COMMIT_SHA"],
        expected_actor=actor,
        expected_actor_id=actor_id,
        check_first_attempt=False,
        require_pipeline_user=True,
        reject_bot=True,
        require_protected=True,
        protected_branches=protected_branches,
    )

    return _accept_validated_event(
        folder,
        event,
        {
            "format": FORMAT,
            "provider": PROVIDER_GITLAB,
            "server_url": server_url,
            "repository": project_path,
            "project_id": project_id,
            "workflow": intake_job,
            "pipeline_id": pipeline_id,
            "workflow_run_id": job_id,
            "actor": actor,
            "actor_id": actor_id,
        },
    )


def main():
    is_gitlab = False
    try:
        is_gitlab = detect_provider(os.environ) == PROVIDER_GITLAB
        if is_gitlab:
            event_path = os.environ.get("REVIEW_EVENT_PATH")
            event = (
                json.loads(Path(event_path).read_bytes())
                if event_path
                else gitlab_event_from_env(os.environ)
            )
            receipt_dir = os.environ.get("REVIEW_RECEIPT_DIR") or os.environ.get("RUNNER_TEMP")
            if not receipt_dir:
                raise ValueError(
                    "Set REVIEW_RECEIPT_DIR to the directory where the receipt should be written."
                )
            intake_job = os.environ.get("REVIEW_INTAKE_JOB") or GITLAB_DEFAULT_INTAKE_JOB
            auth_headers = gitlab_job_token_headers(os.environ)
            store = GitLabStore(
                os.environ["CI_PROJECT_PATH"],
                server_url=os.environ["CI_SERVER_URL"],
                api_v4_url=os.environ.get("CI_API_V4_URL"),
                project_id=os.environ["CI_PROJECT_ID"],
                default_branch=os.environ["CI_DEFAULT_BRANCH"],
                intake_job=intake_job,
                auth_headers=auth_headers,
            )
            store.project_info()
            job = store.fetch_current_job(os.environ["CI_JOB_ID"])
            pipeline_ref = job.get("pipeline")
            if (
                not isinstance(pipeline_ref, dict)
                or str(pipeline_ref.get("id")) != os.environ["CI_PIPELINE_ID"]
            ):
                raise ValueError("GitLab job pipeline ID does not match the running pipeline.")
            pipeline_detail = store.fetch_pipeline(os.environ["CI_PIPELINE_ID"])
            job, _ = enrich_job_with_metadata(job, [], pipeline_detail=pipeline_detail)
            protected_branches = store.fetch_protected_branches()
            accepted = receive_gitlab(
                os.environ,
                event,
                Path(receipt_dir),
                job=job,
                protected_branches=protected_branches,
                intake_job=intake_job,
            )
        else:
            event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
            accepted = receive(os.environ, event, Path(os.environ["RUNNER_TEMP"]))
    except (KeyError, OSError, TypeError, ValueError) as exc:
        raise SystemExit(f"Review submission rejected: {exc}") from exc
    output = (
        os.environ.get("REVIEW_OUTPUT") or os.environ.get("GITHUB_OUTPUT")
        if is_gitlab
        else os.environ.get("GITHUB_OUTPUT")
    )
    if output:
        with open(output, "a", encoding="utf-8") as handle:
            handle.write(f"accepted={'true' if accepted else 'false'}\n")
    if accepted:
        print("Recorded the review submission. The saved run was not changed.")
    else:
        print("Dry run passed authorization and payload validation. No review was recorded.")


if __name__ == "__main__":
    main()
