# SPDX-License-Identifier: Apache-2.0
"""Tests for the review-ready history prepared for consumer workflows (#113)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import pytest
from click.testing import CliRunner
from livingproof_results import RunWriter, copy_golden, rebuild_index, save_run, verify_run

from livingproof_evaluator_mcp import review_history
from livingproof_evaluator_mcp.cli import evaluator_mcp
from livingproof_evaluator_mcp.report_reviews import OFFER, compose
from livingproof_evaluator_mcp.review_history import (
    DEFAULT_BRANCH_HISTORY,
    FALLBACK_RESULTS,
    ReviewHistoryError,
    prepare_review_ready_history,
    relative_offer_problems,
    select_history_results,
)
from livingproof_evaluator_mcp.review_publication import SITE
from livingproof_evaluator_mcp.submit_review import FORMAT, WORKFLOW

REPO = "Example/robot-reports"
SUBMISSION_WORKFLOW = f"https://github.com/{REPO}/actions/workflows/submit-review.yml"
PUBLIC_ROOT = "https://docs.example.com/robot-reports/reports/history"


def _make_receipt(path: Path, saved: Path, request_id: str, verdict: str, rationale: str) -> None:
    payload = {
        "run_id": verify_run(saved).id,
        "run_sha256": sha256((saved / "run.json").read_bytes()).hexdigest(),
        "request_id": request_id,
        "verdict": verdict,
        "rationale": rationale,
        "assisting_client": "chatgpt",
    }
    raw = json.dumps(payload).encode()
    path.mkdir(parents=True)
    (path / "submitted-payload.json").write_bytes(raw)
    (path / "accepted-review.json").write_text(
        json.dumps(
            {
                "format": FORMAT,
                "repository": REPO,
                "workflow": WORKFLOW,
                "workflow_run_id": "42",
                "actor": "aroller",
                "actor_id": "312949",
                "accepted_at": "2026-12-19T05:00:00Z",
                "payload_sha256": sha256(raw).hexdigest(),
            }
        ),
        encoding="utf-8",
    )


def _fake_assembler(staged: Path, output: Path) -> None:
    output.mkdir(parents=True)
    shutil.copytree(staged / "runs", output / "runs")
    (output / "index.html").write_text("<html>viewer</html>", encoding="utf-8")
    (output / "index.json").write_text(
        (staged / "index.json").read_text(encoding="utf-8"), encoding="utf-8"
    )


class _FakeStore:
    def __init__(
        self, artifacts: list[dict], payloads: dict[int, Path], trusted_runs: dict[int, str]
    ):
        self.repo = REPO
        self._artifacts = artifacts
        self._payloads = payloads
        self._trusted = trusted_runs

    def trusted(self, run_id: int, workflow: str) -> bool:
        return self._trusted.get(run_id) == workflow

    def artifacts(self, name: str | None = None):
        for item in self._artifacts:
            if name is None or item["name"] == name:
                yield item

    def fetch(self, artifact: dict, target: Path) -> None:
        shutil.copytree(self._payloads[artifact["id"]], target)


OFFER_TAIL = Path("evaluators") / OFFER / "output" / "offer.json"


def _fake_assembler(staged: Path, output: Path) -> None:
    """Stand in for Reporter, which the default verify environment does not install."""
    output.mkdir(parents=True)
    shutil.copytree(staged / "runs", output / "runs")
    (output / "index.html").write_text("<html>viewer</html>", encoding="utf-8")
    (output / "index.json").write_text(
        (staged / "index.json").read_text(encoding="utf-8"), encoding="utf-8"
    )


def _multi_run_results(root: Path, extra: int) -> tuple[Path, list[str]]:
    """Golden run plus ``extra`` further saved runs, as a loaded history would hold."""
    results = copy_golden(root)
    for index in range(extra):
        folder = root.parent / f"{root.name}-extra-{index}"
        verdict = "FAIL" if index % 2 else "PASS"
        writer = RunWriter(folder)
        writer.add_evaluator("history-extra", title="Extra run", version="1.0.0", verdict=verdict)
        writer.finish(trial=f"history-extra-{index}", verdict=verdict)
        save_run(results, folder)
    rebuild_index(results)
    return results, sorted(p.name for p in (results / "runs").iterdir())


class _Loader:
    """Stand-in for the default-branch Results history load."""

    def __init__(self, source: Path | None = None, error: Exception | None = None):
        self.source = source
        self.error = error
        self.calls: list[dict] = []

    def __call__(self, repo, output, *, workflow, prefix, limit):
        self.calls.append({"repo": repo, "workflow": workflow, "prefix": prefix, "limit": limit})
        if self.error is not None:
            raise self.error
        if self.source is not None:
            shutil.copytree(self.source, output)


def _offer_url(output: Path, run_id: str) -> str:
    offer = output / "runs" / run_id / OFFER_TAIL
    return json.loads(offer.read_text(encoding="utf-8"))["run_url"]


def _prepare(output: Path, loader, **kwargs):
    options = {
        "repo": REPO,
        "submission_workflow": SUBMISSION_WORKFLOW,
        "store": _FakeStore([], {}, {}),
        "assembler": _fake_assembler,
        "verify_view": False,
        **kwargs,
    }
    return prepare_review_ready_history(output, loader=loader, **options)


def test_multi_run_default_branch_history_gets_relative_offers_on_every_run(tmp_path):
    history, ids = _multi_run_results(tmp_path / "history-results", 2)
    loader = _Loader(history)
    fallback, _ = _multi_run_results(tmp_path / "fallback", 0)
    output = tmp_path / "ready"

    prepared, source = _prepare(output, loader, fallback_results=fallback)

    assert source == DEFAULT_BRANCH_HISTORY
    assert sorted(prepared) == ids and len(ids) == 3
    assert loader.calls == [
        {
            "repo": REPO,
            "workflow": "verify-and-report.yml",
            "prefix": "livingproof-results-",
            "limit": 20,
        }
    ]
    for run_id in ids:
        assert _offer_url(output, run_id) == f"run/{run_id}/"
        assert (output / "run" / run_id / "index.html").is_file()
        manifest = verify_run(output / "runs" / run_id).manifest
        assert manifest["evaluators"][-1]["id"] == OFFER
    assert relative_offer_problems(output, ids) == []


def test_twenty_run_history_gets_relative_offers_on_every_run(tmp_path):
    history, ids = _multi_run_results(tmp_path / "history-results", 19)
    output = tmp_path / "ready"

    prepared, _ = _prepare(output, _Loader(history))

    assert len(ids) == 20 and sorted(prepared) == ids
    assert all(_offer_url(output, run_id) == f"run/{run_id}/" for run_id in ids)


def test_single_run_history_gets_relative_offer(tmp_path):
    history, ids = _multi_run_results(tmp_path / "history-results", 0)
    output = tmp_path / "ready"

    prepared, source = _prepare(output, _Loader(history))

    assert (prepared, source) == (ids, DEFAULT_BRANCH_HISTORY)
    assert _offer_url(output, ids[0]) == f"run/{ids[0]}/"


def test_missing_default_branch_history_falls_back_to_this_runs_results(tmp_path):
    fallback, ids = _multi_run_results(tmp_path / "this-run", 0)
    output = tmp_path / "ready"

    prepared, source = _prepare(
        output,
        _Loader(error=FileNotFoundError("no default-branch artifacts")),
        fallback_results=fallback,
    )

    assert (prepared, source) == (ids, FALLBACK_RESULTS)
    assert _offer_url(output, ids[0]) == f"run/{ids[0]}/"


def test_history_loaded_without_runs_falls_back_when_allowed(tmp_path):
    fallback, _ = _multi_run_results(tmp_path / "this-run", 0)

    def empty_load(repo, output, **kwargs):
        (output / "runs").mkdir(parents=True)

    selected, source = select_history_results(
        REPO, tmp_path / "work", fallback_results=fallback, loader=empty_load
    )
    assert (selected, source) == (fallback, FALLBACK_RESULTS)


def test_missing_history_without_fallback_fails(tmp_path):
    with pytest.raises(ReviewHistoryError) as caught:
        _prepare(tmp_path / "ready", _Loader(error=FileNotFoundError("none")))
    assert isinstance(caught.value.__cause__, FileNotFoundError)
    assert not (tmp_path / "ready").exists()


def test_missing_history_with_empty_fallback_fails(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(ReviewHistoryError):
        _prepare(
            tmp_path / "ready",
            _Loader(error=FileNotFoundError("none")),
            fallback_results=empty,
        )


class _StoreUnavailable(Exception):
    """Stands in for the adapter's StoreUnavailableError (an HTTP or network failure)."""


