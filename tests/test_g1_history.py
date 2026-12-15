# SPDX-License-Identifier: Apache-2.0
import json
import runpy
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "publish-g1-history.py"


def test_history_keeps_both_run_reports_and_their_review_pages(tmp_path):
    stage = tmp_path / "stage"
    output = tmp_path / "site"
    ids = ("01a2774e-2a34-7870-811f-913506d00b5a", "01a2774e-2a34-7870-811f-913506d00b5b")
    for i, run_id in enumerate(ids):
        report = stage / f"g1-hallway-site-{run_id}" / run_id
        review = report / "run" / run_id
        saved = report / "runs" / run_id
        review.mkdir(parents=True)
        saved.mkdir(parents=True)
        (report / "index.html").write_text(f"Interactive report {i}")
        (review / "index.html").write_text(f"Review page {i}")
        (saved / "run.json").write_text(
            json.dumps({"id": run_id, "started_at": f"2026-12-15T00:00:0{i}Z", "verdict": "FAIL"})
        )

    runpy.run_path(str(SCRIPT))["assemble"](stage, output)

    index = (output / "index.html").read_text()
    assert index.index(f'href="{ids[1]}/"') < index.index(f'href="{ids[0]}/"')
    for i, run_id in enumerate(ids):
        assert (output / run_id / "run" / run_id / "index.html").read_text() == f"Review page {i}"


def test_comparison_receives_latest_revision_and_distinct_runs(tmp_path):
    first = "01a2774e-2a34-7870-811f-913506d00b5a"
    second = "01a2774e-2a34-7870-811f-913506d00b5b"
    stage = tmp_path / "stage"
    output = tmp_path / "site"
    for run_id, revision in ((first, 2), (second, 1), (first, 1)):
        suffix = f"-r{revision}" if revision != 1 else ""
        report = stage / f"g1-hallway-site-{run_id}{suffix}" / run_id
        run_page = report / "run" / run_id
        saved = report / "runs" / run_id
        run_page.mkdir(parents=True)
        saved.mkdir(parents=True)
        (run_page / "index.html").write_text(f"Revision {revision}")
        (report / "index.html").write_text("Interactive run")
        (saved / "run.json").write_text(
            json.dumps(
                {
                    "id": run_id,
                    "revision": revision,
                    "started_at": "2026-12-15T00:00:00Z",
                    "verdict": "PASS",
                }
            )
        )

    def render(selected, destination):
        assert {m["id"]: m["revision"] for _, m in selected} == {first: 2, second: 1}
        assert len(selected) == 2
        assert destination == output / "compare"
        destination.mkdir()
        (destination / "index.html").write_text("Comparison")

    runpy.run_path(str(SCRIPT))["assemble"](stage, output, renderer=render)
    history = (output / "index.html").read_text()
    assert 'href="compare/"' in history
    assert history.count(f'href="{first}/"') == 1
    assert (output / first / "run" / first / "index.html").read_text() == "Revision 2"
    original = stage / f"g1-hallway-site-{first}" / first / "run" / first / "index.html"
    assert original.read_text() == "Revision 1"


def test_history_rejects_two_different_manifests_for_the_same_revision(tmp_path):
    run_id = "01a2774e-2a34-7870-811f-913506d00b5a"
    stage = tmp_path / "stage"
    for suffix, verdict in (("", "PASS"), ("-r1", "FAIL")):
        report = stage / f"g1-hallway-site-{run_id}{suffix}" / run_id
        run_page = report / "run" / run_id
        saved = report / "runs" / run_id
        run_page.mkdir(parents=True)
        saved.mkdir(parents=True)
        (report / "index.html").write_text("Interactive run")
        (run_page / "index.html").write_text("Review page")
        (saved / "run.json").write_text(json.dumps({"id": run_id, "verdict": verdict}))

    with pytest.raises(ValueError, match="Conflicting manifests"):
        runpy.run_path(str(SCRIPT))["select_reports"](stage)
