# SPDX-License-Identifier: Apache-2.0
"""Assemble the package-supplied AI Agent view for a saved system-test run."""

import argparse
import json
from hashlib import sha256
from html import escape
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

from livingproof_reporter.assemble import assemble
from livingproof_results import rebuild_index, run_ids, verify_run

from livingproof_evaluator_mcp.report_reviews import OFFER, compose


def write_run_page(output: Path, run_id: str, verdict: str) -> None:
    """Give the review agent an addressable entry to the saved run and guide."""
    page = output / "run" / run_id / "index.html"
    page.parent.mkdir(parents=True)
    folder = f"../../runs/{run_id}"
    offer = f"{folder}/evaluators/ai-agent/output"
    files = output / "runs" / run_id / "evaluators" / "ai-agent" / "output"
    manifest = escape((files / "source-run.json").read_text(encoding="utf-8"))
    instructions = escape(
        (files / "review-instructions-v3.md").read_text(encoding="utf-8")
    )
    evaluations = []
    manifest_path = output / "runs" / run_id / "run.json"
    for entry in json.loads(manifest_path.read_bytes())["evaluators"]:
        evaluator = entry["id"]
        if not evaluator.startswith("human-review-"):
            continue
        relative = f"evaluators/{evaluator}/output/human-review.json"
        record = json.loads((manifest_path.parent / relative).read_bytes())["review"]
        evaluations.append(
            f'<li><a href="{escape(folder + "/" + relative)}">{escape(entry["title"])}</a>'
            f" · {escape(record['verdict'])}: {escape(record['rationale'])}</li>"
        )
    reviews = (
        "<h2>Evaluations</h2><ul>" + "".join(evaluations) + "</ul>"
        if evaluations
        else ""
    )
    page.write_text(
        f"""<!doctype html>
<html lang="en">
<meta charset="utf-8">
<title>Living Proof run {escape(run_id)}</title>
<main>
<h1>Living Proof run {escape(run_id)}</h1>
<p>Recorded verdict: <strong>{escape(verdict)}</strong></p>
<ul>
<li><a href="{offer}/review-instructions-v3.md">Review instructions</a></li>
<li><a href="{offer}/source-run.json">Original run manifest</a></li>
<li><a href="{folder}/run.json">Report run manifest and file inventory</a></li>
<li><a href="../../index.html#run={run_id}">Open interactive report</a></li>
</ul>
{reviews}
<h2>Review instructions</h2>
<pre>{instructions}</pre>
<h2>Original run manifest</h2>
<pre>{manifest}</pre>
</main>
</html>
""",
        encoding="utf-8",
    )


def build(
    source: Path,
    output: Path,
    *,
    public_report_root: str = "",
    submission_workflow: str = "",
    allow_any_verdict: bool = False,
    receipts=(),
    revision: int | None = None,
    results_output: Path | None = None,
) -> None:
    (run_id,) = run_ids(source)
    saved = source / "runs" / run_id
    original = verify_run(saved)
    manifest = (saved / "run.json").read_bytes()
    if not allow_any_verdict and original.manifest["verdict"] != "PASS":
        raise ValueError("Expected the saved PASS case from the system test.")
    if output.exists() or output.resolve().is_relative_to(source.resolve()):
        raise ValueError("Use a new output directory outside the input report.")
    with TemporaryDirectory() as directory:
        stage = results_output or Path(directory)
        run_url = (
            f"{public_report_root.rstrip('/')}/run/{run_id}/"
            if public_report_root
            else None
        )
        compose(
            saved,
            stage / "runs" / run_id,
            receipts,
            revision=revision,
            public_run_url=run_url,
            submission_workflow=submission_workflow or None,
        )
        rebuild_index(stage)
        assemble(stage, output)
    if public_report_root:
        write_run_page(output, run_id, original.manifest["verdict"])

    rendered = verify_run(output / "runs" / run_id)
    if rendered.manifest["verdict"] != original.manifest["verdict"]:
        raise ValueError("The preview changed the saved verdict.")
    for artifact in original.artifacts:
        if original.path(artifact).read_bytes() != rendered.path(artifact).read_bytes():
            raise ValueError("The preview changed an original evidence file.")
    if (saved / "run.json").read_bytes() != manifest:
        raise ValueError("The preview changed the source run.")
    views = json.loads(
        (output / "evaluators" / "views.json").read_text(encoding="utf-8")
    )
    installed = views["views"][OFFER]
    package = "livingproof-evaluator-mcp"
    if (
        installed["package"] != package
        or installed["version"] != version(package)
        or installed["entry"] != "evaluators/ai-agent/view/index.html"
    ):
        raise ValueError(
            "Reporter did not discover the view from the installed MCP wheel."
        )
    for relative, digest in installed["files"].items():
        asset = output / "evaluators" / OFFER / "view" / relative
        if sha256(asset.read_bytes()).hexdigest() != digest:
            raise ValueError(f"Reporter view asset has the wrong digest: {relative}")
    print(
        f"Reporter assembled {package} {installed['version']} for saved run {run_id}."
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--public-report-root", default="")
    parser.add_argument("--submission-workflow", default="")
    parser.add_argument("--allow-any-verdict", action="store_true")
    args = parser.parse_args()
    build(
        args.report,
        args.output,
        public_report_root=args.public_report_root,
        submission_workflow=args.submission_workflow,
        allow_any_verdict=args.allow_any_verdict,
    )


if __name__ == "__main__":
    main()