@pytest.mark.parametrize("error", [PermissionError("HTTP 403"), _StoreUnavailable("HTTP 500")])
def test_history_load_failures_other_than_missing_are_not_hidden_by_fallback(tmp_path, error):
    fallback, _ = _multi_run_results(tmp_path / "this-run", 0)
    with pytest.raises(type(error)):
        _prepare(tmp_path / "ready", _Loader(error=error), fallback_results=fallback)
    assert not (tmp_path / "ready").exists()


@pytest.mark.parametrize("limit", [0, 21])
def test_history_limit_outside_one_to_twenty_is_rejected(tmp_path, limit):
    loader = _Loader(error=FileNotFoundError("none"))
    with pytest.raises(ReviewHistoryError):
        _prepare(tmp_path / "ready", loader, limit=limit)
    assert loader.calls == []


def test_history_limit_is_passed_to_the_loader(tmp_path):
    history, _ = _multi_run_results(tmp_path / "history-results", 1)
    loader = _Loader(history)
    _prepare(
        tmp_path / "ready",
        loader,
        limit=2,
        history_workflow="qualify.yml",
        results_prefix="custom-",
    )
    assert loader.calls[0]["limit"] == 2
    assert loader.calls[0]["workflow"] == "qualify.yml"
    assert loader.calls[0]["prefix"] == "custom-"


