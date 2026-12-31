# SPDX-License-Identifier: Apache-2.0
"""Publish one complete report viewer per qualified version and carry earlier versions forward.

Example:
  python -m livingproof_evaluator_mcp.versioned_reports \
    --repo owner/repo --workflow qualify.yml --site artifacts/manual/html \
    --previous-site https://example.com/project/

Every deployment rebuilds the whole site. This command restores earlier versioned
reports from the previously published site, adds each newer completed
default-branch workflow run, and leaves the rolling viewer's index unchanged.
"""

from __future__ import annotations

import argparse
import base64
import filecmp
import gzip
import html
import json
import os
import posixpath
import re
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from importlib.resources import files as package_files
from pathlib import Path, PurePosixPath
from typing import Any

FORMAT = "livingproof-versioned-reports/1"
VERSION = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?$")
RUN_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
ARTIFACT = re.compile(
    r"^livingproof-results-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"
    r"-r([1-9][0-9]*)$"
)
RUNTIME = re.compile(
    r"^\s*RUNTIME:\s*['\"]?[^\s'\"]+:([0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?)"
    r"(?:@sha256:[0-9a-f]{64})?['\"]?\s*(?:#.*)?$",
    re.MULTILINE,
)
COMPRESS_AFTER = 32 * 1024
COMPRESSED_SUFFIX = ".report-gz"
MAX_SITE_BYTES = 1_000_000_000
WORKERS = 8


class VersionedReportsError(RuntimeError):
    """Versioned reports could not be built without losing published data."""


def _json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _safe(relative: str) -> str:
    if not isinstance(relative, str):
        raise VersionedReportsError("Report file path must be a string.")
    path = PurePosixPath(relative)
    if (
        not relative
        or path.is_absolute()
        or "\\" in relative
        or any(part in ("", ".", "..") for part in relative.split("/"))
    ):
        raise VersionedReportsError(f"Unsafe report file path: {relative!r}")
    return relative


def _encode(relative: str) -> str:
    return "/".join(urllib.parse.quote(part, safe="") for part in relative.split("/"))


