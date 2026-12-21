# SPDX-License-Identifier: Apache-2.0
"""Tests for stacked review history assembly and shared-root revision publication."""

from __future__ import annotations

import json
import shutil
from hashlib import sha256
from pathlib import Path

import pytest
from click.testing import CliRunner
from livingproof_results import copy_golden, golden_run, rebuild_index, verify_run

from livingproof_evaluator_mcp import review_publication
from livingproof_evaluator_mcp.cli import evaluator_mcp
from livingproof_evaluator_mcp.report_reviews import OFFER, compose
from livingproof_evaluator_mcp.review_history import prepare_history
from livingproof_evaluator_mcp.review_publication import (
    ORIGINAL,
    RECEIVER,
    SITE,
    public_report_root_for,
)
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


def test_public_report_root_for_supports_per_run_shared_and_relative_empty_root():
    run_id = "01a27775-6e83-7439-85ef-38b866ac833a"
    assert (
        public_report_root_for(PUBLIC_ROOT + "/", run_id, report_layout="per-run")
        == f"{PUBLIC_ROOT}/{run_id}"
    )
    assert public_report_root_for(PUBLIC_ROOT + "/", run_id, report_layout="shared") == PUBLIC_ROOT
    assert public_report_root_for("", run_id, report_layout="per-run") == ""
    assert public_report_root_for("", run_id, report_layout="shared") == ""
    with pytest.raises(ValueError, match="Unsupported report layout"):
        public_report_root_for(PUBLIC_ROOT, run_id, report_layout="unknown")


def test_prepare_history_attaches_offer_and_static_run_page_to_unreviewed_r1(tmp_path):
    results_dir = copy_golden(tmp_path / "results")
    saved = golden_run(results_dir)
    run_id = verify_run(saved).id
    original_verdict = verify_run(saved).manifest["verdict"]
    output = tmp_path / "history"
    store = _FakeStore([], {}, {})

    ids = prepare_history(
        results_dir,
        output,
        repo=REPO,
        public_report_root=PUBLIC_ROOT,
        submission_workflow=SUBMISSION_WORKFLOW,
        store=store,
        assembler=_fake_assembler,
        verify_view=False,
    )

    assert ids == [run_id]
    rendered = verify_run(output / "runs" / run_id)
    assert rendered.manifest["verdict"] == original_verdict
    assert rendered.manifest["evaluators"][-1]["id"] == OFFER
    roles = {a["role"] for a in rendered.manifest["artifacts"]}
    assert "review-instructions" in roles
    offer_doc = json.loads(
        rendered.path("evaluators/ai-agent/output/offer.json").read_text(encoding="utf-8")
    )
    assert offer_doc["run_url"] == f"{PUBLIC_ROOT}/run/{run_id}/"
    guide = rendered.path("evaluators/ai-agent/output/review-instructions-v3.md").read_text(
        encoding="utf-8"
    )
    assert SUBMISSION_WORKFLOW in guide
    run_page = (output / "run" / run_id / "index.html").read_text(encoding="utf-8")
    assert f"Living Proof run {run_id}" in run_page
    assert "review-instructions-v3.md" in run_page
    assert f'href="../../index.html#run={run_id}"' in run_page