def test_existing_output_directory_is_refused_before_loading(tmp_path):
    output = tmp_path / "ready"
    output.mkdir()
    loader = _Loader(error=FileNotFoundError("none"))
    with pytest.raises(ReviewHistoryError):
        _prepare(output, loader)
    assert loader.calls == []


def test_accepted_review_revision_is_overlaid_with_relative_offer(tmp_path):
    history, ids = _multi_run_results(tmp_path / "history-results", 1)
    run_id = ids[0]
    saved = history / "runs" / run_id
    receipt = tmp_path / "receipt"
    _make_receipt(receipt, saved, "req-ready-1", "FAIL", "Reviewed and failed.")
    rev2 = tmp_path / "rev2-results"
    compose(
        saved,
        rev2 / "runs" / run_id,
        [receipt],
        revision=2,
        public_run_url=f"run/{run_id}/",
        submission_workflow=SUBMISSION_WORKFLOW,
    )
    rebuild_index(rev2)
    site = tmp_path / "site"
    site.mkdir()
    store = _FakeStore(
        [
            {
                "id": 201,
                "name": f"livingproof-results-{run_id}-r2",
                "workflow_run": {"id": 30},
                "expired": False,
            },
            {
                "id": 202,
                "name": f"{SITE}{run_id}-r2",
                "workflow_run": {"id": 30},
                "expired": False,
            },
        ],
        {201: rev2, 202: site},
        {30: ".github/workflows/submit-review.yml"},
    )
    output = tmp_path / "ready"

    prepared, _ = _prepare(output, _Loader(history), store=store)

    assert sorted(prepared) == ids
    reviewed = verify_run(output / "runs" / run_id).manifest
    assert reviewed["revision"] == 2
    assert any(e["id"].startswith("human-review-") for e in reviewed["evaluators"])
    for rid in ids:
        assert _offer_url(output, rid) == f"run/{rid}/"


def test_saved_review_with_unbound_offer_is_rendered_without_composing_again(tmp_path):
    history, ids = _multi_run_results(tmp_path / "history-results", 1)
    run_id = ids[0]
    original = history / "runs" / run_id
    receipt = tmp_path / "receipt"
    _make_receipt(receipt, original, "saved-advisory", "ADVISORY", "No new robot grade.")
    reviewed = tmp_path / "reviewed"
    compose(
        original,
        reviewed / "runs" / run_id,
        [receipt],
        revision=2,
        submission_workflow=SUBMISSION_WORKFLOW,
    )
    rebuild_index(reviewed)
    before = _tree_digest(reviewed)
    output = tmp_path / "ready"

    prepared, _ = _prepare(output, _Loader(reviewed))

    assert prepared == [run_id]
    assert _tree_digest(reviewed) == before
    saved = verify_run(reviewed / "runs" / run_id)
    rendered = verify_run(output / "runs" / run_id)
    assert rendered.manifest["revision"] == 2
    assert rendered.manifest["verdict"] == saved.manifest["verdict"]
    assert rendered.manifest["evaluators"] == saved.manifest["evaluators"]
    assert _offer_url(output, run_id) == f"run/{run_id}/"
    assert relative_offer_problems(output, [run_id]) == []
    for artifact in saved.artifacts:
        if artifact.path != f"evaluators/{OFFER}/output/offer.json":
            assert rendered.path(artifact.path).read_bytes() == saved.path(artifact).read_bytes()


def test_absolute_offer_fails_the_relative_offer_check(tmp_path, monkeypatch):
    history, _ = _multi_run_results(tmp_path / "history-results", 1)
    real = review_history.prepare_history

    def absolute_offer(results_dir, output, **kwargs):
        ids = real(results_dir, output, **kwargs)
        offer = output / "runs" / ids[0] / OFFER_TAIL
        offer.write_text(json.dumps({"run_url": f"https://example.com/run/{ids[0]}/"}))
        return ids

    monkeypatch.setattr(review_history, "prepare_history", absolute_offer)
    with pytest.raises(ReviewHistoryError):
        _prepare(tmp_path / "ready", _Loader(history))


