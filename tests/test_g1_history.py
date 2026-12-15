# SPDX-License-Identifier: Apache-2.0
import json
import runpy
from pathlib import Path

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

    def render(selected, destination):
        assert {run_id for _, run_id in selected} == set(ids)
        assert len(selected) == 2
        assert destination == output / "compare"
        destination.mkdir()
        (destination / "index.html").write_text("Comparison")

    runpy.run_path(str(SCRIPT))["assemble"](stage, output, renderer=render)

    index = (output / "index.html").read_text()
    assert 'href="compare/"' in index
    assert index.index(f'href="{ids[1]}/"') < index.index(f'href="{ids[0]}/"')
    for i, run_id in enumerate(ids):
        assert (output / run_id / "run" / run_id / "index.html").read_text() == f"Review page {i}"
