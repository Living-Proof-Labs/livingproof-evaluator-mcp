# SPDX-License-Identifier: Apache-2.0
"""Exercise the receiver boundary without publishing or consulting a registry."""

import hashlib
import importlib.util
import io
import tarfile
import zipfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "tools/prepare_pypi.py"
spec = importlib.util.spec_from_file_location("prepare_pypi", SCRIPT)
pypi = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pypi)

TAG = "v1.9.11"
SHA = "a" * 40
RUN = "123"
ATTEMPT = "2"
ATTEMPT_PATH = f"actions/runs/{RUN}/attempts/{ATTEMPT}"
REPO_ID = "456"
PREFIX = "livingproof_evaluator_mcp-1.9.11"


def release_fixture():
    success = {"status": "completed", "conclusion": "success"}
    run = {
        "id": 123,
        "run_attempt": 2,
        "path": pypi.SOURCE_WORKFLOW,
        "event": "push",
        "head_branch": "main",
        "head_sha": SHA,
        "head_repository": {"full_name": pypi.REPO, "id": 456},
    }
    step = {
        **success,
        "name": pypi.PUBLISH_STEP,
        "started_at": "2026-12-03T02:01:00Z",
        "completed_at": "2026-12-03T02:03:00Z",
    }
    jobs = [
        {
            **success,
            "name": name,
            "head_sha": SHA,
            "run_id": 123,
            "run_attempt": 2,
            "steps": [step] if name == "publish" else [],
        }
        for name in ("package", "publish", "queue-pypi")
    ]
    release = {
        "tag_name": TAG,
        "immutable": True,
        "draft": False,
        "prerelease": False,
        "published_at": "2026-12-03T02:02:00Z",
    }
    return {
        ATTEMPT_PATH: run,
        f"{ATTEMPT_PATH}/jobs?per_page=100": {"jobs": jobs, "total_count": 3},
        f"releases/tags/{TAG}": release,
    }


def test_authenticate_exact_successful_protected_main_source():
    fixture = release_fixture()

    def git(operation, *args):
        if operation == "merge-base":
            assert args == ("--is-ancestor", SHA, "HEAD")
        elif operation == "rev-parse":
            assert f"{TAG}^{{commit}}" in args[-1]
            return SHA
        elif operation == "cat-file":
            assert args in (
                ("-e", f"{SHA}:{pypi.SOURCE_WORKFLOW}"),
                ("-e", f"{SHA}:{pypi.RECEIVER}"),
            )
        elif operation == "show":
            assert args == (f"{SHA}:{pypi.SOURCE_WORKFLOW}",)
            return "jobs:\n  queue-pypi:\n"
        else:
            pytest.fail(operation)

    assert (
        pypi.authenticate(TAG, SHA, RUN, ATTEMPT, REPO_ID, fixture.__getitem__, git)
        == fixture[f"releases/tags/{TAG}"]
    )


@pytest.mark.parametrize(
    ("record", "field", "value"),
    [
        ("run", "event", "workflow_dispatch"),
        ("run", "run_attempt", 1),
        ("run", "head_branch", "feature"),
        ("run", "path", ".github/workflows/docs.yml"),
        ("run", "head_sha", "b" * 40),
        ("run", "head_repository", {"full_name": "a/fork", "id": 456}),
        ("release", "immutable", False),
        ("release", "prerelease", True),
        ("release", "published_at", "2026-12-03T02:00:00Z"),
        ("job", "run_attempt", 1),
        ("job", "conclusion", "failure"),
        ("step", "conclusion", "failure"),
    ],
)
def test_authenticator_refuses_wrong_or_failed_release(record, field, value):
    fixture = release_fixture()
    jobs = fixture[f"{ATTEMPT_PATH}/jobs?per_page=100"]["jobs"]
    records = {
        "run": fixture[ATTEMPT_PATH],
        "release": fixture[f"releases/tags/{TAG}"],
        "job": jobs[2],
        "step": jobs[1]["steps"][0],
    }
    records[record][field] = value

    def git(operation, *_args):
        return {"rev-parse": SHA, "show": "jobs:\n  queue-pypi:\n"}.get(operation)

    with pytest.raises(ValueError):
        pypi.authenticate(TAG, SHA, RUN, ATTEMPT, REPO_ID, fixture.__getitem__, git)


