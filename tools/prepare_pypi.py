# SPDX-License-Identifier: Apache-2.0
"""Authenticate an exact normal MCP release and stage its original Python bytes."""

import argparse
import email
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import time
import zipfile
from pathlib import Path

REPO = "Living-Proof-Labs/livingproof-evaluator-mcp"
SOURCE_WORKFLOW = ".github/workflows/release.yml"
RECEIVER = ".github/workflows/publish-pypi.yml"
PUBLISH_STEP = "Attach assets and publish the draft"
BASE = "livingproof_evaluator_mcp"
ID = re.compile(r"[1-9][0-9]{0,19}")
SHA = re.compile(r"[a-f0-9]{40}")
TAG = re.compile(r"v(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}")
STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
# GitHub can report a finished job with an empty step list for minutes (#123).
STEPS_WAIT_ENV = "PYPI_JOB_STEPS_WAIT_SECONDS"
STEPS_WAIT_DEFAULT = 300.0
STEPS_POLL_SECONDS = 10
FINAL_STEP = "Complete job"


def require(value, message):
    if not value:
        raise ValueError(message)


def run(*args):
    return subprocess.check_output(args, text=True, timeout=30).strip()


def api(path):
    return json.loads(run("gh", "api", f"repos/{REPO}/{path}"))


def git(*args):
    return run("git", *args)


def one(items, name):
    selected = [item for item in items if item.get("name") == name]
    require(len(selected) == 1, f"Expected exact job, step or asset: {name}")
    return selected[0]


def successful(item):
    return item.get("status") == "completed" and item.get("conclusion") == "success"


def steps_wait_seconds(value=None):
    text = os.environ.get(STEPS_WAIT_ENV, "") if value is None else str(value)
    try:
        seconds = float(text) if text else STEPS_WAIT_DEFAULT
    except ValueError:
        seconds = -1.0
    require(0 <= seconds <= 600, f"{STEPS_WAIT_ENV} must be between 0 and 600 seconds")
    return seconds


def steps_settled(job):
    """True once GitHub has indexed the publish step as completed, or the whole step list."""
    steps = job.get("steps") or []
    publish = [step for step in steps if step.get("name") == PUBLISH_STEP]
    if len(publish) == 1 and publish[0].get("status") == "completed":
        return True
    return any(
        step.get("name") == FINAL_STEP and step.get("status") == "completed" for step in steps
    )


def authenticate(
    tag,
    source,
    producer,
    attempt,
    repository_id,
    request=api,
    command=git,
    pause=time.sleep,
    clock=time.monotonic,
    steps_wait=None,
):
    require(
        len(tag) <= 64
        and tag != "v0.0.0"
        and TAG.fullmatch(tag)
        and SHA.fullmatch(source)
        and ID.fullmatch(producer)
        and ID.fullmatch(attempt)
        and ID.fullmatch(repository_id),
        "Invalid release inputs",
    )
    command("merge-base", "--is-ancestor", source, "HEAD")
    require(
        command("rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}") == source,
        "Tag is not at the exact protected source",
    )
    for path in (SOURCE_WORKFLOW, RECEIVER):
        command("cat-file", "-e", f"{source}:{path}")
    sender = command("show", f"{source}:{SOURCE_WORKFLOW}")
    require(
        re.search(r"^  queue-pypi:$", sender, re.MULTILINE),
        "Source predates automatic PyPI enrollment",
    )

    # A delayed dispatch must never adopt the current (possibly newer) run attempt.
    producer_attempt = f"actions/runs/{producer}/attempts/{attempt}"
    detail = request(producer_attempt)
    repo = detail.get("head_repository") or {}
    require(
        str(detail.get("id")) == producer
        and str(detail.get("run_attempt")) == attempt
        and detail.get("path") == SOURCE_WORKFLOW
        and detail.get("event") == "push"
        and detail.get("head_branch") == "main"
        and detail.get("head_sha") == source
        and repo.get("full_name") == REPO
        and str(repo.get("id")) == repository_id,
        "Expected the exact same-repository MCP release push attempt",
    )

    # GitHub can start the receiver before the sender job's post steps are indexed.
    # Wait for that exact job only; a pending or failed Pages job is irrelevant.
    for i in range(10):
        record = request(f"{producer_attempt}/jobs?per_page=100")
        jobs = record["jobs"]
        require(len(jobs) == record["total_count"], "Incomplete MCP release job record")
        matching = [job for job in jobs if job.get("name") == "queue-pypi"]
        require(len(matching) <= 1, "Expected one exact MCP sender job")
        if matching and matching[0].get("status") == "completed":
            break
        if i < 9:
            pause(10)
    else:
        raise ValueError("Exact MCP sender job has not reached terminal status")

    # GitHub may also index a finished job's steps late: empty, or only some of them for a while.
    # Wait, within a bound, only while the exact publisher job succeeded and its step list is
    # not yet settled. A settled list that lacks the publish step, or steps that never settle,
    # still refuse below.
    deadline = clock() + steps_wait_seconds(steps_wait)
    while True:
        publisher = one(jobs, "publish")
        if steps_settled(publisher) or not successful(publisher) or clock() >= deadline:
            break
        pause(STEPS_POLL_SECONDS)
        record = request(f"{producer_attempt}/jobs?per_page=100")
        jobs = record["jobs"]
        require(len(jobs) == record["total_count"], "Incomplete MCP release job record")

    for name in ("package", "publish", "queue-pypi"):
        job = one(jobs, name)
        require(
            successful(job)
            and str(job.get("run_id")) == producer
            and str(job.get("run_attempt")) == attempt
            and job.get("head_sha") == source,
            f"Missing exact MCP release evidence for {name}",
        )
    steps = one(jobs, "publish").get("steps") or []
    require(steps, "GitHub reported no steps for the successful publish-release job")
    publication = one(steps, PUBLISH_STEP)
    require(successful(publication), "Anonymous verification did not succeed with the publisher")
    release = request(f"releases/tags/{tag}")
    timepoints = [
        publication.get("started_at") or "",
        release.get("published_at") or "",
        publication.get("completed_at") or "",
    ]
    require(
        release.get("tag_name") == tag
        and release.get("immutable") is True
        and release.get("draft") is False
        and release.get("prerelease") is False
        and all(STAMP.fullmatch(value) for value in timepoints)
        and timepoints[0] <= timepoints[1] <= timepoints[2],
        "Release was not published immutably during that exact successful step",
    )
    return release