def test_relative_offer_problems_reports_missing_offer_and_missing_page(tmp_path):
    history, ids = _multi_run_results(tmp_path / "history-results", 1)
    output = tmp_path / "ready"
    _prepare(output, _Loader(history))
    (output / "runs" / ids[0] / OFFER_TAIL).unlink()
    (output / "run" / ids[1] / "index.html").unlink()

    problems = relative_offer_problems(output, ids)

    assert len(problems) == 2


def test_public_report_root_keeps_absolute_offers_without_relative_check(tmp_path):
    history, ids = _multi_run_results(tmp_path / "history-results", 1)
    output = tmp_path / "ready"
    root = "https://reports.example.com/site"

    _prepare(output, _Loader(history), public_report_root=root)

    for run_id in ids:
        assert _offer_url(output, run_id) == f"{root}/run/{run_id}/"


def _stub_loader_script(body: str) -> str:
    return (
        "import os; os.environ['GH_TOKEN'] = 'fixture-token'\n"
        "from livingproof_evaluator_mcp import review_history as rh\n"
        "from livingproof_evaluator_mcp.review_history import prepare_ready_main\n"
        + body
        + "\nprepare_ready_main()\n"
    )


_MISSING = (
    "def _missing(*a, **k):\n    raise FileNotFoundError('none')\n"
    "rh._load_default_branch_history = _missing\n"
    "rh.rga_history.adapter.resolve_default_branch = lambda *a, **k: 'main'\nrh.rga_history.list_revision_workflow_artifacts = lambda *a, **k: []\n"
    "import shutil\n"
    "def _fake_assembler(staged, output):\n"
    "    output.mkdir(parents=True)\n"
    "    shutil.copytree(staged / 'runs', output / 'runs')\n"
    "rh._default_assembler = _fake_assembler\n"
    "rh._verify_installed_view = lambda output: None\n"
)


def test_module_prepare_ready_writes_outputs_and_falls_back(tmp_path):
    fallback, ids = _multi_run_results(tmp_path / "this-run", 1)
    github_output = tmp_path / "github-output"
    github_output.touch()
    output = tmp_path / "ready"

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            _stub_loader_script(_MISSING),
            "--repo",
            REPO,
            "--output",
            str(output),
            "--fallback-results",
            str(fallback),
            "--submission-workflow",
            SUBMISSION_WORKFLOW,
        ],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "GITHUB_OUTPUT": str(github_output)},
    )

    assert result.returncode == 0, result.stderr
    assert (
        github_output.read_text(encoding="utf-8") == f"runs={len(ids)}\nsource=fallback-results\n"
    )
    for run_id in ids:
        assert _offer_url(output, run_id) == f"run/{run_id}/"


def test_module_prepare_ready_fails_cleanly_without_history_or_fallback(tmp_path):
    output = tmp_path / "ready"
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            _stub_loader_script(_MISSING),
            "--repo",
            REPO,
            "--output",
            str(output),
            "--fallback-results",
            "",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert not output.exists()


def test_umbrella_cli_prepare_review_ready_history_reports_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(
        review_history, "_load_default_branch_history", _Loader(error=FileNotFoundError("none"))
    )
    result = CliRunner().invoke(
        evaluator_mcp,
        ["prepare-review-ready-history", "--repo", REPO, "--output", str(tmp_path / "ready")],
    )
    assert result.exit_code != 0
    assert isinstance(result.exception, SystemExit)


def test_umbrella_cli_prepare_review_ready_history_uses_loaded_history(tmp_path, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "fixture-token")
    history, ids = _multi_run_results(tmp_path / "history-results", 2)
    monkeypatch.setattr(review_history, "_load_default_branch_history", _Loader(history))
    monkeypatch.setattr(
        review_history.rga_history.adapter, "resolve_default_branch", lambda *a: "main"
    )
    monkeypatch.setattr(
        review_history.rga_history, "list_revision_workflow_artifacts", lambda *a, **k: []
    )
    monkeypatch.setattr(review_history, "_default_assembler", _fake_assembler)
    monkeypatch.setattr(review_history, "_verify_installed_view", lambda output: None)
    output = tmp_path / "ready"
    result = CliRunner().invoke(
        evaluator_mcp,
        [
            "prepare-review-ready-history",
            "--repo",
            REPO,
            "--output",
            str(output),
            "--submission-workflow",
            SUBMISSION_WORKFLOW,
        ],
    )
    assert result.exit_code == 0, result.output
    for run_id in ids:
        assert _offer_url(output, run_id) == f"run/{run_id}/"


def _staged_like_adapter(root: Path, extra: int, limit: int) -> tuple[Path, list[str]]:
    """Results as the adapter stages them: ``limit + 1`` runs, index lists newest ``limit``."""
    results, ids = _multi_run_results(root, extra)
    rebuild_index(results, limit=limit, source={"kind": "github-actions", "location": REPO})
    return results, ids