def test_prepare_history_overlays_latest_trusted_stacked_revision(tmp_path):
    results_dir = copy_golden(tmp_path / "results")
    saved = golden_run(results_dir)
    run_id = verify_run(saved).id
    original_verdict = verify_run(saved).manifest["verdict"]

    receipt1 = tmp_path / "receipt1"
    _make_receipt(receipt1, saved, "req-1", "PASS", "First human review passed.")
    rev2_results = tmp_path / "rev2-results"
    compose(
        saved,
        rev2_results / "runs" / run_id,
        [receipt1],
        revision=2,
        public_run_url=f"{PUBLIC_ROOT}/run/{run_id}/",
        submission_workflow=SUBMISSION_WORKFLOW,
    )
    rebuild_index(rev2_results)

    receipt2 = tmp_path / "receipt2"
    _make_receipt(receipt2, saved, "req-2", "ADVISORY", "Second stacked review noted drift.")
    rev3_results = tmp_path / "rev3-results"
    compose(
        saved,
        rev3_results / "runs" / run_id,
        [receipt2],
        revision=3,
        previous_run=rev2_results / "runs" / run_id,
        public_run_url=f"{PUBLIC_ROOT}/run/{run_id}/",
        submission_workflow=SUBMISSION_WORKFLOW,
    )
    rebuild_index(rev3_results)

    site_stub = tmp_path / "site-stub"
    site_stub.mkdir()

    artifacts = [
        {
            "id": 101,
            "name": f"livingproof-results-{run_id}-r2",
            "workflow_run": {"id": 20},
            "expired": False,
        },
        {"id": 102, "name": f"{SITE}{run_id}-r2", "workflow_run": {"id": 20}, "expired": False},
        {
            "id": 201,
            "name": f"livingproof-results-{run_id}-r3",
            "workflow_run": {"id": 30},
            "expired": False,
        },
        {"id": 202, "name": f"{SITE}{run_id}-r3", "workflow_run": {"id": 30}, "expired": False},
        # Untrusted workflow run must be ignored even with higher rank.
        {
            "id": 301,
            "name": f"livingproof-results-{run_id}-r4",
            "workflow_run": {"id": 99},
            "expired": False,
        },
        {"id": 302, "name": f"{SITE}{run_id}-r4", "workflow_run": {"id": 99}, "expired": False},
    ]
    store = _FakeStore(
        artifacts,
        {101: rev2_results, 201: rev3_results, 102: site_stub, 202: site_stub},
        {20: RECEIVER, 30: RECEIVER},
    )

    output = tmp_path / "history"
    prepare_history(
        results_dir,
        output,
        repo=REPO,
        public_report_root=PUBLIC_ROOT,
        submission_workflow=SUBMISSION_WORKFLOW,
        original_workflow=ORIGINAL,
        site_prefix=SITE,
        store=store,
        assembler=_fake_assembler,
        verify_view=False,
    )

    rendered = verify_run(output / "runs" / run_id)
    assert rendered.manifest["revision"] == 3
    assert rendered.manifest["verdict"] == original_verdict
    review_ids = [
        e["id"] for e in rendered.manifest["evaluators"] if e["id"].startswith("human-review-")
    ]
    assert len(review_ids) == 2
    run_page = (output / "run" / run_id / "index.html").read_text(encoding="utf-8")
    assert "First human review passed." in run_page
    assert "Second stacked review noted drift." in run_page


def test_prepare_publication_shared_layout_uses_shared_public_run_url(tmp_path, monkeypatch):
    results_dir = copy_golden(tmp_path / "results")
    saved = golden_run(results_dir)
    run_id = verify_run(saved).id
    receipt = tmp_path / "receipt"
    _make_receipt(receipt, saved, "req-shared-1", "PASS", "Shared layout review.")

    artifacts = [
        {
            "id": 11,
            "name": f"livingproof-results-{run_id}-r1",
            "workflow_run": {"id": 10},
            "expired": False,
        },
    ]
    store = _FakeStore(artifacts, {11: results_dir}, {10: ".github/workflows/qualify.yml"})

    captured: dict[str, str] = {}

    def fake_build(source, output, **kwargs):
        captured["public_report_root"] = kwargs["public_report_root"]
        captured["submission_workflow"] = kwargs["submission_workflow"]
        captured["revision"] = str(kwargs["revision"])
        output.mkdir(parents=True)
        kwargs["results_output"].mkdir(parents=True)

    monkeypatch.setattr(review_publication, "build", fake_build)
    snapshot_name = review_publication.prepare(
        store,
        receipt,
        tmp_path / "out",
        PUBLIC_ROOT,
        original_workflow=".github/workflows/qualify.yml",
        site_prefix="qualification-report-site-",
        report_layout="shared",
    )

    assert snapshot_name == f"{run_id}-r2"
    assert captured["public_report_root"] == PUBLIC_ROOT
    assert captured["submission_workflow"] == SUBMISSION_WORKFLOW
    assert captured["revision"] == "2"