def test_no_backfill_before_sender_enrollment():
    with pytest.raises(ValueError, match="predates"):
        pypi.authenticate(
            TAG,
            SHA,
            RUN,
            ATTEMPT,
            REPO_ID,
            lambda _path: pytest.fail("Predating commits must not query releases"),
            lambda operation, *_args: SHA if operation == "rev-parse" else "",
        )


def test_delayed_attempt_one_cannot_borrow_attempt_two_evidence():
    fixture = release_fixture()
    attempted = f"actions/runs/{RUN}/attempts/1"
    # The requested attempt exists, but the repository has since re-run it.
    # Even if its job listing accidentally contains successful attempt-two jobs,
    # the receiver must not query the latest run, a newer attempt, or the release.
    allowed = {
        attempted: {**fixture[ATTEMPT_PATH], "run_attempt": 1},
        f"{attempted}/jobs?per_page=100": fixture[f"{ATTEMPT_PATH}/jobs?per_page=100"],
    }
    requested = []

    def request(path):
        requested.append(path)
        return allowed[path]

    def git(operation, *_args):
        return {"rev-parse": SHA, "show": "jobs:\n  queue-pypi:\n"}.get(operation)

    with pytest.raises(ValueError, match="evidence for package"):
        pypi.authenticate(TAG, SHA, RUN, "1", REPO_ID, request, git)
    assert requested == list(allowed)


def _step(name, status="completed", conclusion="success"):
    return {"name": name, "status": status, "conclusion": conclusion}


def _late_steps_fixture(initial, delivered_after=None):
    """Jobs as GitHub reports them while a finished job's steps are still being indexed."""
    fixture = release_fixture()
    publisher = fixture[f"{ATTEMPT_PATH}/jobs?per_page=100"]["jobs"][1]
    final = [_step("Set up job"), publisher["steps"][0], _step(pypi.FINAL_STEP)]
    publisher["steps"] = initial
    clock = {"now": 0.0, "reads": 0, "sleeps": []}

    def request(path):
        if path.endswith("/jobs?per_page=100"):
            clock["reads"] += 1
            if delivered_after is not None and clock["now"] >= delivered_after:
                publisher["steps"] = final
        return fixture[path]

    def pause(seconds):
        clock["sleeps"].append(seconds)
        clock["now"] += seconds

    def git(operation, *_args):
        return {"rev-parse": SHA, "show": "jobs:\n  queue-pypi:\n"}.get(operation)

    def authenticate(wait):
        return pypi.authenticate(
            TAG,
            SHA,
            RUN,
            ATTEMPT,
            REPO_ID,
            request,
            git,
            pause=pause,
            clock=lambda: clock["now"],
            steps_wait=wait,
        )

    return fixture, clock, authenticate


@pytest.mark.parametrize(
    "initial",
    [
        [],
        [_step("Set up job")],
        [_step("Set up job"), _step(pypi.PUBLISH_STEP, "in_progress", None)],
    ],
    ids=["empty", "partial", "publish-step-not-yet-completed"],
)
def test_unsettled_publisher_steps_are_retried_until_github_lists_them(initial):
    fixture, clock, authenticate = _late_steps_fixture(initial, delivered_after=30)

    assert authenticate(300) == fixture[f"releases/tags/{TAG}"]
    assert clock["sleeps"] == [pypi.STEPS_POLL_SECONDS] * 3
    assert clock["reads"] == 4


def test_empty_publisher_steps_still_refuse_after_the_bounded_wait():
    _fixture, clock, authenticate = _late_steps_fixture([])

    with pytest.raises(ValueError, match="no steps"):
        authenticate(25)
    assert clock["sleeps"] == [pypi.STEPS_POLL_SECONDS] * 3


def test_partial_publisher_steps_still_refuse_after_the_bounded_wait():
    _fixture, clock, authenticate = _late_steps_fixture([_step("Set up job")])

    with pytest.raises(ValueError, match="Expected exact job, step or asset"):
        authenticate(25)
    assert clock["sleeps"] == [pypi.STEPS_POLL_SECONDS] * 3


