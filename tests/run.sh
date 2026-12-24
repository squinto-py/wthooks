#!/usr/bin/env bash
# Runs every test in its own process, up to 8 at a time. Offline. Usage: tests/run.sh
set -euo pipefail
cd "$(dirname "$0")/.."
python=${PYTHON:-python3}
logs=$(mktemp -d)
trap 'rm -rf "$logs"' EXIT
export PYTHONDONTWRITEBYTECODE=1 python logs

tests=$("$python" - <<'PY'
import unittest

stack = [unittest.defaultTestLoader.discover(".")]
while stack:
    item = stack.pop()
    if isinstance(item, unittest.TestSuite):
        stack.extend(item)
    else:
        print(item.id())
PY
)
status=0
# shellcheck disable=SC2016 # the inner shell expands these
printf '%s\n' "$tests" | xargs -P 8 -I{} sh -c '"$python" -m unittest {} >"$logs/{}" 2>&1 || { cat "$logs/{}"; exit 1; }' || status=1
echo "$("$python" --version), $(git version)"
cat "$logs"/* | awk '/^Ran / {n += $2} /skipped=1/ {s++} END {printf "%d tests, %d skipped: ", n, s}'
if [ "$status" = 0 ]; then echo PASS; else echo FAIL; fi
exit "$status"
