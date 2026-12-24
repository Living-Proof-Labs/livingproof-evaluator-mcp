# SPDX-License-Identifier: Apache-2.0
"""The review-ready history delegates generic history work to results-github-actions (#118)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from livingproof_results import copy_golden, rebuild_index
from livingproof_results_github_actions import history as rga_history

from livingproof_evaluator_mcp import review_history
from livingproof_evaluator_mcp.review_history import prepare_review_ready_history

REPO = "Example/robot-reports"


class _Loader:
    def __init__(self, source: Path | None = None, error: Exception | None = None):
        self.source = source
        self.error = error

    def __call__(self, repo, output, *, workflow, prefix, limit):
        if self.error is not None:
            raise self.error
        shutil.copytree(self.source, output)


class _EmptyStore:
    def artifacts(self, name=None):
        return iter(())

    def trusted(self, run_id, workflow):
        return False


def _fake_assembler(staged: Path, output: Path) -> None:
    output.mkdir(parents=True)
    shutil.copytree(staged / "runs", output / "runs")
    (output / "index.json").write_text((staged / "index.json").read_text(encoding="utf-8"))


def _prepare(output: Path, loader, **kwargs):
    return prepare_review_ready_history(
        output,
        repo=REPO,
        loader=loader,
        store=_EmptyStore(),
        assembler=_fake_assembler,
        verify_view=False,
        **kwargs,
    )


def test_selection_runs_through_shared_select_history_results(tmp_path, monkeypatch):
    history = copy_golden(tmp_path / "history")
    rebuild_index(history)
    calls: list[dict] = []
    real = rga_history.select_history_results

    def spy(repo, work, **kwargs):
        calls.append(kwargs)
        return real(repo, work, **kwargs)

    monkeypatch.setattr(rga_history, "select_history_results", spy)
    current = copy_golden(tmp_path / "current")
    _prepare(tmp_path / "ready", _Loader(history), current_results=current, limit=3)

    assert len(calls) == 1
    assert calls[0]["current_results"] == current
    assert calls[0]["limit"] == 3


def test_shared_selection_decides_the_published_runs(tmp_path, monkeypatch):
    history = copy_golden(tmp_path / "history")
    rebuild_index(history)

    def refuse(*_args, **_kwargs):
        raise rga_history.HistoryDownloadError("shared selection refused")

    monkeypatch.setattr(rga_history, "select_history_results", refuse)
    with pytest.raises(review_history.HistoryDownloadError, match="shared selection refused"):
        _prepare(tmp_path / "ready", _Loader(history))
    assert not (tmp_path / "ready").exists()


def test_revision_overlay_runs_through_shared_overlay_revisions(tmp_path, monkeypatch):
    history = copy_golden(tmp_path / "history")
    rebuild_index(history)
    calls: list[dict] = []
    real = rga_history.overlay_revisions

    def spy(results_dir, output_dir, **kwargs):
        calls.append(kwargs)
        return real(results_dir, output_dir, **kwargs)

    monkeypatch.setattr(rga_history, "overlay_revisions", spy)
    _prepare(tmp_path / "ready", _Loader(history))

    assert len(calls) == 1
    assert calls[0]["revision_workflow"] == ".github/workflows/submit-review.yml"
    assert calls[0]["paired_artifact_prefix"] == "livingproof-report-site-"


@pytest.mark.parametrize("auth", ["env", "cli"])
def test_default_history_lists_only_revision_workflow(tmp_path, monkeypatch, auth):
    history = copy_golden(tmp_path / "history")
    rebuild_index(history)
    root = f"https://api.github.com/repos/{REPO}"
    calls = []

    def unexpected_store(*args):
        raise AssertionError("Default history must not instantiate the repository-wide Store")

    def fake_json(url, token):
        calls.append(url)
        assert token == "fixture-token"
        if url == root:
            return {"default_branch": "main"}
        if url.startswith(f"{root}/actions/workflows/submit-review.yml/runs?"):
            return {"total_count": 0, "workflow_runs": []}
        raise AssertionError(f"Unscoped artifact API request: {url}")

    monkeypatch.setattr(review_history, "Store", unexpected_store)
    monkeypatch.setattr(rga_history.adapter, "_github_get_json", fake_json)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    if auth == "env":
        monkeypatch.setenv("GH_TOKEN", "fixture-token")
        monkeypatch.setenv("GITHUB_TOKEN", "different-fixture-token")
        monkeypatch.setattr(review_history.subprocess, "run", unexpected_store)
    else:

        def fake_cli(*args, **kwargs):
            assert args == (["gh", "auth", "token", "--hostname", "github.com"],)
            assert kwargs == {
                "check": True,
                "capture_output": True,
                "stdin": subprocess.DEVNULL,
                "text": True,
                "timeout": 10,
            }
            return subprocess.CompletedProcess(args[0], 0, stdout="fixture-token\n", stderr="")

        monkeypatch.setattr(review_history.subprocess, "run", fake_cli)
    output = tmp_path / "ready"
    ids, source = prepare_review_ready_history(
        output,
        repo=REPO,
        loader=_Loader(history),
        assembler=_fake_assembler,
        verify_view=False,
    )
    assert ids
    assert source == "default-branch-history"
    assert calls[0] == root
    assert len(calls) == 2
    assert calls[1].startswith(f"{root}/actions/workflows/submit-review.yml/runs?")


def test_revision_token_uses_github_token_without_cli(monkeypatch):
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", "fixture-token")

    def unexpected_cli(*args, **kwargs):
        raise AssertionError("Do not call GitHub CLI when GITHUB_TOKEN is set")

    monkeypatch.setattr(review_history.subprocess, "run", unexpected_cli)
    assert review_history._revision_token() == "fixture-token"


@pytest.mark.parametrize(
    "response",
    [
        FileNotFoundError(),
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid"),
        subprocess.CalledProcessError(
            1, ["gh"], output="fixture-private", stderr="fixture-private"
        ),
        subprocess.TimeoutExpired(["gh"], 10, output="fixture-private"),
        subprocess.CompletedProcess(["gh"], 0, stdout="", stderr="fixture-private"),
        subprocess.CompletedProcess(["gh"], 0, stdout="invalid fixture-private", stderr=""),
        subprocess.CompletedProcess(["gh"], 0, stdout="invalid\x00fixture-private", stderr=""),
    ],
)
def test_revision_token_auth_failure_is_stable_and_redacted(monkeypatch, response, capsys):
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    def fake_cli(*args, **kwargs):
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(review_history.subprocess, "run", fake_cli)
    with pytest.raises(
        review_history.ReviewHistoryError, match="GitHub authentication required"
    ) as exc:
        review_history._revision_token()
    assert "fixture-private" not in str(exc.value)
    assert exc.value.__cause__ is None
    assert capsys.readouterr() == ("", "")


def test_explicit_artifacts_without_store_keep_existing_injection(tmp_path, monkeypatch):
    history = copy_golden(tmp_path / "history")
    rebuild_index(history)

    class ExplicitStore(_EmptyStore):
        def artifacts(self, name=None):
            raise AssertionError("An explicit artifact list must not enumerate the Store")

    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(review_history, "Store", lambda repo: ExplicitStore())

    def unexpected_cli(*args, **kwargs):
        raise AssertionError("Explicit injection needs no new CLI authentication")

    monkeypatch.setattr(review_history.subprocess, "run", unexpected_cli)
    ids, source = prepare_review_ready_history(
        tmp_path / "ready",
        repo=REPO,
        loader=_Loader(history),
        artifacts=[],
        assembler=_fake_assembler,
        verify_view=False,
    )
    assert ids
    assert source == "default-branch-history"


def test_first_push_current_results_alone_comes_from_shared_selection(tmp_path):
    current = copy_golden(tmp_path / "current")
    ids = sorted(p.name for p in (current / "runs").iterdir())
    prepared, source = _prepare(
        tmp_path / "ready",
        _Loader(error=FileNotFoundError("no history")),
        current_results=current,
    )
    assert source == "current-results"
    assert sorted(prepared) == ids


def test_default_loader_uses_shared_default_branch_history(tmp_path, monkeypatch):
    seen: dict = {}

    def fake_load(repo, output, **kwargs):
        seen.update(repo=repo, **kwargs)
        raise FileNotFoundError("none")

    monkeypatch.setattr(rga_history, "load_default_branch_history", fake_load)
    monkeypatch.setenv("GH_TOKEN", "tok")
    with pytest.raises(review_history.ReviewHistoryError):
        review_history.select_history_results(REPO, tmp_path / "work", limit=4)
    assert seen["repo"] == REPO
    assert seen["token"] == "tok"
    assert seen["limit"] == 4
    assert seen["workflow"] == "verify-and-report.yml"
