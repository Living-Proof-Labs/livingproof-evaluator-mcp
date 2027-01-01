# SPDX-License-Identifier: Apache-2.0
"""Compose a report input from an immutable saved run and trusted review receipts."""

import json
import re
import shutil
from datetime import UTC, datetime
from hashlib import sha256
from importlib.metadata import version
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from livingproof_results import Run
from livingproof_results.run import (
    ROLE_EVALUATOR_OUTPUT,
    ROLE_EVALUATOR_RESULT,
    ROLE_REVIEW_INSTRUCTIONS,
    media_type_for,
    write_json_atomic,
)

from .gitlab_ci import (
    GITLAB_DEFAULT_INTAKE_JOB,
    PROVIDER_GITHUB,
    PROVIDER_GITLAB,
    parse_submission_url,
    valid_gitlab_job_name,
    valid_gitlab_username,
)
from .results_advisory import _manifest_bytes, _unique_object
from .review_bundle import decode_bundle
from .submit_review import ACCOUNT, ID, WORKFLOW, validated_review
from .submit_review import FORMAT as SUBMISSION_FORMAT

OFFER = "ai-agent"
RESULT_FORMAT = "livingproof-evaluator-result/2.0.0"
GUIDE = "review-instructions-v3.md"
GITLAB_GUIDE = "review-instructions-gitlab-v1.md"


# Closed compatibility mapping for names already stored in historical receipts.
# It does not restrict intake; new clients supply their own name.
_LEGACY_CLIENT_LABELS = {"chatgpt": "ChatGPT", "antigravity": "Antigravity Remote"}


def _display_client(name: str) -> str:
    return _LEGACY_CLIENT_LABELS.get(name, name[:1].upper() + name[1:])


def _review_guide(workflow_url, *, gitlab_server_url=None):
    guide_file = GUIDE
    if workflow_url is None:
        destination = "This report does not specify a submission workflow. Prepare a draft only."
    else:
        target = parse_submission_url(workflow_url, gitlab_server_url=gitlab_server_url)
        if target["provider"] == PROVIDER_GITLAB:
            guide_file = GITLAB_GUIDE
            destination = (
                f"Submit to [the report owner's GitLab review pipeline]({workflow_url}) "
                "on the protected default branch."
            )
        else:
            destination = (
                f"Submit to [the report owner's review workflow]({workflow_url}) on `main`."
            )
    return (
        files("livingproof_evaluator_mcp")
        .joinpath(guide_file)
        .read_text(encoding="utf-8")
        .replace("@@DESTINATION@@", destination)
        .encode()
    )


def _public_url(url: str | None, run_id: str) -> str | None:
    if url is None:
        return None
    if any(c.isspace() or c == "\\" for c in url):
        raise ValueError("Use an explicitly shareable HTTPS run or printable URL for this run.")
    if url in (f"run/{run_id}/", f"print/{run_id}/"):
        return url
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or not parsed.path.endswith((f"/run/{run_id}/", f"/print/{run_id}/"))
    ):
        raise ValueError("Use an explicitly shareable HTTPS run or printable URL for this run.")
    return url


