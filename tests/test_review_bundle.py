# SPDX-License-Identifier: Apache-2.0
import base64
import io
import json
import os
import stat
import subprocess
import sys
import zipfile
from pathlib import Path, PurePosixPath

import pytest

from livingproof_evaluator_mcp import review_bundle, submit_review

IMAGE = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jf2sAAAAASUVORK5CYII="
)
MARKDOWN = b"# Finding\n\n![Chart](../figures/Heading chart.png)\n"
RICH = [("notes/review.md", MARKDOWN), ("figures/Heading chart.png", IMAGE)]


def encoded_zip(files):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", compression=zipfile.ZIP_DEFLATED) as out:
        for name, contents in files:
            out.writestr(name, contents)
    return base64.b64encode(data.getvalue()).decode("ascii")


def test_keeps_relative_markdown_and_image_bytes():
    assert review_bundle.decode_bundle(encoded_zip(RICH)) == {
        PurePosixPath(path): body for path, body in RICH
    }


def test_optional_zip_directory_entry_is_not_a_file():
    assert len(review_bundle.decode_bundle(encoded_zip([("notes/", b""), *RICH]))) == 2


@pytest.mark.parametrize(
    "extra",
    [
        ("other.md", b"Second review"),
        ("figures/other.svg", b"<svg/>"),
        ("figures/wrong.png", b"not a PNG"),
        ("figures/Heading Chart.png", IMAGE),
        ("Figures/another.png", IMAGE),
        ("figures/Heading chart.png/nested.png", IMAGE),
        ("figures/../escaped.png", IMAGE),
    ],
)
def test_rejects_unsupported_or_ambiguous_bundles(extra):
    with pytest.raises(ValueError):
        review_bundle.decode_bundle(encoded_zip([*RICH, extra]))


@pytest.mark.parametrize("encoded", ["#not-base64", "YQ==", "A" * (review_bundle.MAX_ENCODED + 1)])
def test_rejects_invalid_archive_input(encoded):
    with pytest.raises(ValueError):
        review_bundle.decode_bundle(encoded)


def test_rejects_expansion_beyond_write_limit():
    files = [("review.md", b"A" * (review_bundle.MAX_CONTENT + 1))]
    with pytest.raises(ValueError, match="unpacked size"):
        review_bundle.decode_bundle(encoded_zip(files))


def test_rejects_nonregular_entries():
    sym = zipfile.ZipInfo("figures/link.png")
    sym.create_system = 3
    sym.external_attr = (stat.S_IFLNK | 0o777) << 16
    with pytest.raises(ValueError, match="regular files"):
        review_bundle.decode_bundle(encoded_zip([*RICH, (sym, b"heading.png")]))


def test_receipt_keeps_exact_inputs_and_places_files_under_bundle(tmp_path):
    payload = {
        "run_id": "01a26a00-0000-7000-8000-000000000006",
        "run_sha256": "a" * 64,
        "request_id": "rich-review-01",
        "verdict": "ADVISORY",
        "rationale": "The approved review is in the bundle.",
        "review_bundle": encoded_zip(RICH),
    }
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"inputs": payload}), encoding="utf-8")
    environment = os.environ | {
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REPOSITORY": "Example/robot-reports",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_WORKFLOW_REF": f"Example/robot-reports/{submit_review.WORKFLOW}@refs/heads/main",
        "GITHUB_RUN_ID": "42",
        "LIVINGPROOF_REVIEWER_IDS": "312949",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_ACTOR": "aroller",
        "GITHUB_ACTOR_ID": "312949",
        "GITHUB_TRIGGERING_ACTOR": "aroller",
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_EVENT_PATH": str(event),
    }
    result = subprocess.run(
        [sys.executable, str(Path(submit_review.__file__))],
        env=environment,
        capture_output=True,
        check=True,
    )
    assert payload["review_bundle"].encode() not in result.stdout + result.stderr
    assert json.loads((tmp_path / "submitted-payload.json").read_text()) == payload
    for path, body in RICH:
        assert (tmp_path / "review-bundle" / path).read_bytes() == body
    with pytest.raises(ValueError, match="already present"):
        submit_review.write_receipt(tmp_path, payload)


def test_invalid_bundle_does_not_leave_a_receipt(tmp_path):
    with pytest.raises(ValueError):
        submit_review.write_receipt(tmp_path, {"review_bundle": "invalid"})
    assert list(tmp_path.iterdir()) == []