def fetch_public(url: str) -> bytes | None:
    """Read a public published file; only HTTP 404 means that it does not exist."""
    request = urllib.request.Request(
        url, headers={"Cache-Control": "no-cache", "User-Agent": "livingproof-versioned-reports"}
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise VersionedReportsError(
            f"Could not read published report {url}: HTTP {exc.code}"
        ) from exc


class GitHub:
    def __init__(self, repository: str, token: str):
        from livingproof_results_github_actions import adapter

        self.adapter = adapter
        self.owner, self.repo = adapter.parse_owner_repo(repository)
        self.repository = repository
        self.token = token

    def get(self, path: str) -> dict[str, Any]:
        return self.adapter._github_get_json(
            f"https://api.github.com/repos/{self.repository}{path}", self.token
        )

    def download(self, artifact_id: int) -> bytes:
        return self.adapter.download_artifact_zip(
            self.owner, self.repo, str(artifact_id), self.token
        )

    def extract(self, data: bytes, destination: Path) -> list[Path]:
        return self.adapter._extract_run_folders(data, destination)


def _recorded_version(manifest: dict[str, Any]) -> str:
    provenance = manifest.get("provenance") or {}
    version = (provenance.get("image") or {}).get("version")
    if not version:
        for package in provenance.get("packages") or []:
            if package.get("distribution") == "livingproof":
                version = package.get("version")
                break
    if not isinstance(version, str) or not VERSION.fullmatch(version):
        raise VersionedReportsError(
            f"Run {manifest.get('id')} records no valid livingproof version."
        )
    return version


def _workflow_run(manifest: dict[str, Any], repository: str) -> int | None:
    url = (manifest.get("provenance") or {}).get("ci_run_url") or ""
    prefix = f"https://github.com/{repository}/actions/runs/"
    if not isinstance(url, str) or not url.startswith(prefix):
        return None
    tail = url[len(prefix) :].split("/")[0]
    return int(tail) if tail.isdigit() else None


def _rolling_runs(rolling: Path) -> dict[str, dict[str, Any]]:
    index = rolling / "index.json"
    if not index.is_file():
        return {}
    result = {}
    for entry in _json(index).get("runs", []):
        run_id = str(entry.get("id", ""))
        if not RUN_ID.fullmatch(run_id):
            raise VersionedReportsError(f"Invalid run identifier in rolling index: {run_id!r}")
        result[run_id] = _json(rolling / "runs" / run_id / "run.json")
    return result


def _previous_url(root: str, relative: str, nonce: str) -> str:
    return f"{root.rstrip('/')}/{_encode(_safe(relative))}?versioned-reports={nonce}"


def _load_previous(
    previous_site: str, fetch: Callable[[str], bytes | None], nonce: str
) -> dict[str, Any] | None:
    data = fetch(_previous_url(previous_site, "reports/index.json", nonce))
    if data is None:
        return None
    catalog = json.loads(data)
    if not isinstance(catalog, dict) or catalog.get("format") != FORMAT:
        raise VersionedReportsError(
            "Previously published reports/index.json has an unknown format."
        )
    if not isinstance(catalog.get("versions"), dict):
        raise VersionedReportsError("Previously published report catalog has no versions.")
    for version, entry in catalog["versions"].items():
        if not VERSION.fullmatch(version) or not isinstance(entry, dict):
            raise VersionedReportsError(f"Invalid previously published version: {version!r}")
        if not isinstance(entry.get("workflow_run"), int):
            raise VersionedReportsError(f"Version {version} has no workflow run identifier.")
    return catalog


def _restore(previous_site: str, version: str, target: Path, fetch, nonce: str) -> None:
    def required(relative: str) -> bytes:
        url = _previous_url(previous_site, f"reports/{version}/{relative}", nonce)
        data = fetch(url)
        if data is None:
            raise VersionedReportsError(
                f"Previously published file is missing: {url}. Refusing to drop earlier reports."
            )
        return data

    manifest_bytes = required("files.json")
    manifest = json.loads(manifest_bytes)
    entries = manifest.get("files")
    if not isinstance(entries, dict) or "index.html" not in entries or "index.json" not in entries:
        raise VersionedReportsError(
            f"Previously published version {version} has an invalid file list."
        )

    def restore_one(item: tuple[str, str]) -> None:
        relative, digest = item
        relative = _safe(relative)
        data = required(relative)
        if sha256(data).hexdigest() != digest:
            raise VersionedReportsError(
                f"Previously published reports/{version}/{relative} failed its digest check. "
                "Refusing to publish incomplete reports."
            )
        path = target / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(restore_one, entries.items()))
    (target / "files.json").write_bytes(manifest_bytes)


def _artifacts(gh: Any, run_id: int) -> list[dict[str, Any]]:
    selected: dict[str, tuple[int, dict[str, Any]]] = {}
    page = 1
    while True:
        data = gh.get(f"/actions/runs/{run_id}/artifacts?per_page=100&page={page}")
        batch = data.get("artifacts") or []
        for artifact in batch:
            match = ARTIFACT.fullmatch(str(artifact.get("name", "")))
            if not match:
                continue
            result_id, revision = match.group(1), int(match.group(2))
            old = selected.get(result_id)
            if old is None or revision > old[0]:
                selected[result_id] = (revision, artifact)
        if len(batch) < 100:
            break
        page += 1
    return [selected[key][1] for key in sorted(selected)]


