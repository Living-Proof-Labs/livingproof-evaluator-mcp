# SPDX-License-Identifier: Apache-2.0
"""Functional tests for publishing reports by version across complete site deployments."""

from __future__ import annotations

import base64
import gzip
import io
import json
import shutil
import zipfile
from hashlib import sha256
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest
from livingproof_results import (
    check_conformance,
    copy_golden,
    golden_run,
    rebuild_index,
    verify_run,
)

from livingproof_evaluator_mcp import versioned_reports as vr


def assemble(results: Path, output: Path) -> None:
    """Assemble a viewer in the test environment, where the optional reporter is absent."""
    check_conformance(results)
    shutil.copytree(results / "runs", output / "runs")
    shutil.copyfile(results / "index.json", output / "index.json")
    (output / "index.html").write_text(
        '<!doctype html><html><head><meta charset="utf-8"><title>Viewer</title></head>'
        "<body>Viewer</body></html>",
        encoding="utf-8",
    )


REPO = "Example/robot-reports"
PREVIOUS = "https://docs.example.com/project/"
LARGE = json.dumps({"samples": [{"step": i, "value": i * 2} for i in range(3000)]}).encode()


def read(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


class FakeGitHub:
    repository = REPO

    def __init__(self, root: Path):
        self.root = root
        self.runs: list[dict] = []
        self.artifacts: dict[int, list[dict]] = {}
        self.archives: dict[int, bytes] = {}
        self.results: dict[int, list[Path]] = {}
        self.versions: dict[str, str] = {}
        self.downloads: list[int] = []
        self.counter = 100

    def add_run(self, run_id: int, version: str, cases: int = 2, **overrides) -> list[str]:
        commit = f"{run_id:040x}"
        run = {
            "id": run_id,
            "head_sha": commit,
            "head_branch": "main",
            "head_repository": {"full_name": REPO},
            "event": "workflow_dispatch",
            "status": "completed",
            "conclusion": "success",
        }
        run.update(overrides)
        self.runs.append(run)
        self.versions[commit] = version
        self.artifacts[run_id] = []
        self.results[run_id] = []
        ids = []
        for case in range(cases):
            self.counter += 1
            result_id = f"0193a8f0-0000-7000-8000-{self.counter:012x}"
            store = self.root / "source" / result_id
            copy_golden(store)
            original = Path(golden_run(store))
            folder = original.parent / result_id
            manifest = read(original / "run.json")
            manifest["id"] = result_id
            manifest["trial"]["name"] = f"case-{case}"
            manifest["provenance"] = {
                "image": {"version": version},
                "ci_run_url": f"https://github.com/{REPO}/actions/runs/{run_id}",
            }
            large = original / "trial" / "large.json"
            large.write_bytes(LARGE)
            manifest["artifacts"].append(
                {
                    "path": "trial/large.json",
                    "sha256": sha256(LARGE).hexdigest(),
                    "media_type": "application/json",
                    "size_bytes": len(LARGE),
                    "title": "Large observations",
                    "description": "Recorded observations.",
                    "role": "file",
                    "producer": "verifier",
                }
            )
            (original / "run.json").write_text(json.dumps(manifest), encoding="utf-8")
            original.rename(folder)
            verify_run(folder)
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w") as archive:
                for path in sorted(folder.rglob("*")):
                    if path.is_file():
                        archive.write(
                            path, f"runs/{result_id}/{path.relative_to(folder).as_posix()}"
                        )
            data = buffer.getvalue()
            artifact_id = self.counter
            self.archives[artifact_id] = data
            self.artifacts[run_id].append(
                {
                    "id": artifact_id,
                    "name": f"livingproof-results-{result_id}-r1",
                    "expired": False,
                    "digest": "sha256:" + sha256(data).hexdigest(),
                }
            )
            self.results[run_id].append(folder)
            ids.append(result_id)
        return ids

    def get(self, path: str):
        if path == "":
            return {"default_branch": "main"}
        if path.startswith("/contents/"):
            commit = path.split("ref=", 1)[1]
            text = f"env:\n  RUNTIME: ghcr.io/example/livingproof:{self.versions[commit]}@sha256:{'a' * 64}\n"
            return {"content": base64.b64encode(text.encode()).decode()}
        if path.startswith("/actions/workflows/qualify.yml/runs?"):
            return {"workflow_runs": sorted(self.runs, key=lambda r: r["id"], reverse=True)}
        if path.startswith("/actions/runs/"):
            run_id = int(path.split("/")[3])
            return {"artifacts": self.artifacts[run_id]}
        raise AssertionError(path)

    def download(self, artifact_id: int) -> bytes:
        self.downloads.append(artifact_id)
        return self.archives[artifact_id]

    def extract(self, data: bytes, destination: Path):
        from livingproof_results_github_actions.adapter import _extract_run_folders

        return _extract_run_folders(data, destination)

    def site(self, name: str, rolling_results: list[Path]) -> Path:
        site = self.root / name
        rolling_input = self.root / (name + "-input")
        (rolling_input / "runs").mkdir(parents=True)
        for folder in rolling_results:
            shutil.copytree(folder, rolling_input / "runs" / folder.name)
        rebuild_index(rolling_input)
        site.mkdir()
        assemble(rolling_input, site / "docs" / "reports")
        return site


class Deployment:
    def __init__(self):
        self.site: Path | None = None
        self.missing: str | None = None

    def fetch(self, url: str):
        if self.site is None:
            return None
        parsed = urlsplit(url)
        prefix = urlsplit(PREVIOUS).path
        assert parsed.path.startswith(prefix)
        relative = unquote(parsed.path[len(prefix) :])
        if relative == self.missing:
            return None
        path = self.site / relative
        return path.read_bytes() if path.is_file() else None


@pytest.fixture
def gh(tmp_path):
    return FakeGitHub(tmp_path)


def ids(site: Path, version: str) -> set[str]:
    return {r["id"] for r in read(site / "reports" / version / "index.json")["runs"]}


def storage(site: Path, relative: str) -> dict:
    text = (site / relative / "index.html").read_text(encoding="utf-8")
    marker = '<script type="application/json" id="versioned-report-storage">'
    assert marker in text
    return json.loads(text.split(marker, 1)[1].split("</script>", 1)[0])


def test_consecutive_deployments_keep_every_version_and_all_cases(gh, monkeypatch, capsys):
    old = gh.add_run(10, "17.9.32", cases=3)
    deployment = Deployment()
    first = gh.site("first", gh.results[10][:1])
    monkeypatch.setattr(vr, "GitHub", lambda repository, token: gh)
    original_publish = vr.publish

    def publish(*args, **kwargs):
        return original_publish(*args, fetch=deployment.fetch, **kwargs)

    monkeypatch.setattr(vr, "publish", publish)
    monkeypatch.setenv("GH_TOKEN", "test-token")
    monkeypatch.setenv("QUALIFICATION_HISTORY", "required")

    def cli(site):
        return vr.main(["--repo", REPO, "--site", str(site), "--previous-site", PREVIOUS])

    assert cli(first) == 0, capsys.readouterr().err
    assert ids(first, "17.9.32") == set(old)
    assert len(read(first / "docs/reports/index.json")["runs"]) == 1
    deployment.site = first

    # The original artifacts can expire: the next deployment restores the published copy.
    for artifact in gh.artifacts[10]:
        artifact["expired"] = True
    new = gh.add_run(20, "17.9.33", cases=3)
    gh.add_run(30, "17.9.34", status="in_progress", conclusion=None)
    gh.add_run(31, "17.9.35", event="pull_request", head_branch="feature")
    second = gh.site("second", gh.results[20])
    assert cli(second) == 0, capsys.readouterr().err

    assert set(read(second / "reports/index.json")["versions"]) == {"17.9.32", "17.9.33"}
    assert ids(second, "17.9.32") == set(old)
    assert ids(second, "17.9.33") == set(new)
    for path in (first / "reports/17.9.32").rglob("*"):
        if path.is_file():
            assert (second / path.relative_to(first)).read_bytes() == path.read_bytes()

    versioned = second / "reports/17.9.33"
    packed = versioned / "runs" / new[0] / "trial/large.json.report-gz"
    assert gzip.decompress(packed.read_bytes()) == LARGE
    assert storage(second, "reports/17.9.33")[f"runs/{new[0]}/trial/large.json"][1] is True

    rolling = storage(second, "docs/reports")
    assert rolling[f"runs/{new[0]}/trial/large.json"] == [
        f"../../reports/17.9.33/runs/{new[0]}/trial/large.json.report-gz",
        True,
    ]
    assert {r["id"] for r in read(second / "docs/reports/index.json")["runs"]} == set(new)

    # Qualifying the same version again replaces only that version.
    deployment.site = second
    replacement = gh.add_run(40, "17.9.33", cases=1)
    third = gh.site("third", gh.results[40])
    assert cli(third) == 0, capsys.readouterr().err
    assert ids(third, "17.9.33") == set(replacement)
    assert ids(third, "17.9.32") == set(old)


def test_first_deployment_backfills_recent_versions_and_skips_cancelled_runs(gh):
    gh.add_run(5, "17.9.31")
    a = gh.add_run(10, "17.9.32")
    b = gh.add_run(20, "17.9.33")
    gh.add_run(30, "17.9.33", conclusion="cancelled")
    site = gh.site("site", gh.results[20])
    catalog = vr.publish(gh, site, PREVIOUS, fetch=Deployment().fetch)
    assert set(catalog["versions"]) == {"17.9.32", "17.9.33"}
    assert ids(site, "17.9.32") == set(a)
    assert ids(site, "17.9.33") == set(b)


@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_failed_restore_stops_deployment(gh, damage):
    result = gh.add_run(10, "17.9.32", cases=1)
    deployment = Deployment()
    first = gh.site("first", gh.results[10])
    vr.publish(gh, first, PREVIOUS, fetch=deployment.fetch)
    deployment.site = first
    relative = f"reports/17.9.32/runs/{result[0]}/run.json"
    if damage == "missing":
        deployment.missing = relative
    else:
        (first / relative).write_text("{}", encoding="utf-8")
    second = gh.site("second", gh.results[10])
    with pytest.raises(vr.VersionedReportsError, match="Refusing to"):
        vr.publish(gh, second, PREVIOUS, fetch=deployment.fetch)
    assert not (second / "reports").exists()
    assert (second / "docs/reports/runs" / result[0] / "trial/large.json").read_bytes() == LARGE


def test_rolling_evidence_is_compressed_when_its_run_is_not_yet_versioned(gh):
    gh.add_run(10, "17.9.32", cases=1)
    running = gh.add_run(20, "17.9.33", cases=1, status="in_progress", conclusion=None)
    site = gh.site("site", gh.results[20])
    vr.publish(gh, site, PREVIOUS, fetch=Deployment().fetch)
    relative = f"runs/{running[0]}/trial/large.json"
    mapping = storage(site, "docs/reports")
    assert mapping[relative] == [relative + ".report-gz", True]
    assert (
        gzip.decompress((site / "docs/reports" / (relative + ".report-gz")).read_bytes()) == LARGE
    )


@pytest.fixture(autouse=True)
def use_test_assembler(monkeypatch):
    monkeypatch.setitem(vr.publish.__kwdefaults__, "assemble", assemble)
