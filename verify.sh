#!/bin/bash
# Acceptance for the builder. Do not edit.
set -e
cd "$(dirname "$0")"
export UV_OFFLINE=1
git diff --quiet e453740 -- tests || { echo "FAIL: locked tests changed"; exit 1; }
test -z "$(git status --porcelain -- tests)" || { echo "FAIL: locked tests changed (uncommitted)"; exit 1; }
uv run --frozen ruff check
uv run --frozen pytest -q -p no:cacheprovider
echo VERIFY_OK