def _select(
    gh: Any,
    workflow: str,
    previous: dict[str, Any] | None,
    rolling: dict[str, dict[str, Any]],
    initial_versions: int,
) -> tuple[dict[str, tuple[dict[str, Any], list[dict[str, Any]]]], int]:
    repository = gh.repository
    branch = gh.get("")["default_branch"]
    versions = (previous or {}).get("versions", {})
    through = int((previous or {}).get("through_run", 0))
    highest = through
    known: dict[int, str] = {}
    for version, entry in versions.items():
        known[int(entry["workflow_run"])] = version
    for manifest in rolling.values():
        run_id = _workflow_run(manifest, repository)
        if run_id is not None:
            try:
                known.setdefault(run_id, _recorded_version(manifest))
            except VersionedReportsError:
                # Older rolling history may lack the version; use the workflow at its commit.
                pass

    commits: dict[str, str | None] = {}

    def version_of(run: dict[str, Any]) -> str | None:
        if int(run["id"]) in known:
            return known[int(run["id"])]
        commit = str(run["head_sha"])
        if commit not in commits:
            payload = gh.get(
                "/contents/"
                + _encode(f".github/workflows/{workflow}")
                + "?ref="
                + urllib.parse.quote(commit, safe="")
            )
            content = base64.b64decode(payload.get("content") or "").decode("utf-8")
            match = RUNTIME.search(content)
            commits[commit] = match.group(1) if match else None
        return commits[commit]

    selected: dict[str, tuple[dict[str, Any], list[dict[str, Any]]]] = {}
    seen: set[str] = set()
    page = 1
    done = False
    while not done:
        query = urllib.parse.urlencode(
            {
                "branch": branch,
                "event": "workflow_dispatch",
                "status": "completed",
                "per_page": 100,
                "page": page,
            }
        )
        batch = gh.get(f"/actions/workflows/{urllib.parse.quote(workflow, safe='')}/runs?{query}")
        runs = batch.get("workflow_runs") or []
        for run in sorted(runs, key=lambda item: int(item["id"]), reverse=True):
            run_id = int(run["id"])
            if previous is not None and run_id <= through:
                done = True
                break
            highest = max(highest, run_id)
            head_repo = (run.get("head_repository") or {}).get("full_name", "")
            if (
                run.get("status") != "completed"
                or run.get("event") != "workflow_dispatch"
                or run.get("head_branch") != branch
                or str(head_repo).casefold() != repository.casefold()
                or run.get("conclusion") not in ("success", "failure")
            ):
                continue
            version = version_of(run)
            if version is None:
                if not selected and not previous:
                    raise VersionedReportsError(
                        f"Could not determine the qualified version of workflow run {run_id}."
                    )
                print(
                    f"versioned_reports: stopping at older workflow run {run_id}, "
                    "whose workflow records no RUNTIME version",
                    file=sys.stderr,
                )
                done = True
                break
            if version in seen:
                continue
            existing = versions.get(version)
            if existing and int(existing["workflow_run"]) >= run_id:
                seen.add(version)
                continue
            if previous is None and len(selected) >= initial_versions:
                done = True
                break
            artifacts = _artifacts(gh, run_id)
            available = [a for a in artifacts if not a.get("expired")]
            if not available:
                continue
            if len(available) != len(artifacts):
                raise VersionedReportsError(
                    f"Some results of workflow run {run_id} have expired; "
                    f"refusing to publish a partial report for {version}."
                )
            selected[version] = (run, available)
            seen.add(version)
        if len(runs) < 100:
            break
        page += 1
    return selected, highest


def _default_assemble(results: Path, output: Path) -> None:
    from livingproof_reporter.assemble import assemble

    assemble(results, output)


def _verify(folder: Path) -> None:
    from livingproof_results import verify_run

    verify_run(folder)


def _rebuild(folder: Path) -> None:
    from livingproof_results import rebuild_index

    rebuild_index(folder)


