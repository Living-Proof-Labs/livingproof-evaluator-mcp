# SPDX-License-Identifier: Apache-2.0
"""Build review-ready reports from verified saved runs."""

import argparse
import base64
import json
from hashlib import sha256
from html import escape
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote

from livingproof_results import rebuild_index, run_ids, verify_run

from livingproof_evaluator_mcp._safe_markdown import (
    MAX_MARKDOWN_BYTES,
    is_canonical_relative_path,
    is_raster_image_artifact,
    is_safe_linkable_artifact,
    render_safe_markdown,
)
from livingproof_evaluator_mcp.report_reviews import OFFER, compose, keeps_original_evidence

_RUN_PAGE_STYLE = (
    ".md-align-left{text-align:left}"
    ".md-align-center{text-align:center}"
    ".md-align-right{text-align:right}"
)
_RUN_PAGE_STYLE_HASH = base64.b64encode(sha256(_RUN_PAGE_STYLE.encode("utf-8")).digest()).decode(
    "ascii"
)


def _render_review_outputs(
    run_root: Path,
    folder: str,
    evaluator_id: str,
    artifacts: list[dict],
) -> str:
    root_resolved = run_root.resolve()
    own_outputs = {
        artifact["path"]: artifact
        for artifact in artifacts
        if artifact.get("producer") == evaluator_id
        and artifact.get("role") == "evaluator-output"
        and isinstance(artifact.get("path"), str)
        and is_canonical_relative_path(artifact["path"])
    }
    markdowns = [
        artifact
        for artifact in own_outputs.values()
        if str(artifact.get("media_type", "")).split(";", 1)[0].strip().lower()
        in ("text/markdown", "text/x-markdown")
    ]
    rendered_images: set[str] = set()
    sections: list[str] = []
    for artifact in markdowns:
        rel_path = artifact["path"]
        target = (run_root / rel_path).resolve()
        if not target.is_relative_to(root_resolved) or not target.is_file():
            continue
        href = f"{folder}/{quote(rel_path, safe='/')}"
        name = rel_path.rsplit("/", 1)[-1] or rel_path
        title = str(artifact.get("title") or name)
        link = (
            f' · <a href="{escape(href, quote=True)}" title="{escape(rel_path, quote=True)}">'
            f"Original file: {escape(name)}</a>"
            if is_safe_linkable_artifact(artifact)
            else ""
        )
        head = f"<h3>{escape(title)}{link}</h3>"
        if target.stat().st_size > MAX_MARKDOWN_BYTES:
            sections.append(
                f"<section>{head}<p>This Markdown file exceeds the inline display limit "
                "(256 KiB). Open the original file to read it.</p></section>"
            )
            continue
        with target.open("rb") as handle:
            raw = handle.read(MAX_MARKDOWN_BYTES + 1)
        if len(raw) > MAX_MARKDOWN_BYTES:
            sections.append(
                f"<section>{head}<p>This Markdown file exceeds the inline display limit "
                "(256 KiB). Open the original file to read it.</p></section>"
            )
            continue
        html_body, used = render_safe_markdown(
            raw.decode("utf-8", errors="replace"),
            base_path=rel_path,
            folder_prefix=folder,
            own_outputs=own_outputs,
        )
        rendered_images.update(used)
        sections.append(f"<section>{head}{html_body}</section>")

    for rel_path, artifact in own_outputs.items():
        if rel_path in rendered_images or not is_raster_image_artifact(artifact):
            continue
        href = f"{folder}/{quote(rel_path, safe='/')}"
        name = rel_path.rsplit("/", 1)[-1] or rel_path
        title = str(artifact.get("title") or name)
        link = (
            f' · <a href="{escape(href, quote=True)}" title="{escape(rel_path, quote=True)}">'
            f"Original file: {escape(name)}</a>"
            if is_safe_linkable_artifact(artifact)
            else ""
        )
        sections.append(
            f'<figure><img src="{escape(href, quote=True)}" alt="{escape(title, quote=True)}">'
            f"<figcaption>{escape(title)}{link}</figcaption></figure>"
        )
    return "".join(sections)