def _read_receipt(
    folder: Path,
    run_id: str,
    reviewed_digests: set[str],
    submission_workflow,
    *,
    gitlab_server_url=None,
    intake_job=None,
):
    # Callers must select a verified CI artifact. Digests alone do not
    # authenticate the source of a local receipt.
    meta = json.loads(
        (folder / "accepted-review.json").read_bytes(), object_pairs_hook=_unique_object
    )
    raw = (folder / "submitted-payload.json").read_bytes()
    if not isinstance(meta, dict) or meta.get("payload_sha256") != sha256(raw).hexdigest():
        raise ValueError("Review receipt provenance or payload checksum does not match.")
    if not ID.fullmatch(str(meta.get("workflow_run_id"))):
        raise ValueError("Review receipt is missing a valid workflow run ID.")
    event = {"inputs": json.loads(raw, object_pairs_hook=_unique_object)}
    if not submission_workflow:
        raise ValueError("Configure the report owner's submission workflow to attach a receipt.")
    target = parse_submission_url(submission_workflow, gitlab_server_url=gitlab_server_url)
    if target["provider"] == PROVIDER_GITLAB:
        expected_job = intake_job or GITLAB_DEFAULT_INTAKE_JOB
        pinned_pipeline = target.get("pipeline_id")
        workflow = meta.get("workflow")
        actor = meta.get("actor")
        if (
            meta.get("format") != SUBMISSION_FORMAT
            or meta.get("provider") != PROVIDER_GITLAB
            or meta.get("server_url") != target["server_url"]
            or not isinstance(meta.get("repository"), str)
            or meta["repository"].casefold() != target["repository"].casefold()
            or not isinstance(workflow, str)
            or not valid_gitlab_job_name(workflow)
            or workflow != expected_job
            or not ID.fullmatch(str(meta.get("project_id")))
            or not ID.fullmatch(str(meta.get("pipeline_id")))
            or (pinned_pipeline is not None and str(meta.get("pipeline_id")) != pinned_pipeline)
            or not isinstance(actor, str)
            or not valid_gitlab_username(actor)
            or not ID.fullmatch(str(meta.get("actor_id")))
        ):
            raise ValueError("Review receipt is not from the configured submission workflow.")
    else:
        if (
            meta.get("provider", PROVIDER_GITHUB) != PROVIDER_GITHUB
            or meta.get("format") != SUBMISSION_FORMAT
            or str(meta.get("repository")).casefold() != target["repository"].casefold()
            or meta.get("workflow") != WORKFLOW
            or not ACCOUNT.fullmatch(str(meta.get("actor") or ""))
            or not ID.fullmatch(str(meta.get("actor_id")))
        ):
            raise ValueError("Review receipt is not from the configured submission workflow.")
    payload = validated_review(event)
    if payload["run_id"] != run_id:
        raise ValueError("Review receipt belongs to another saved run.")
    if payload["run_sha256"] not in reviewed_digests:
        raise ValueError("Review receipt does not match the reviewed run.json bytes.")
    if "accepted_at" not in meta:
        raise ValueError("Acceptance timestamp is missing.")
    accepted_at = datetime.fromisoformat(str(meta["accepted_at"]))
    if accepted_at.tzinfo is None:
        raise ValueError("Acceptance timestamp must include a timezone.")
    return meta, payload, accepted_at.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _evaluator_version(package_version: str) -> str:
    # Hatch can emit an untagged fallback such as 0.1.dev1; Results needs SemVer.
    core, separator, development = package_version.partition(".dev")
    if re.fullmatch(r"\d+\.\d+", core):
        core += ".0"
    return f"{core}-dev.{development}" if separator else core


def _result(evaluator_id, title, purpose, details, timestamp, source_digest, facts=()):
    release = _evaluator_version(version("livingproof-evaluator-mcp"))
    return {
        "format": RESULT_FORMAT,
        "evaluator": {
            "id": evaluator_id,
            "version": release,
            "execution": "deterministic",
            "display_name": title,
            "publisher": "Living Proof Labs",
            "icon": '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
            '<path d="M4 4h16v12H9l-5 4z" fill="none" stroke="currentColor"/></svg>',
        },
        "inputs": [
            {
                "role": "source-run",
                "uri": "evaluators/ai-agent/output/source-run.json",
                "sha256": source_digest,
            }
        ],
        "timestamps": {"started_at": timestamp, "completed_at": timestamp},
        "descriptor": {
            "title": title,
            "purpose": purpose,
            "version": release,
            "kind": "Human review",
            "source": "Living Proof Labs",
            "tier": "observation",
            "findings": [],
            "details_copy": details,
            "facts": [
                {"state": "setting", "label": label, "detail": value} for label, value in facts
            ],
        },
    }


def _record(
    stage,
    manifest,
    evaluator_id,
    result,
    output,
    verdict="INCONCLUSIVE",
    *,
    bundle=None,
    participation=None,
):
    if any(entry["id"] == evaluator_id for entry in manifest["evaluators"]):
        raise ValueError("The saved run already has this evaluator ID.")
    prefix = f"evaluators/{evaluator_id}/"
    result_path = prefix + "result.json"
    payloads = {result_path: (json.dumps(result, indent=2) + "\n").encode()}
    payloads.update({prefix + "output/" + str(path): data for path, data in output.items()})
    titles = {
        GUIDE: (
            "Review instructions",
            "How to review this run and approve an exact submission.",
        ),
        "offer.json": (
            "AI review options",
            "The public run link used to open an AI review.",
        ),
        "source-run.json": (
            "Original run manifest",
            "The saved run metadata before reviews.",
        ),
        "human-review.json": (
            "Human review record",
            "The approved evaluation and reviewer identity.",
        ),
    }
    declared = []
    for relative, data in payloads.items():
        target = stage / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as handle:
            handle.write(data)
        if relative == result_path:
            title, description = (
                f"{result['descriptor']['title']} result",
                result["descriptor"]["purpose"],
            )
            role = ROLE_EVALUATOR_RESULT
        else:
            name = relative.removeprefix(prefix + "output/")
            title, description = titles.get(
                name,
                (Path(name).name, "File submitted with the approved human evaluation."),
            )
            role = (
                ROLE_REVIEW_INSTRUCTIONS
                if evaluator_id == OFFER and name == GUIDE
                else ROLE_EVALUATOR_OUTPUT
            )
        file = {
            "path": relative,
            "role": role,
            "title": title,
            "description": description,
        }
        if bundle is not None:
            declared.append(file)
        else:
            manifest["artifacts"].append(
                {
                    **file,
                    "producer": evaluator_id,
                    "size_bytes": len(data),
                    "sha256": sha256(data).hexdigest(),
                    "media_type": media_type_for(relative),
                }
            )
    evaluator = {
        "id": evaluator_id,
        "version": result["evaluator"]["version"],
        "title": result["descriptor"]["title"],
    }
    # An instructional offer carries no verdict at all.
    if verdict is not None:
        evaluator["verdict"] = verdict
    evaluator.update({"grading": "none", "result_format": RESULT_FORMAT})
    if participation is not None:
        evaluator["participation"] = participation
    if bundle is not None:
        bundle.append({"evaluator": evaluator, "files": declared})
    else:
        manifest["evaluators"].append(evaluator)