def _build_version(
    gh: Any,
    version: str,
    run: dict[str, Any],
    artifacts: list[dict[str, Any]],
    rolling: Path,
    rolling_runs: dict[str, dict[str, Any]],
    work: Path,
    output: Path,
    assemble: Callable[[Path, Path], Any],
    verify: Callable[[Path], Any],
    rebuild: Callable[[Path], Any],
) -> int:
    work.mkdir(parents=True, exist_ok=True)
    results = work / "results"
    (results / "runs").mkdir(parents=True)
    workflow_id = int(run["id"])

    def load(artifact: dict[str, Any]) -> None:
        match = ARTIFACT.fullmatch(artifact["name"])
        assert match is not None
        run_id, revision = match.group(1), int(match.group(2))
        target = results / "runs" / run_id
        cached = rolling_runs.get(run_id)
        if cached is not None and int(cached.get("revision", 1)) >= revision:
            shutil.copytree(rolling / "runs" / run_id, target)
        else:
            data = gh.download(int(artifact["id"]))
            digest = artifact.get("digest")
            if digest and digest != "sha256:" + sha256(data).hexdigest():
                raise VersionedReportsError(f"Artifact {artifact['name']} failed its digest check.")
            extracted = work / f"artifact-{artifact['id']}"
            folders = gh.extract(data, extracted)
            if len(folders) != 1 or folders[0].name != run_id:
                raise VersionedReportsError(
                    f"Artifact {artifact['name']} does not contain exactly run {run_id}."
                )
            verify(folders[0])
            shutil.move(str(folders[0]), str(target))
            shutil.rmtree(extracted, ignore_errors=True)
        manifest = _json(target / "run.json")
        if (
            manifest.get("id") != run_id
            or _workflow_run(manifest, gh.repository) != workflow_id
            or _recorded_version(manifest) != version
        ):
            raise VersionedReportsError(
                f"Run {run_id} does not belong to workflow run {workflow_id} and version {version}."
            )

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        list(pool.map(load, artifacts))
    rebuild(results)
    assemble(results, output)
    # The rolling viewer may have been assembled with evaluator views that this
    # process also publishes; keep the same views in each versioned viewer.
    if not (output / "evaluators").exists() and (rolling / "evaluators").is_dir():
        shutil.copytree(rolling / "evaluators", output / "evaluators")
    for run_id in sorted(p.name for p in (output / "runs").iterdir() if p.is_dir()):
        saved = rolling / "run" / run_id
        if saved.is_dir():
            shutil.copytree(saved, output / "run" / run_id, dirs_exist_ok=True)
    return len(artifacts)


def _install_storage(viewer: Path, config: dict[str, list[Any]]) -> None:
    if not config:
        return
    script = (
        package_files("livingproof_evaluator_mcp")
        .joinpath("report_storage.js")
        .read_text(encoding="utf-8")
    )
    payload = json.dumps(config, separators=(",", ":"), sort_keys=True).replace("<", "\\u003c")
    pages = [viewer / "index.html"]
    if (viewer / "run").is_dir():
        pages.extend(sorted((viewer / "run").glob("*/index.html")))
    for page in pages:
        text = page.read_text(encoding="utf-8")
        relative = posixpath.relpath(".", page.parent.relative_to(viewer).as_posix())
        relative = "./" if relative == "." else relative.rstrip("/") + "/"
        block = (
            '<script type="application/json" id="versioned-report-storage">'
            + payload
            + '</script>\n<script data-root="'
            + html.escape(relative, quote=True)
            + '">\n'
            + script
            + "\n</script>\n"
        )
        marker = '<meta charset="utf-8">'
        if marker in text:
            text = text.replace(marker, marker + "\n" + block, 1)
        elif "<head>" in text:
            text = text.replace("<head>", "<head>\n" + block, 1)
        else:
            raise VersionedReportsError(f"Cannot add report storage support to {page}.")
        page.write_text(text, encoding="utf-8")


def _evidence_files(viewer: Path) -> list[Path]:
    runs = viewer / "runs"
    if not runs.is_dir():
        return []
    result = []
    for path in sorted(runs.rglob("*")):
        if path.is_symlink():
            raise VersionedReportsError(f"Report contains a symbolic link: {path}")
        if path.is_file() and path != runs / path.relative_to(runs).parts[0] / "run.json":
            result.append(path)
    return result


def _compress(viewer: Path, path: Path, config: dict[str, list[Any]]) -> None:
    if path.suffix != ".json" or path.stat().st_size < COMPRESS_AFTER:
        return
    relative = path.relative_to(viewer).as_posix()
    stored = path.with_name(path.name + COMPRESSED_SUFFIX)
    if stored.exists():
        raise VersionedReportsError(f"Compressed report file already exists: {stored}")
    data = path.read_bytes()
    packed = gzip.compress(data, compresslevel=6, mtime=0)
    if len(packed) >= len(data):
        return
    stored.write_bytes(packed)
    path.unlink()
    config[relative] = [_encode(stored.relative_to(viewer).as_posix()), True]