def stage(tag, release, scratch, output, download=run):
    v = tag[1:]
    names = [f"{BASE}-{v}-py3-none-any.whl", f"{BASE}-{v}.tar.gz", "SHA256SUMS"]
    entries = release["assets"]
    require(
        len(entries) == len(names) and {item.get("name") for item in entries} == set(names),
        "Expected exactly the original wheel, source archive and checksum manifest",
    )
    scratch.mkdir()
    download(
        "gh",
        "release",
        "download",
        tag,
        "--repo",
        REPO,
        "--dir",
        str(scratch),
        *(arg for name in names for arg in ("--pattern", name)),
    )
    require({f.name for f in scratch.iterdir()} == set(names), "Wrong downloaded release asset set")
    hashes = {}
    for name in names:
        path = scratch / name
        item = one(entries, name)
        require(path.is_file() and not path.is_symlink(), "Expected a regular release file")
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        require(
            item.get("state") == "uploaded"
            and item.get("size") == len(data)
            and item.get("digest") == f"sha256:{digest}",
            f"Release asset digest differs: {name}",
        )
        hashes[name] = digest
    checksums = "".join(f"{hashes[name]}  {name}\n" for name in names[:-1])
    require(
        (scratch / "SHA256SUMS").read_bytes() == checksums.encode("ascii"),
        "Original checksum manifest does not match both packages",
    )
    output.mkdir()
    for name in names[:-1]:
        shutil.copyfile(scratch / name, output / name)
    return checksums


def require_index_metadata(package_dir, tag):
    """Refuse direct references before the installer can follow them."""
    version = tag[1:]
    prefix = f"{BASE}-{version}"
    with zipfile.ZipFile(package_dir / f"{prefix}-py3-none-any.whl") as wheel:
        wheel_metadata = wheel.read(f"{prefix}.dist-info/METADATA")
    with tarfile.open(package_dir / f"{prefix}.tar.gz", "r:gz") as sdist:
        metadata_file = sdist.extractfile(f"{prefix}/PKG-INFO")
        require(metadata_file is not None, "Missing source package metadata")
        sdist_metadata = metadata_file.read()
    for metadata in (wheel_metadata, sdist_metadata):
        message = email.message_from_bytes(metadata)
        require(
            message.get_all("Name") == ["livingproof-evaluator-mcp"]
            and message.get_all("Version") == [version],
            "Unexpected package identity",
        )
        dependencies = message.get_all("Requires-Dist", [])
        require(
            all("@" not in dependency for dependency in dependencies),
            "PyPI preparation requires registry dependencies, not direct references",
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    env = os.environ
    require(env["GITHUB_REPOSITORY"] == REPO, "Unexpected repository")
    tag = env["RELEASE_TAG"]
    release = authenticate(
        tag,
        env["SOURCE_SHA"],
        env["RELEASE_RUN_ID"],
        env["RELEASE_RUN_ATTEMPT"],
        env["GITHUB_REPOSITORY_ID"],
    )
    hashes = stage(tag, release, args.scratch, args.output)
    require_index_metadata(args.output, tag)
    with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as summary:
        summary.write(f"checksums<<PACKAGE_HASHES\n{hashes}PACKAGE_HASHES\n")


if __name__ == "__main__":
    try:
        main()
    except (
        KeyError,
        ValueError,
        OSError,
        subprocess.SubprocessError,
        tarfile.TarError,
        zipfile.BadZipFile,
    ) as error:
        raise SystemExit(f"MCP PyPI preparation refused: {error}") from error