def _automated_verdict(manifest):
    """The original automated grade: stored on graded revisions, else the verdict."""
    return manifest.get("automated_verdict", manifest["verdict"])


def keeps_original_evidence(source, candidate) -> bool:
    """True when a revision keeps the original run's automated grade and evidence.

    The overall ``verdict`` of a revision may differ from the original once an
    approved grading review counts, so it is not compared. What must stay intact
    is the original automated verdict (``automated_verdict`` when stored) and
    every original artifact and evaluator row.
    """
    manifest = candidate.manifest
    original = source.manifest
    return (
        candidate.id == source.id
        and _automated_verdict(manifest) == original["verdict"]
        and manifest["artifacts"][: len(original["artifacts"])] == original["artifacts"]
        and manifest["evaluators"][: len(original["evaluators"])] == original["evaluators"]
        and all(
            candidate.path(artifact).read_bytes() == source.path(artifact).read_bytes()
            for artifact in source.artifacts
        )
    )


def _snapshot_base(source, source_bytes, previous_run, revision):
    if previous_run is None:
        if revision not in (None, 2):
            raise ValueError("The original run can only produce revision 2.")
        return source
    previous = Run(
        previous_run,
        json.loads(_manifest_bytes(previous_run / "run.json"), object_pairs_hook=_unique_object),
    ).verify()
    manifest = previous.manifest
    prior_revision = manifest.get("revision", 1)
    if (
        revision is None
        or prior_revision < 2
        or revision != prior_revision + 1
        or not keeps_original_evidence(source, previous)
        or previous.path(
            previous.artifact(f"evaluators/{OFFER}/output/source-run.json")
        ).read_bytes()
        != source_bytes
    ):
        raise ValueError("The prior revision does not continue the same verified original run.")
    return previous