def _write_manifest(viewer: Path) -> None:
    entries = {}
    for path in sorted(viewer.rglob("*")):
        if path.is_symlink():
            raise VersionedReportsError(f"Report contains a symbolic link: {path}")
        if path.is_file():
            relative = path.relative_to(viewer).as_posix()
            if relative != "files.json":
                entries[relative] = sha256(path.read_bytes()).hexdigest()
    viewer.joinpath("files.json").write_text(
        json.dumps({"files": entries}, separators=(",", ":"), sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _compact_rolling(site: Path, rolling: Path, reports: Path, versions: dict[str, Any]) -> None:
    if not (rolling / "index.json").is_file():
        return
    # Keep the rolling index and its run manifests. Evidence that is identical in a
    # versioned report is read from there; remaining large JSON evidence is compressed.
    owners: dict[str, str] = {}
    for version in versions:
        for entry in _json(reports / version / "index.json").get("runs", []):
            owners[str(entry["id"])] = version

    config: dict[str, list[Any]] = {}
    for path in _evidence_files(rolling):
        relative = path.relative_to(rolling).as_posix()
        run_id = relative.split("/")[1]
        owner = owners.get(run_id)
        shared = False
        if owner is not None and path.stat().st_size >= COMPRESS_AFTER:
            version_dir = reports / owner
            candidate = version_dir / relative
            packed = candidate.with_name(candidate.name + COMPRESSED_SUFFIX)
            chosen = None
            compressed = False
            if candidate.is_file():
                if filecmp.cmp(path, candidate, shallow=False):
                    chosen = candidate
            elif packed.is_file() and gzip.decompress(packed.read_bytes()) == path.read_bytes():
                chosen = packed
                compressed = True
            if chosen is not None:
                final_reports = site / "reports"
                final_file = final_reports / chosen.relative_to(reports)
                destination = os.path.relpath(final_file, rolling)
                config[relative] = [_encode(Path(destination).as_posix()), compressed]
                path.unlink()
                shared = True
        if not shared:
            _compress(rolling, path, config)

    _install_storage(rolling, config)


def publish(
    gh: Any,
    site: Path,
    previous_site: str,
    *,
    workflow: str = "qualify.yml",
    initial_versions: int = 2,
    compact: bool = True,
    fetch: Callable[[str], bytes | None] = fetch_public,
    assemble: Callable[[Path, Path], Any] = _default_assemble,
    verify: Callable[[Path], Any] = _verify,
    rebuild: Callable[[Path], Any] = _rebuild,
) -> dict[str, Any]:
    site = Path(site)
    rolling = site / "docs" / "reports"
    output = site / "reports"
    if output.exists() or output.is_symlink():
        raise VersionedReportsError(f"{output} already exists; build into a fresh site.")
    nonce = str(time.time_ns())
    previous = _load_previous(previous_site, fetch, nonce)
    rolling_runs = _rolling_runs(rolling)
    selected, through = _select(gh, workflow, previous, rolling_runs, initial_versions)

    with tempfile.TemporaryDirectory(prefix=".versioned-reports-", dir=site) as temporary:
        work = Path(temporary)
        reports = work / "reports"
        reports.mkdir()
        versions = dict((previous or {}).get("versions", {}))
        for version in sorted(versions):
            if version not in selected:
                _restore(previous_site, version, reports / version, fetch, nonce)

        for version, (run, artifacts) in selected.items():
            target = reports / version
            version_work = work / f"build-{version}"
            count = _build_version(
                gh,
                version,
                run,
                artifacts,
                rolling,
                rolling_runs,
                version_work,
                target,
                assemble,
                verify,
                rebuild,
            )
            shutil.rmtree(version_work, ignore_errors=True)
            if compact:
                config: dict[str, list[Any]] = {}
                for path in _evidence_files(target):
                    _compress(target, path, config)
                _install_storage(target, config)
            _write_manifest(target)
            versions[version] = {
                "workflow_run": int(run["id"]),
                "workflow_url": f"https://github.com/{gh.repository}/actions/runs/{run['id']}",
                "count": count,
            }

        catalog = {"format": FORMAT, "through_run": through, "versions": versions}
        _write_json(reports / "index.json", catalog)
        links = "\n".join(
            f'<li><a href="{html.escape(version, quote=True)}/index.html">'
            f"livingproof {html.escape(version)}</a></li>"
            for version in sorted(
                versions, key=lambda v: int(versions[v]["workflow_run"]), reverse=True
            )
        )
        (reports / "index.html").write_text(
            '<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            "<title>Qualification reports by version</title></head><body>"
            "<h1>Qualification reports by version</h1><ul>"
            + links
            + '</ul><p><a href="../docs/reports/index.html">Recent qualification reports</a></p>'
            "</body></html>\n",
            encoding="utf-8",
        )

        if compact:
            _compact_rolling(site, rolling, reports, versions)

        total = sum(p.stat().st_size for p in site.rglob("*") if p.is_file())
        if total > MAX_SITE_BYTES:
            raise VersionedReportsError(
                f"The site would be {total} bytes, above the GitHub Pages limit of "
                f"{MAX_SITE_BYTES} bytes. No earlier version was discarded."
            )
        reports.rename(output)
    return catalog


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", required=True, help="GitHub repository (owner/repo)")
    parser.add_argument("--workflow", default="qualify.yml", help="Qualification workflow filename")
    parser.add_argument(
        "--site", required=True, type=Path, help="Built site containing docs/reports/"
    )
    parser.add_argument(
        "--previous-site", required=True, help="URL of the previously published site"
    )
    parser.add_argument(
        "--initial-versions",
        type=int,
        default=2,
        help="Number of recent versions to publish on the first deployment (default: 2)",
    )
    parser.add_argument(
        "--rolling-source",
        type=Path,
        help="Also replace this generated rolling-viewer directory with the published copy",
    )
    args = parser.parse_args(argv)
    try:
        enabled = os.environ.get("QUALIFICATION_VERSIONED_REPORTS", "enabled").strip().lower()
        if enabled == "disabled":
            print("versioned_reports: skipped for this build; versioned reports are disabled.")
            return 0
        if enabled != "enabled":
            raise VersionedReportsError(
                "QUALIFICATION_VERSIONED_REPORTS must be enabled or disabled."
            )
        if args.initial_versions < 1:
            raise VersionedReportsError("--initial-versions must be at least 1.")
        mode = os.environ.get("QUALIFICATION_HISTORY", "auto").strip().lower() or "auto"
        if mode not in ("auto", "required", "offline"):
            raise VersionedReportsError(f"Unknown QUALIFICATION_HISTORY mode: {mode}")
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
        if mode == "offline" or (not token and mode == "auto"):
            print("versioned_reports: skipped for an offline manual build.")
            return 0
        if not token:
            raise VersionedReportsError(
                "QUALIFICATION_HISTORY=required needs GH_TOKEN or GITHUB_TOKEN."
            )
        catalog = publish(
            GitHub(args.repo, token),
            args.site,
            args.previous_site,
            workflow=args.workflow,
            initial_versions=args.initial_versions,
        )
        if args.rolling_source is not None:
            source = args.rolling_source
            published = args.site / "docs" / "reports"
            if source.resolve() != published.resolve():
                if source.exists():
                    shutil.rmtree(source)
                shutil.copytree(published, source)
    except Exception as exc:  # noqa: BLE001 - the CLI reports every failure and exits nonzero
        print(f"versioned_reports: {exc}", file=sys.stderr)
        return 1
    for version, entry in sorted(catalog["versions"].items()):
        print(
            f"versioned_reports: reports/{version}/ has {entry['count']} run(s) "
            f"from workflow run {entry['workflow_run']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
