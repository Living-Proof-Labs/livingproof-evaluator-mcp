# SPDX-License-Identifier: Apache-2.0
"""Assemble the package-supplied AI Agent view for a saved system-test run."""

import argparse
import json
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

from livingproof_reporter.assemble import assemble
from livingproof_results import rebuild_index, run_ids, verify_run

from livingproof_evaluator_mcp.report_reviews import OFFER, compose


def build(source: Path, output: Path) -> None:
    (run_id,) = run_ids(source)
    saved = source / "runs" / run_id
    original = verify_run(saved)
    manifest = (saved / "run.json").read_bytes()
    if original.manifest["verdict"] != "PASS":
        raise ValueError("Expected the saved PASS case from the system test.")
    if output.exists() or output.resolve().is_relative_to(source.resolve()):
        raise ValueError("Use a new output directory outside the input report.")
    with TemporaryDirectory() as directory:
        stage = Path(directory)
        compose(saved, stage / "runs" / run_id)
        rebuild_index(stage)
        assemble(stage, output)

    rendered = verify_run(output / "runs" / run_id)
    if rendered.manifest["verdict"] != original.manifest["verdict"]:
        raise ValueError("The preview changed the saved verdict.")
    for artifact in original.artifacts:
        if original.path(artifact).read_bytes() != rendered.path(artifact).read_bytes():
            raise ValueError("The preview changed an original evidence file.")
    if (saved / "run.json").read_bytes() != manifest:
        raise ValueError("The preview changed the source run.")
    views = json.loads((output / "evaluators" / "views.json").read_text(encoding="utf-8"))
    installed = views["views"][OFFER]
    package = "livingproof-evaluator-mcp"
    if (
        installed["package"] != package
        or installed["version"] != version(package)
        or installed["entry"] != "evaluators/ai-agent/view/index.html"
    ):
        raise ValueError("Reporter did not discover the view from the installed MCP wheel.")
    for relative, digest in installed["files"].items():
        asset = output / "evaluators" / OFFER / "view" / relative
        if sha256(asset.read_bytes()).hexdigest() != digest:
            raise ValueError(f"Reporter view asset has the wrong digest: {relative}")
    print(f"Reporter assembled {package} {installed['version']} for saved run {run_id}.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    build(args.report, args.output)


if __name__ == "__main__":
    main()