def test_settled_steps_without_the_publish_step_refuse_without_waiting():
    _fixture, clock, authenticate = _late_steps_fixture(
        [_step("Set up job"), _step(pypi.FINAL_STEP)]
    )

    with pytest.raises(ValueError, match="Expected exact job, step or asset"):
        authenticate(300)
    assert clock["sleeps"] == []


def test_a_failed_publisher_job_is_not_waited_for():
    fixture, clock, authenticate = _late_steps_fixture([])
    fixture[f"{ATTEMPT_PATH}/jobs?per_page=100"]["jobs"][1]["conclusion"] = "failure"

    with pytest.raises(ValueError, match="evidence for publish"):
        authenticate(300)
    assert clock["sleeps"] == []


@pytest.mark.parametrize("value", ["-1", "601", "soon"])
def test_steps_wait_must_be_a_short_number(value):
    with pytest.raises(ValueError, match=pypi.STEPS_WAIT_ENV):
        pypi.steps_wait_seconds(value)
    assert pypi.steps_wait_seconds("0") == 0.0
    assert pypi.steps_wait_seconds("12") == 12.0


@pytest.mark.parametrize("attempt", ["", "0", "01", "-1", "1/2"])
def test_receiver_refuses_missing_or_noncanonical_attempt(attempt):
    def untouched(*_args):
        pytest.fail("Invalid requests must not read Git or GitHub")

    with pytest.raises(ValueError, match="Invalid release inputs"):
        pypi.authenticate(TAG, SHA, RUN, attempt, REPO_ID, untouched, untouched)


def package_assets(tmp_path, requirements, sdist_requirements):
    """Structural fixture only. Nothing represents a real PyPI distribution."""
    tmp_path.mkdir()
    wheel = tmp_path / f"{PREFIX}-py3-none-any.whl"
    sdist = tmp_path / f"{PREFIX}.tar.gz"

    def metadata(deps):
        return (
            "Metadata-Version: 2.4\nName: livingproof-evaluator-mcp\nVersion: 1.9.11\n"
            + "".join(f"Requires-Dist: {requirement}\n" for requirement in deps)
        ).encode()

    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr(f"{PREFIX}.dist-info/METADATA", metadata(requirements))
    with tarfile.open(sdist, "w:gz") as archive:
        info = tarfile.TarInfo(f"{PREFIX}/PKG-INFO")
        raw = metadata(sdist_requirements)
        info.size = len(raw)
        archive.addfile(info, io.BytesIO(raw))
    return (wheel, sdist)


def test_stage_exact_original_bytes_and_registry_metadata(tmp_path):
    deps = ["mcap==1.6.0", "livingproof-mcp-parameters==3.2.0"]
    originals = package_assets(tmp_path / "immutable", deps, deps)
    manifest = originals[0].parent / "SHA256SUMS"

    def digest(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    expected = "".join(f"{digest(path)}  {path.name}\n" for path in originals)
    manifest.write_text(expected)
    release = {
        "assets": [
            {
                "name": path.name,
                "digest": f"sha256:{digest(path)}",
                "size": path.stat().st_size,
                "state": "uploaded",
            }
            for path in (*originals, manifest)
        ]
    }

    def download(*args):
        target = Path(args[args.index("--dir") + 1])
        for path in (*originals, manifest):
            (target / path.name).write_bytes(path.read_bytes())

    output = tmp_path / "upload"
    assert pypi.stage(TAG, release, tmp_path / "download", output, download) == expected
    pypi.require_index_metadata(output, TAG)
    assert {(output / p.name).read_bytes() for p in originals} == {
        p.read_bytes() for p in originals
    }
    assert not (output / "SHA256SUMS").exists()

    originals[0].write_bytes(b"tampered")
    with pytest.raises(ValueError, match="digest differs"):
        pypi.stage(TAG, release, tmp_path / "another-download", tmp_path / "refused", download)
    assert not (tmp_path / "refused").exists()


def test_source_distribution_rejects_direct_reference(tmp_path):
    folder = tmp_path / "archives"
    package_assets(folder, ["click>=8.1"], ["click @ https://example.invalid/click.whl"])
    with pytest.raises(ValueError, match="registry dependencies"):
        pypi.require_index_metadata(folder, TAG)