def _published_runs(output: Path) -> list[str]:
    return sorted(p.name for p in (output / "runs").iterdir())


@pytest.mark.parametrize(("limit", "extra"), [(1, 1), (2, 2), (20, 20)])
def test_limit_publishes_only_the_newest_limit_runs_not_the_staged_extra(tmp_path, limit, extra):
    history, ids = _staged_like_adapter(tmp_path / "history-results", extra, limit)
    assert len(ids) == limit + 1
    output = tmp_path / "ready"

    prepared, source = _prepare(output, _Loader(history), limit=limit)

    assert source == DEFAULT_BRANCH_HISTORY
    assert sorted(prepared) == ids[-limit:]
    assert _published_runs(output) == ids[-limit:]
    assert ids[0] not in _published_runs(output)


def test_fallback_results_are_capped_to_the_limit_without_changing_them(tmp_path):
    fallback, ids = _multi_run_results(tmp_path / "this-run", 2)
    output = tmp_path / "ready"

    prepared, source = _prepare(
        output,
        _Loader(error=FileNotFoundError("none")),
        fallback_results=fallback,
        limit=2,
    )

    assert source == FALLBACK_RESULTS
    assert sorted(prepared) == ids[-2:]
    assert _published_runs(fallback) == ids


def test_listed_artifact_download_404_is_a_download_error_not_missing_history():
    from livingproof_evaluator_mcp.review_history import (
        HistoryDownloadError,
        _download_listed_artifact,
    )

    class _Adapter:
        @staticmethod
        def download_artifact_zip(owner, repo, artifact_id, token):
            raise FileNotFoundError("artifact zip HTTP 404")

    with pytest.raises(HistoryDownloadError) as caught:
        _download_listed_artifact(_Adapter, "Example", "robot-reports", "42", "token")
    assert isinstance(caught.value.__cause__, FileNotFoundError)
    assert not isinstance(caught.value, FileNotFoundError)


def test_artifact_download_404_fails_instead_of_falling_back(tmp_path):
    from livingproof_evaluator_mcp.review_history import HistoryDownloadError

    fallback, _ = _multi_run_results(tmp_path / "this-run", 0)
    with pytest.raises(HistoryDownloadError):
        _prepare(
            tmp_path / "ready",
            _Loader(error=HistoryDownloadError("artifact zip HTTP 404")),
            fallback_results=fallback,
        )
    assert not (tmp_path / "ready").exists()