def test_review_report_build_defaults_to_relative_offer_and_static_run_page(tmp_path):
    from livingproof_evaluator_mcp.review_report import build

    results_dir = copy_golden(tmp_path / "results")
    saved = golden_run(results_dir)
    run_id = verify_run(saved).id
    output = tmp_path / "report"

    build(
        results_dir,
        output,
        submission_workflow=SUBMISSION_WORKFLOW,
        allow_any_verdict=True,
        assembler=_fake_assembler,
        verify_view=False,
    )

    rendered = verify_run(output / "runs" / run_id)
    offer_doc = json.loads(
        rendered.path("evaluators/ai-agent/output/offer.json").read_text(encoding="utf-8")
    )
    assert offer_doc == {"run_url": f"run/{run_id}/"}
    run_page = (output / "run" / run_id / "index.html").read_text(encoding="utf-8")
    assert f"Living Proof run {run_id}" in run_page


def test_prepare_history_without_public_root_writes_relative_offer_and_run_page(tmp_path):
    results_dir = copy_golden(tmp_path / "results")
    saved = golden_run(results_dir)
    run_id = verify_run(saved).id
    output = tmp_path / "history"
    store = _FakeStore([], {}, {})

    ids = prepare_history(
        results_dir,
        output,
        repo=REPO,
        submission_workflow=SUBMISSION_WORKFLOW,
        store=store,
        assembler=_fake_assembler,
        verify_view=False,
    )

    assert ids == [run_id]
    rendered = verify_run(output / "runs" / run_id)
    offer_doc = json.loads(
        rendered.path("evaluators/ai-agent/output/offer.json").read_text(encoding="utf-8")
    )
    assert offer_doc == {"run_url": f"run/{run_id}/"}
    assert (output / "run" / run_id / "index.html").is_file()


def test_prepare_publication_stacks_r2_and_r3_without_public_root(tmp_path, monkeypatch):
    from livingproof_evaluator_mcp import review_report

    monkeypatch.setattr(review_report, "_default_assembler", _fake_assembler)
    monkeypatch.setattr(
        review_report, "_verify_installed_view", lambda _output: {"version": "test"}
    )
    results_dir = copy_golden(tmp_path / "results")
    saved = golden_run(results_dir)
    run_id = verify_run(saved).id

    receipt1 = tmp_path / "receipt1"
    _make_receipt(receipt1, saved, "req-rel-1", "PASS", "First relative-path review.")
    artifacts_r1 = [
        {
            "id": 11,
            "name": f"livingproof-results-{run_id}-r1",
            "workflow_run": {"id": 10},
            "expired": False,
        },
    ]
    store1 = _FakeStore(artifacts_r1, {11: results_dir}, {10: ORIGINAL})
    out_r2 = tmp_path / "out-r2"
    snap2 = review_publication.prepare(store1, receipt1, out_r2)
    assert snap2 == f"{run_id}-r2"
    r2_rendered = verify_run(out_r2 / "site" / run_id / "runs" / run_id)
    assert r2_rendered.manifest["revision"] == 2
    assert json.loads(
        r2_rendered.path("evaluators/ai-agent/output/offer.json").read_text(encoding="utf-8")
    ) == {"run_url": f"run/{run_id}/"}
    assert (out_r2 / "site" / run_id / "run" / run_id / "index.html").is_file()

    # Stack a second review on top of r2 -> r3, still with no public root.
    receipt2 = tmp_path / "receipt2"
    _make_receipt(receipt2, saved, "req-rel-2", "ADVISORY", "Second stacked relative review.")
    artifacts_r2 = artifacts_r1 + [
        {
            "id": 21,
            "name": f"livingproof-results-{run_id}-r2",
            "workflow_run": {"id": 20},
            "expired": False,
        },
        {
            "id": 22,
            "name": f"{SITE}{run_id}-r2",
            "workflow_run": {"id": 20},
            "expired": False,
        },
    ]
    store2 = _FakeStore(
        artifacts_r2,
        {11: results_dir, 21: out_r2 / "results", 22: out_r2 / "site"},
        {10: ORIGINAL, 20: RECEIVER},
    )
    out_r3 = tmp_path / "out-r3"
    snap3 = review_publication.prepare(store2, receipt2, out_r3)
    assert snap3 == f"{run_id}-r3"
    r3_rendered = verify_run(out_r3 / "site" / run_id / "runs" / run_id)
    assert r3_rendered.manifest["revision"] == 3
    assert json.loads(
        r3_rendered.path("evaluators/ai-agent/output/offer.json").read_text(encoding="utf-8")
    ) == {"run_url": f"run/{run_id}/"}
    r3_page = (out_r3 / "site" / run_id / "run" / run_id / "index.html").read_text(encoding="utf-8")
    assert "First relative-path review." in r3_page
    assert "Second stacked relative review." in r3_page


