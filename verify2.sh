#!/bin/bash
set -e
cd "$(dirname "$0")"
export UV_OFFLINE=1
bash verify.sh
git diff --quiet HEAD -- tests_regress || { echo "FAIL: regression tests changed"; exit 1; }
test -z "$(git status --porcelain -- tests_regress)" || { echo "FAIL: regression tests uncommitted or changed"; exit 1; }
uv run --frozen pytest -q -p no:cacheprovider tests_regress
echo VERIFY2_OK