def test_module_prepare_ready_exits_nonzero_on_artifact_download_404(tmp_path):
    fallback, _ = _multi_run_results(tmp_path / "this-run", 0)
    script = _stub_loader_script(
        "def _gone(*a, **k):\n"
        "    raise rh.HistoryDownloadError('artifact zip HTTP 404')\n"
        "rh._load_default_branch_history = _gone\n"
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            script,
            "--repo",
            REPO,
            "--output",
            str(tmp_path / "ready"),
            "--fallback-results",
            str(fallback),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert not (tmp_path / "ready").exists()


def _run(status, conclusion, **extra):
    return {
        "id": 1,
        "event": "push",
        "head_branch": "main",
        "status": status,
        "conclusion": conclusion,
        **extra,
    }


def test_producer_filter_keeps_only_successfully_completed_runs_and_page_length():
    from livingproof_evaluator_mcp.review_history import _successful_producers_only

    page = [
        _run("completed", "success"),
        _run("completed", "failure"),
        _run("in_progress", None),
        _run("completed", "cancelled"),
        _run("completed", "timed_out"),
        _run("completed", "success", event="workflow_dispatch"),
    ]
    fetch = _successful_producers_only(lambda url, token: {"workflow_runs": list(page)})

    runs = fetch("https://api.github.com/x/actions/workflows/1/runs", "t")["workflow_runs"]

    assert len(runs) == len(page)
    kept = [run for run in runs if run.get("event") != "merge_group"]
    assert kept == [page[0], page[5]]


def test_producer_filter_leaves_other_listings_unchanged():
    from livingproof_evaluator_mcp.review_history import _successful_producers_only

    payload = {"artifacts": [{"id": 1}]}
    assert _successful_producers_only(lambda url, token: payload)("u", "t") is payload


GOLDEN_ID = "0193a8f0-0000-7000-8000-000000000018"


def _tree_digest(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _current_results(root: Path, *, golden: bool = False, golden_trial: str | None = None) -> Path:
    """This run's saved Results: the golden run and/or one newly written run."""
    if golden or golden_trial is not None:
        results = copy_golden(root)
        if golden_trial is not None:
            run_json = results / "runs" / GOLDEN_ID / "run.json"
            data = json.loads(run_json.read_text(encoding="utf-8"))
            data["trial"]["name"] = golden_trial
            run_json.write_text(json.dumps(data), encoding="utf-8")
            verify_run(results / "runs" / GOLDEN_ID)
    else:
        results = root
        (results / "runs").mkdir(parents=True)
    if not golden:
        folder = root.parent / f"{root.name}-new"
        writer = RunWriter(folder)
        writer.add_evaluator("current-run", title="Current run", version="1.0.0", verdict="PASS")
        writer.finish(trial="current-run", verdict="PASS")
        save_run(results, folder)
    rebuild_index(results)
    return results


def _trial_name(output: Path, run_id: str) -> str:
    return json.loads((output / "runs" / run_id / "run.json").read_text(encoding="utf-8"))["trial"][
        "name"
    ]


def test_current_results_merge_into_completed_default_branch_history(tmp_path):
    history, history_ids = _multi_run_results(tmp_path / "history-results", 2)
    current = _current_results(tmp_path / "current")
    before = _tree_digest(current)
    current_ids = _published_runs(current)
    assert not set(current_ids) & set(history_ids)
    output = tmp_path / "ready"

    prepared, source = _prepare(output, _Loader(history), current_results=current)

    expected = sorted(history_ids + current_ids)
    assert source == DEFAULT_BRANCH_HISTORY
    assert sorted(prepared) == expected
    assert _published_runs(output) == expected
    assert _tree_digest(current) == before
    assert relative_offer_problems(output, expected) == []
    for run_id in expected:
        assert _offer_url(output, run_id) == f"run/{run_id}/"
    index = json.loads((output / "index.json").read_text(encoding="utf-8"))
    assert sorted(entry["id"] for entry in index["runs"]) == expected


def test_current_results_win_on_a_run_id_also_in_the_history(tmp_path):
    history, history_ids = _multi_run_results(tmp_path / "history-results", 1)
    assert _trial_name(history, GOLDEN_ID) == "walk-hallway"
    current = _current_results(tmp_path / "current", golden=True, golden_trial="current-copy")
    output = tmp_path / "ready"

    prepared, _ = _prepare(output, _Loader(history), current_results=current)

    assert sorted(prepared) == history_ids
    assert _trial_name(output, GOLDEN_ID) == "current-copy"


@pytest.mark.parametrize("limit", [1, 2, 3])
def test_merged_current_results_are_capped_to_the_newest_limit_runs(tmp_path, limit):
    history, history_ids = _staged_like_adapter(tmp_path / "history-results", 4, 20)
    current = _current_results(tmp_path / "current")
    current_ids = _published_runs(current)
    newest_current = current_ids[-1]
    output = tmp_path / "ready"

    prepared, _ = _prepare(output, _Loader(history), current_results=current, limit=limit)

    merged = sorted(set(history_ids) | set(current_ids))
    assert sorted(prepared) == merged[-limit:]
    assert _published_runs(output) == merged[-limit:]
    if limit >= 2:
        assert newest_current in prepared


def test_merged_current_results_drop_the_staged_extra_history_run(tmp_path):
    history, history_ids = _staged_like_adapter(tmp_path / "history-results", 2, 2)
    assert len(history_ids) == 3
    current = _current_results(tmp_path / "current")
    output = tmp_path / "ready"

    prepared, _ = _prepare(output, _Loader(history), current_results=current, limit=20)

    assert history_ids[0] not in prepared
    assert sorted(prepared) == sorted(history_ids[1:] + _published_runs(current))


def test_accepted_review_revision_is_overlaid_on_merged_current_results(tmp_path):
    history, ids = _multi_run_results(tmp_path / "history-results", 1)
    run_id = ids[0]
    saved = history / "runs" / run_id
    receipt = tmp_path / "receipt"
    _make_receipt(receipt, saved, "req-current-1", "FAIL", "Reviewed and failed.")
    rev2 = tmp_path / "rev2-results"
    compose(
        saved,
        rev2 / "runs" / run_id,
        [receipt],
        revision=2,
        public_run_url=f"run/{run_id}/",
        submission_workflow=SUBMISSION_WORKFLOW,
    )
    rebuild_index(rev2)
    site = tmp_path / "site"
    site.mkdir()
    store = _FakeStore(
        [
            {
                "id": 301,
                "name": f"livingproof-results-{run_id}-r2",
                "workflow_run": {"id": 31},
                "expired": False,
            },
            {
                "id": 302,
                "name": f"{SITE}{run_id}-r2",
                "workflow_run": {"id": 31},
                "expired": False,
            },
        ],
        {301: rev2, 302: site},
        {31: ".github/workflows/submit-review.yml"},
    )
    current = _current_results(tmp_path / "current")
    output = tmp_path / "ready"

    prepared, _ = _prepare(output, _Loader(history), current_results=current, store=store)

    assert sorted(prepared) == sorted(ids + _published_runs(current))
    reviewed = verify_run(output / "runs" / run_id).manifest
    assert reviewed["revision"] == 2
    assert any(e["id"].startswith("human-review-") for e in reviewed["evaluators"])
    assert relative_offer_problems(output, prepared) == []


@pytest.mark.parametrize(
    "loader_factory",
    [
        lambda: _Loader(error=FileNotFoundError("no default-branch artifacts")),
        lambda: _Loader(),
    ],
    ids=["missing-history", "history-without-runs"],
)
def test_current_results_alone_succeed_when_no_default_branch_history_exists(
    tmp_path, loader_factory
):
    from livingproof_evaluator_mcp.review_history import CURRENT_RESULTS

    current = _current_results(tmp_path / "current")
    before = _tree_digest(current)
    output = tmp_path / "ready"

    prepared, source = _prepare(output, loader_factory(), current_results=current)

    assert source == CURRENT_RESULTS
    assert sorted(prepared) == _published_runs(current)
    assert _published_runs(output) == _published_runs(current)
    assert _tree_digest(current) == before
    assert relative_offer_problems(output, prepared) == []


def test_current_results_alone_are_capped_to_the_limit(tmp_path):
    current, ids = _multi_run_results(tmp_path / "current", 2)
    output = tmp_path / "ready"

    prepared, _ = _prepare(
        output, _Loader(error=FileNotFoundError("none")), current_results=current, limit=2
    )

    assert sorted(prepared) == ids[-2:]
    assert _published_runs(current) == ids


def test_current_results_replace_the_fallback_when_history_is_missing(tmp_path):
    from livingproof_evaluator_mcp.review_history import CURRENT_RESULTS

    current = _current_results(tmp_path / "current")
    fallback = _current_results(tmp_path / "fallback", golden=True)
    output = tmp_path / "ready"

    prepared, source = _prepare(
        output,
        _Loader(error=FileNotFoundError("none")),
        current_results=current,
        fallback_results=fallback,
    )

    assert source == CURRENT_RESULTS
    assert sorted(prepared) == _published_runs(current)


def test_artifact_download_404_fails_even_with_current_results(tmp_path):
    from livingproof_evaluator_mcp.review_history import HistoryDownloadError

    current = _current_results(tmp_path / "current")
    with pytest.raises(HistoryDownloadError):
        _prepare(
            tmp_path / "ready",
            _Loader(error=HistoryDownloadError("artifact zip HTTP 404")),
            current_results=current,
        )
    assert not (tmp_path / "ready").exists()


@pytest.mark.parametrize("error", [PermissionError("HTTP 403"), _StoreUnavailable("HTTP 500")])
def test_other_history_load_failures_are_not_hidden_by_current_results(tmp_path, error):
    current = _current_results(tmp_path / "current")
    with pytest.raises(type(error)):
        _prepare(tmp_path / "ready", _Loader(error=error), current_results=current)
    assert not (tmp_path / "ready").exists()


def test_omitted_current_results_still_fail_without_default_branch_history(tmp_path):
    with pytest.raises(ReviewHistoryError):
        _prepare(tmp_path / "ready", _Loader(error=FileNotFoundError("none")), current_results=None)
    assert not (tmp_path / "ready").exists()


def test_fallback_results_stay_a_fallback_only_when_current_results_are_omitted(tmp_path):
    fallback, ids = _multi_run_results(tmp_path / "this-run", 0)
    history, history_ids = _multi_run_results(tmp_path / "history-results", 1)

    prepared, source = _prepare(
        tmp_path / "ready-missing",
        _Loader(error=FileNotFoundError("none")),
        fallback_results=fallback,
    )
    assert (sorted(prepared), source) == (ids, FALLBACK_RESULTS)

    prepared, source = _prepare(
        tmp_path / "ready-history", _Loader(history), fallback_results=fallback
    )
    assert (sorted(prepared), source) == (history_ids, DEFAULT_BRANCH_HISTORY)


def _empty_dir(root: Path) -> Path:
    root.mkdir()
    return root


def _runs_dir_without_runs(root: Path) -> Path:
    (root / "runs").mkdir(parents=True)
    return root


@pytest.mark.parametrize(
    "make",
    [lambda root: root, _empty_dir, _runs_dir_without_runs],
    ids=["missing-path", "empty-directory", "no-saved-runs"],
)
@pytest.mark.parametrize("history", ["present", "missing"])
def test_missing_or_empty_current_results_fail_cleanly(tmp_path, make, history):
    current = make(tmp_path / "current")
    loader = (
        _Loader(_multi_run_results(tmp_path / "history-results", 1)[0])
        if history == "present"
        else _Loader(error=FileNotFoundError("none"))
    )
    fallback, _ = _multi_run_results(tmp_path / "this-run", 0)

    with pytest.raises(ReviewHistoryError, match="current-results"):
        _prepare(tmp_path / "ready", loader, current_results=current, fallback_results=fallback)
    assert not (tmp_path / "ready").exists()


_HISTORY = "import shutil\nfrom pathlib import Path\nHISTORY = Path(HIST)\ndef _load(repo, output, **k):\n    shutil.copytree(HISTORY, output)\nrh._load_default_branch_history = _load\nrh.rga_history.adapter.resolve_default_branch = lambda *a, **k: 'main'\nrh.rga_history.list_revision_workflow_artifacts = lambda *a, **k: []\ndef _fake_assembler(staged, output):\n    output.mkdir(parents=True)\n    shutil.copytree(staged / 'runs', output / 'runs')\nrh._default_assembler = _fake_assembler\nrh._verify_installed_view = lambda output: None\n"


def _module(tmp_path, stub, *args, github_output=None):
    env = dict(os.environ)
    if github_output is not None:
        env["GITHUB_OUTPUT"] = str(github_output)
    return subprocess.run(
        [sys.executable, "-c", _stub_loader_script(stub), "--repo", REPO, *args],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def test_module_prepare_ready_merges_current_results_with_history(tmp_path):
    history, history_ids = _multi_run_results(tmp_path / "history-results", 1)
    current = _current_results(tmp_path / "current")
    github_output = tmp_path / "github-output"
    github_output.touch()
    output = tmp_path / "ready"

    result = _module(
        tmp_path,
        f"HIST = {str(history)!r}\n" + _HISTORY,
        "--output",
        str(output),
        "--current-results",
        str(current),
        "--submission-workflow",
        SUBMISSION_WORKFLOW,
        github_output=github_output,
    )

    expected = sorted(history_ids + _published_runs(current))
    assert result.returncode == 0, result.stderr
    assert github_output.read_text(encoding="utf-8") == (
        f"runs={len(expected)}\nsource=default-branch-history\n"
    )
    assert _published_runs(output) == expected


def test_module_prepare_ready_uses_current_results_alone_without_history(tmp_path):
    current = _current_results(tmp_path / "current")
    github_output = tmp_path / "github-output"
    github_output.touch()
    output = tmp_path / "ready"

    result = _module(
        tmp_path,
        _MISSING,
        "--output",
        str(output),
        "--current-results",
        str(current),
        "--submission-workflow",
        SUBMISSION_WORKFLOW,
        github_output=github_output,
    )

    assert result.returncode == 0, result.stderr
    assert github_output.read_text(encoding="utf-8") == "runs=1\nsource=current-results\n"
    assert _published_runs(output) == _published_runs(current)


def test_module_prepare_ready_empty_current_results_argument_keeps_strict_behavior(tmp_path):
    output = tmp_path / "ready"
    result = _module(tmp_path, _MISSING, "--output", str(output), "--current-results", "")
    assert result.returncode != 0
    assert not output.exists()


def test_module_prepare_ready_fails_on_download_404_with_current_results(tmp_path):
    current = _current_results(tmp_path / "current")
    script = (
        "def _gone(*a, **k):\n"
        "    raise rh.HistoryDownloadError('artifact zip HTTP 404')\n"
        "rh._load_default_branch_history = _gone\n"
    )
    result = _module(
        tmp_path, script, "--output", str(tmp_path / "ready"), "--current-results", str(current)
    )
    assert result.returncode != 0
    assert "could not be downloaded" in result.stderr or "HTTP 404" in result.stderr
    assert not (tmp_path / "ready").exists()


def test_umbrella_cli_prepare_review_ready_history_merges_current_results(tmp_path, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "fixture-token")
    history, history_ids = _multi_run_results(tmp_path / "history-results", 1)
    current = _current_results(tmp_path / "current")
    monkeypatch.setattr(review_history, "_load_default_branch_history", _Loader(history))
    monkeypatch.setattr(
        review_history.rga_history.adapter, "resolve_default_branch", lambda *a: "main"
    )
    monkeypatch.setattr(
        review_history.rga_history, "list_revision_workflow_artifacts", lambda *a, **k: []
    )
    monkeypatch.setattr(review_history, "_default_assembler", _fake_assembler)
    monkeypatch.setattr(review_history, "_verify_installed_view", lambda output: None)
    output = tmp_path / "ready"
    result = CliRunner().invoke(
        evaluator_mcp,
        [
            "prepare-review-ready-history",
            "--repo",
            REPO,
            "--output",
            str(output),
            "--current-results",
            str(current),
            "--submission-workflow",
            SUBMISSION_WORKFLOW,
        ],
    )
    assert result.exit_code == 0, result.output
    assert _published_runs(output) == sorted(history_ids + _published_runs(current))
