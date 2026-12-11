# SPDX-License-Identifier: Apache-2.0
"""Package one synthetic late review beside an unchanged system-test report."""

import argparse
import json
import shutil
from hashlib import sha256
from html import escape
from pathlib import Path

from livingproof_results import check_conformance, run_ids, verify_run

GUIDE_PATH = "review-instructions-v1.md"
MANIFEST_PATH = "review-manifest.json"


def build(source: Path, fixture: Path, output: Path) -> None:
    check_conformance(source)
    (run_id,) = run_ids(source)
    run = verify_run(source / "runs" / run_id)
    if run.manifest["verdict"] != "PASS":
        raise ValueError("The preview must use the system test's saved PASS report")
    for name in ("index.html", "style.css"):
        if not (source / name).is_file():
            raise ValueError(f"Missing Reporter viewer file: {name}")
    if output.resolve().is_relative_to(source.resolve()):
        raise ValueError("Preview output must be outside the source report")

    sample = json.loads(fixture.read_text(encoding="utf-8"))
    if (
        sample["format"] != "livingproof-human-review-preview/1"
        or sample["synthetic"] is not True
        or sample["verdict"] != "ADVISORY"
    ):
        raise ValueError("Expected a synthetic advisory review fixture")

    original_manifest = (run.folder / "run.json").read_bytes()
    original_index = (source / "index.json").read_bytes()
    review = {
        **sample,
        "run_id": run_id,
        "run_sha256": sha256(original_manifest).hexdigest(),
    }
    guide = (Path(__file__).resolve().parents[1] / "docs" / GUIDE_PATH).read_bytes()
    output.mkdir()
    saved_report = output / "report"
    shutil.copytree(source, saved_report)
    copied = verify_run(saved_report / "runs" / run_id)
    if (copied.folder / "run.json").read_bytes() != original_manifest or (
        saved_report / "index.json"
    ).read_bytes() != original_index:
        raise ValueError("The preview changed the saved run or index")

    def label(field: str) -> str:
        return escape(review[field])

    (output / GUIDE_PATH).write_bytes(guide)
    discovery = {
        "format": "livingproof-review-discovery/1",
        "mode": "read-only-preview",
        "run_id": run_id,
        "saved_report": "report/index.html",
        "saved_run": f"report/runs/{run_id}/run.json",
        "saved_run_sha256": review["run_sha256"],
        "review_guide": {"version": 1, "path": GUIDE_PATH, "sha256": sha256(guide).hexdigest()},
    }
    (output / MANIFEST_PATH).write_text(json.dumps(discovery, indent=2) + "\n", "utf-8")
    (output / "human-evaluation.json").write_text(json.dumps(review, indent=2) + "\n", "utf-8")
    (output / "index.html").write_text(
        f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Human evaluation preview | Living Proof</title>
  <link rel="stylesheet" href="report/style.css">
  <link rel="describedby" type="text/markdown" href="{GUIDE_PATH}">
  <link rel="alternate" type="application/json" title="Review manifest" href="{MANIFEST_PATH}">
</head>
<body>
  <header class="page-header"><div class="page-header-inner">
    <p class="eyebrow">Living Proof Labs · System test preview</p>
    <h1>Human evaluation</h1>
    <p class="subtitle">Synthetic example. No human or MCP provider reviewed this mock run.</p>
  </div></header>
  <main class="report">
    <section class="card" aria-labelledby="human-review">
      <h2 id="human-review">{label("verdict")} · Human review with assistant</h2>
      <dl>
        <dt>Human reviewer</dt><dd>{label("reviewer")}</dd>
        <dt>Assistant</dt><dd>{label("assisting_client")}</dd>
        <dt>Original system-test verdict</dt><dd>{escape(copied.manifest["verdict"])}</dd>
      </dl>
      <h3>What stood out</h3>
      <p>{label("rationale")}</p>
      <h3>Evidence consulted (illustrative)</h3>
      <p>{label("evidence_example")}</p>
    </section>
    <section class="card" aria-labelledby="saved-result">
      <h2 id="saved-result">Saved run</h2>
      <p><code>{escape(run_id)}</code></p>
      <ul>
        <li><a href="report/index.html">Open the unchanged verification report</a></li>
        <li><a href="human-evaluation.json">Read the separate review record</a></li>
        <li><a href="{GUIDE_PATH}">Review instructions</a></li>
      </ul>
    </section>
  </main>
</body>
</html>
""",
        "utf-8",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--fixture", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    build(args.report, args.fixture, args.output)