def compose(
    run_folder: Path,
    output: Path,
    receipts=(),
    *,
    public_run_url=None,
    submission_workflow=None,
    revision=None,
    previous_run=None,
    gitlab_server_url=None,
    intake_job=None,
):
    """Write a separate verified Results run for Reporter; never change the source."""
    if (
        output.exists()
        or output.is_symlink()
        or output.resolve().is_relative_to(run_folder.resolve())
    ):
        raise ValueError("Choose a new output folder outside the saved run.")
    if previous_run is not None and (
        previous_run.is_symlink() or output.resolve().is_relative_to(previous_run.resolve())
    ):
        raise ValueError("Choose an output outside the prior revision.")
    if run_folder.is_symlink():
        raise ValueError("Use the saved run folder directly, not a symbolic link.")
    source_bytes = _manifest_bytes(run_folder / "run.json")
    source = Run(run_folder, json.loads(source_bytes, object_pairs_hook=_unique_object)).verify()
    source_digest = sha256(source_bytes).hexdigest()
    share_url = _public_url(public_run_url, source.id)
    instructions = _review_guide(submission_workflow, gitlab_server_url=gitlab_server_url)
    base = _snapshot_base(source, source_bytes, previous_run, revision)
    # The reviewer may have used the original evidence manifest or the live,
    # verified predecessor. Keep the receipt bound to the exact bytes they read.
    reviewed_manifests = {source_digest: source_bytes}
    if previous_run is not None:
        previous_bytes = _manifest_bytes(previous_run / "run.json")
        reviewed_manifests[sha256(previous_bytes).hexdigest()] = previous_bytes
    accepted = [
        _read_receipt(
            folder,
            source.id,
            set(reviewed_manifests),
            submission_workflow,
            gitlab_server_url=gitlab_server_url,
            intake_job=intake_job,
        )
        for folder in receipts
    ]
    request_ids = [payload["request_id"] for _, payload, _ in accepted]
    if revision is not None and (
        type(revision) is not int
        or revision < 2
        or len(accepted) != 1
        or source.manifest.get("revision", 1) != 1
    ):
        raise ValueError(
            "A successor needs an original run, an accepted review, and revision >= 2."
        )
    if len(set(request_ids)) != len(request_ids):
        raise ValueError("Use exactly one accepted receipt per review request ID.")
    if any(entry["id"] == OFFER for entry in source.manifest["evaluators"]):
        raise ValueError("Use the original Results run, not a previously composed copy.")

    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as tmp:
        stage = Path(tmp) / "run"
        stage.mkdir()
        manifest = json.loads(json.dumps(base.manifest))
        additions = [] if revision is not None else None
        if additions is None:
            # A display-only preview includes an offer but does not create a
            # saved revision. Accepted review publication uses Verifier below.
            for artifact in base.artifacts:
                target = stage / artifact.path
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(base.path(artifact), target)

        if previous_run is None:
            _record(
                stage,
                manifest,
                OFFER,
                _result(
                    OFFER,
                    "AI Agent",
                    "Evaluate this saved run with an AI assistant.",
                    f"Required before submitting: read {GUIDE}, decode and inspect the MCAP "
                    "directly when it is primary evidence, and show the exact review to the "
                    "user for explicit approval.",
                    manifest["started_at"],
                    source_digest,
                    (("Review guide", f"Open Files → {GUIDE} for evidence and approval steps."),),
                ),
                {
                    GUIDE: instructions,
                    "offer.json": json.dumps({"run_url": share_url}).encode(),
                    "source-run.json": source_bytes,
                },
                bundle=additions,
                participation="instructional",
                verdict=None,
            )
        for meta, payload, accepted_at in accepted:
            actor = meta["actor"]
            reported_client = payload.get("assisting_client")
            provider = _display_client(reported_client) if reported_client else "Not recorded"
            title = f"{actor} + {provider}" if reported_client else f"{actor} · Human review"
            submitter_label = (
                "GitLab submitter"
                if meta.get("provider") == PROVIDER_GITLAB
                else "GitHub submitter"
            )
            token = sha256(payload["request_id"].encode()).hexdigest()
            evaluator_id = f"human-review-{token[:32]}"
            attachments = (
                decode_bundle(payload["review_bundle"]) if payload.get("review_bundle") else {}
            )
            details = payload["rationale"]
            # The shared descriptor is plain text. Retain the full unmodified
            # rationale separately even when its rendering requires normalization.
            display = " ".join(details.translate(str.maketrans({"<": "‹", ">": "›"})).split())
            result = _result(
                evaluator_id,
                title,
                "Human evaluation of the saved run.",
                (display[:999] + "…" if len(display) > 1000 else display),
                accepted_at,
                source_digest,
                (
                    (submitter_label, actor),
                    ("Assisting client (reported)", provider),
                    ("Submitted verdict", payload["verdict"]),
                ),
            )
            reviewed_digest = payload["run_sha256"]
            reviewed_output = {}
            if reviewed_digest != source_digest:
                name = "reviewed-run.json"
                reviewed_output[name] = reviewed_manifests[reviewed_digest]
                result["inputs"].append(
                    {
                        "role": "reviewed-run",
                        "uri": f"evaluators/{evaluator_id}/output/{name}",
                        "sha256": reviewed_digest,
                    }
                )
            _record(
                stage,
                manifest,
                evaluator_id,
                result,
                {
                    "human-review.json": (
                        json.dumps(
                            {
                                "review": {
                                    k: v for k, v in payload.items() if k != "review_bundle"
                                },
                                "accepted_by": meta,
                                "source_run_sha256": source_digest,
                            },
                            indent=2,
                        )
                        + "\n"
                    ).encode(),
                    **reviewed_output,
                    **{"bundle/" + str(path): data for path, data in attachments.items()},
                },
                verdict=payload["verdict"] if payload["verdict"] != "ADVISORY" else "INCONCLUSIVE",
                bundle=additions,
                # Approved PASS/FAIL receipts from the configured workflow grade
                # the revision; ADVISORY receipts are recorded without grading.
                participation="advisory" if payload["verdict"] == "ADVISORY" else "grading",
            )
        if additions is not None:
            from livingproof_verifier.update_evaluator import grade_revision

            bundle_index = stage / "bundle.json"
            write_json_atomic(bundle_index, additions)
            # Verifier owns the revision grade: the lowest of the original
            # automated verdict and every approved grading review.
            successor = grade_revision(base.folder, bundle_index, output)
            predecessor = sha256((base.folder / "run.json").read_bytes()).hexdigest()
            if successor.manifest.get(
                "predecessor_sha256"
            ) != predecessor or not keeps_original_evidence(source, successor):
                shutil.rmtree(output)
                raise ValueError("The graded revision did not keep the original run intact.")
            return
        Run(stage, manifest).verify()
        write_json_atomic(stage / "run.json", manifest)
        stage.rename(output)