def test_store_trusted_accepts_push_on_default_branch_for_r1_and_restricts_receiver(monkeypatch):
    runs = {
        1: {
            "path": ORIGINAL,
            "event": "push",
            "head_branch": "trunk",
            "head_repository": {"full_name": REPO},
            "repository": {"default_branch": "trunk"},
            "status": "completed",
            "conclusion": "success",
        },
        2: {
            "path": ORIGINAL,
            "event": "workflow_dispatch",
            "head_branch": "trunk",
            "head_repository": {"full_name": REPO},
            "repository": {"default_branch": "trunk"},
            "status": "completed",
            "conclusion": "success",
        },
        3: {
            "path": ORIGINAL,
            "event": "pull_request",
            "head_branch": "trunk",
            "head_repository": {"full_name": REPO},
            "repository": {"default_branch": "trunk"},
            "status": "completed",
            "conclusion": "success",
        },
        4: {
            "path": ORIGINAL,
            "event": "push",
            "head_branch": "feature",
            "head_repository": {"full_name": REPO},
            "repository": {"default_branch": "trunk"},
            "status": "completed",
            "conclusion": "success",
        },
        5: {
            "path": ORIGINAL,
            "event": "push",
            "head_branch": "trunk",
            "head_repository": {"full_name": "Fork/robot-reports"},
            "repository": {"default_branch": "trunk"},
            "status": "completed",
            "conclusion": "success",
        },
        6: {
            "path": ORIGINAL,
            "event": "push",
            "head_branch": "trunk",
            "head_repository": {"full_name": REPO},
            "repository": {"default_branch": "trunk"},
            "status": "completed",
            "conclusion": "failure",
        },
        7: {
            "path": RECEIVER,
            "event": "push",
            "head_branch": "trunk",
            "head_repository": {"full_name": REPO},
            "repository": {"default_branch": "trunk"},
            "status": "completed",
            "conclusion": "success",
        },
        8: {
            "path": RECEIVER,
            "event": "workflow_dispatch",
            "head_branch": "trunk",
            "head_repository": {"full_name": REPO},
            "status": "completed",
            "conclusion": "success",
        },
        9: {
            "path": RECEIVER,
            "event": "workflow_dispatch",
            "head_branch": "trunk",
            "head_repository": {"full_name": REPO},
            "status": "in_progress",
            "conclusion": "success",
        },
    }

    def fake_gh(*args):
        endpoint = args[1]
        if endpoint == f"repos/{REPO}":
            return json.dumps({"default_branch": "trunk"})
        run_id = int(endpoint.rsplit("/", 1)[1])
        return json.dumps(runs[run_id])

    monkeypatch.setattr(review_publication, "gh", fake_gh)
    store = review_publication.Store(REPO)

    assert store.trusted(1, ORIGINAL) is True
    assert store.trusted(2, ORIGINAL) is True
    assert store.trusted(3, ORIGINAL) is False
    assert store.trusted(4, ORIGINAL) is False
    assert store.trusted(5, ORIGINAL) is False
    assert store.trusted(6, ORIGINAL) is False
    assert store.trusted(7, RECEIVER) is False
    assert store.trusted(8, RECEIVER) is True
    assert store.trusted(9, RECEIVER) is False