def write_run_page(
    output: Path, run_id: str, verdict: str, automated_verdict: str | None = None
) -> None:
    """Give the review agent an addressable entry to the saved run and guide."""
    page = output / "run" / run_id / "index.html"
    page.parent.mkdir(parents=True)
    safe_run_id = quote(run_id, safe="")
    folder = f"../../runs/{safe_run_id}"
    offer = f"{folder}/evaluators/ai-agent/output"
    files = output / "runs" / run_id / "evaluators" / "ai-agent" / "output"
    manifest_text = (files / "source-run.json").read_text(encoding="utf-8")
    manifest = escape(manifest_text)
    instructions = escape((files / "review-instructions-v3.md").read_text(encoding="utf-8"))
    evaluations = []
    manifest_path = output / "runs" / run_id / "run.json"
    saved_manifest = json.loads(manifest_path.read_bytes())
    artifacts = list(saved_manifest.get("artifacts", ()))
    for entry in saved_manifest["evaluators"]:
        evaluator = entry["id"]
        if not evaluator.startswith("human-review-"):
            continue
        relative = f"evaluators/{evaluator}/output/human-review.json"
        record = json.loads((manifest_path.parent / relative).read_bytes())["review"]
        extras = _render_review_outputs(manifest_path.parent, folder, evaluator, artifacts)
        evaluations.append(
            f'<li><a href="{escape(folder + "/" + quote(relative, safe="/"), quote=True)}">'
            f"{escape(entry['title'])}</a>"
            f" · {escape(record['verdict'])}: {escape(record['rationale'])}{extras}</li>"
        )
    reviews = "<h2>Evaluations</h2><ul>" + "".join(evaluations) + "</ul>" if evaluations else ""
    # ``verdict`` is the stored overall grade of the revision being shown. When an
    # approved grading review changed it, keep the original automated grade visible.
    automated = (
        f"<p>Original automated verdict: <strong>{escape(automated_verdict)}</strong></p>"
        if automated_verdict is not None and automated_verdict != verdict
        else ""
    )
    csp = (
        "default-src 'none'; img-src 'self'; "
        f"style-src 'sha256-{_RUN_PAGE_STYLE_HASH}'; "
        "base-uri 'none'; form-action 'none'"
    )
    csp_attr = csp.replace("&", "&amp;").replace('"', "&quot;")
    page.write_text(
        f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="{csp_attr}">
<title>Living Proof run {escape(run_id)}</title>
<style>{_RUN_PAGE_STYLE}</style>
</head>
<body>
<main>
<h1>Living Proof run {escape(run_id)}</h1>
<p>Recorded verdict: <strong>{escape(verdict)}</strong></p>
{automated}
<ul>
<li><a href="{offer}/review-instructions-v3.md">Review instructions</a></li>
<li><a href="{offer}/source-run.json">Original run manifest</a></li>
<li><a href="{folder}/run.json">Report run manifest and file inventory</a></li>
<li><a href="../../index.html#run={escape(safe_run_id, quote=True)}">Open interactive report</a></li>
</ul>
{reviews}
<h2>Review instructions</h2>
<pre>{instructions}</pre>
<h2>Original run manifest</h2>
<pre>{manifest}</pre>
</main>
</body>
</html>
""",
        encoding="utf-8",
    )


def _default_assembler(results_dir: Path, output: Path) -> None:
    from livingproof_reporter.assemble import assemble

    assemble(results_dir, output)


def _verify_installed_view(output: Path) -> dict:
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
    return installed


def build(
    source: Path,
    output: Path,
    *,
    public_report_root: str = "",
    submission_workflow: str = "",
    allow_any_verdict: bool = False,
    receipts=(),
    revision: int | None = None,
    previous_run: Path | None = None,
    results_output: Path | None = None,
    assembler=None,
    verify_view: bool = True,
    gitlab_server_url: str | None = None,
    intake_job: str | None = None,
) -> None:
    render = assembler or _default_assembler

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
            else f"run/{run_id}/"
        )
        compose(
            saved,
            stage / "runs" / run_id,
            receipts,
            revision=revision,
            previous_run=previous_run,
            public_run_url=run_url,
            submission_workflow=submission_workflow or None,
            gitlab_server_url=gitlab_server_url,
            intake_job=intake_job,
        )
        rebuild_index(stage)
        render(stage, output)
    rendered = verify_run(output / "runs" / run_id)
    write_run_page(
        output,
        run_id,
        rendered.manifest["verdict"],
        rendered.manifest.get("automated_verdict"),
    )
    if not keeps_original_evidence(original, rendered):
        raise ValueError("The preview changed the original automated verdict or evidence.")
    for artifact in original.artifacts:
        if original.path(artifact).read_bytes() != rendered.path(artifact).read_bytes():
            raise ValueError("The preview changed an original evidence file.")
    if (saved / "run.json").read_bytes() != manifest:
        raise ValueError("The preview changed the source run.")
    if verify_view:
        installed = _verify_installed_view(output)
        print(
            f"Reporter assembled livingproof-evaluator-mcp {installed['version']} "
            f"for saved run {run_id}."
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
