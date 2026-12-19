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


def test_public_report_root_for_supports_per_run_and_shared_layouts():
    run_id = "01a27775-6e83-7439-85ef-38b866ac833a"
    assert (
        public_report_root_for(PUBLIC_ROOT + "/", run_id, report_layout="per-run")
        == f"{PUBLIC_ROOT}/{run_id}"
    )
    assert public_report_root_for(PUBLIC_ROOT + "/", run_id, report_layout="shared") == PUBLIC_ROOT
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
