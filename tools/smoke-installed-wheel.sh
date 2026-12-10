#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail
dist=$(realpath "${1:?path to package-python output required}")
(cd "$dist" && sha256sum --strict -c SHA256SUMS)
shopt -s nullglob
wheels=("$dist"/*.whl)
test "${#wheels[@]}" -eq 1
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
# Prepare the locked umbrella CLI without an editable checkout or candidate.
export UV_PROJECT_ENVIRONMENT="$scratch/venv"
uv sync --locked --no-install-project --no-python-downloads
# pip accepts the long PEP 440 candidate versions output by Release Action.
"$scratch/venv/bin/python" -m ensurepip
"$scratch/venv/bin/python" -m pip install --no-index --no-deps "${wheels[0]}"
cd "$scratch"
unset PYTHONPATH
"$scratch/venv/bin/livingproof" evaluator-mcp --help
"$scratch/venv/bin/livingproof" evaluator-mcp status | grep -F 'scaffold only'