def test_prepare_composes_r2_from_push_produced_r1_on_default_branch(tmp_path, monkeypatch):
    from livingproof_evaluator_mcp import review_report

    monkeypatch.setattr(review_report, "_default_assembler", _fake_assembler)
    monkeypatch.setattr(
        review_report, "_verify_installed_view", lambda _output: {"version": "test"}
    )
    results_dir = copy_golden(tmp_path / "results")
    saved = golden_run(results_dir)
    run_id = verify_run(saved).id
    receipt = tmp_path / "receipt"
    _make_receipt(receipt, saved, "req-push-1", "PASS", "Review of push-produced r1.")

    def fake_gh(*args):
        endpoint = args[1]
        if endpoint == f"repos/{REPO}/actions/runs/10":
            return json.dumps(
                {
                    "path": ORIGINAL,
                    "event": "push",
                    "head_branch": "trunk",
                    "head_repository": {"full_name": REPO},
                    "repository": {"default_branch": "trunk"},
                    "status": "completed",
                    "conclusion": "success",
                }
            )
        if endpoint.startswith(f"repos/{REPO}/actions/artifacts"):
            return json.dumps(
                [
                    {
                        "artifacts": [
                            {
                                "id": 11,
                                "name": f"livingproof-results-{run_id}-r1",
                                "workflow_run": {"id": 10},
                                "expired": False,
                            }
                        ]
                    }
                ]
            )
        raise AssertionError(f"Unexpected gh call: {args}")

    monkeypatch.setattr(review_publication, "gh", fake_gh)
    store = review_publication.Store(REPO)
    monkeypatch.setattr(
        store,
        "fetch",
        lambda artifact, target: shutil.copytree(results_dir, target),
    )

    out = tmp_path / "out-push"
    assert review_publication.prepare(store, receipt, out) == f"{run_id}-r2"
    r2 = verify_run(out / "site" / run_id / "runs" / run_id)
    assert r2.manifest["revision"] == 2
    assert json.loads(
        r2.path("evaluators/ai-agent/output/offer.json").read_text(encoding="utf-8")
    ) == {"run_url": f"run/{run_id}/"}


def test_review_publication_cli_allows_omitting_public_root(tmp_path, monkeypatch):
    github_output = tmp_path / "gh-output"
    github_output.write_text("", encoding="utf-8")
    monkeypatch.setenv("GITHUB_OUTPUT", str(github_output))
    captured: dict[str, object] = {}

    def fake_prepare(store, receipt, output, public_root, **kwargs):
        captured["repo"] = store.repo
        captured["public_root"] = public_root
        captured["kwargs"] = kwargs
        return "run-123-r2"

    monkeypatch.setattr(review_publication, "prepare", fake_prepare)
    monkeypatch.setattr(
        "sys.argv",
        [
            "review_publication",
            "--repo",
            REPO,
            "--receipt",
            str(tmp_path / "receipt"),
            "--output",
            str(tmp_path / "out"),
        ],
    )
    review_publication.main()
    assert captured["repo"] == REPO
    assert captured["public_root"] == ""
    assert captured["kwargs"] == {
        "original_workflow": ORIGINAL,
        "site_prefix": SITE,
        "report_layout": "per-run",
    }
    assert github_output.read_text(encoding="utf-8") == "snapshot=run-123-r2\n"


def test_prepare_review_history_cli_reports_errors_cleanly(tmp_path):
    empty_dir = tmp_path / "empty"
    (empty_dir / "runs").mkdir(parents=True)
    result = CliRunner().invoke(
        evaluator_mcp,
        [
            "prepare-review-history",
            "--repo",
            REPO,
            "--results-dir",
            str(empty_dir),
            "--output",
            str(tmp_path / "out"),
        ],
    )
    assert result.exit_code != 0
    assert "No saved runs found" in result.output


def test_store_fetch_zip_validates_id_and_returns_raw_bytes(monkeypatch):
    calls: list[list[str]] = []

    def fake_check_output(cmd):
        calls.append(cmd)
        return b"PK\x05\x06"

    monkeypatch.setattr(review_publication.subprocess, "check_output", fake_check_output)
    store = review_publication.Store(REPO)

    assert store.fetch_zip({"id": 42}) == b"PK\x05\x06"
    assert calls == [["gh", "api", f"repos/{REPO}/actions/artifacts/42/zip"]]

    for bad_id in (0, -1, True, "42", 42.5):
        with pytest.raises(ValueError, match="Invalid artifact download ID"):
            store.fetch_zip({"id": bad_id})
