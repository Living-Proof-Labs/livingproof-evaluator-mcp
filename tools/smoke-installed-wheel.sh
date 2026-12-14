#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail
source_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
dist=$(realpath "${1:?path to package-python output required}")
(cd "$dist" && sha256sum --strict -c SHA256SUMS)
shopt -s nullglob
case "${2:-}" in
  "") archives=("$dist"/*.whl) ;;
  --source) archives=("$dist"/*.tar.gz) ;;
  *) echo "Unexpected archive option" >&2; exit 2 ;;
esac
test "${#archives[@]}" -eq 1
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
# Prepare the locked umbrella CLI without an editable checkout or candidate.
export UV_PROJECT_ENVIRONMENT="$scratch/venv"
uv sync --locked --no-install-project --no-python-downloads
# pip accepts the long PEP 440 candidate versions output by Release Action.
"$scratch/venv/bin/python" -m ensurepip
"$scratch/venv/bin/python" -m pip install --no-index --no-deps --no-build-isolation "${archives[0]}"
cd "$scratch"
unset PYTHONPATH
"$scratch/venv/bin/livingproof" evaluator-mcp --help
"$scratch/venv/bin/livingproof" evaluator-mcp status | grep -F 'offline report composition'
# Exercise the Results and descriptor fixtures outside the checkout against the installed wheel.
"$scratch/venv/bin/python" -I - <<'PY'
import sys
from pathlib import Path

from livingproof_evaluator_mcp import _offline_fake, results_advisory

for module in (_offline_fake, results_advisory):
    assert Path(module.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
PY
"$scratch/venv/bin/python" -I -m pytest -q -p no:cacheprovider --import-mode=importlib \
  "$source_root/tests/test_results_advisory.py" "$source_root/tests/test_installed_offline_descriptor.py"
