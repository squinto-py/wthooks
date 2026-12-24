#!/usr/bin/env bash
# Demo: a commit that should be blocked passes in one worktree, and the doctor says why.
# Uses a temporary folder, fake keys and its own git config. Leaves nothing behind.
set -euo pipefail
here=$(cd "$(dirname "$0")/.." && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
unset "${!GIT_@}"
export HOME="$work/home" GIT_CONFIG_GLOBAL="$work/home/.gitconfig" GIT_CONFIG_NOSYSTEM=1 PYTHONDONTWRITEBYTECODE=1
mkdir -p "$HOME"
git config --global user.name Demo
git config --global user.email demo@example.invalid
git config --global init.defaultBranch main

say() { printf '\n== %s\n' "$*"; }

# Creates the same files and the same setting as `npx husky` 9.
install_husky() {
  mkdir -p .husky/_
  echo '*' >.husky/_/.gitignore
  # shellcheck disable=SC2016
  printf '#!/usr/bin/env sh\ns=$(dirname "$(dirname "$0")")/$(basename "$0")\n[ ! -f "$s" ] && exit 0\nsh -e "$s" "$@"\n' >.husky/_/h
  # shellcheck disable=SC2016
  printf '#!/usr/bin/env sh\n. "$(dirname "$0")/h"' >.husky/_/pre-commit
  chmod +x .husky/_/pre-commit
  git config core.hooksPath .husky/_
}

try_commit() {
  echo 'api_key = "FAKE-KEY-0000"' >settings.py
  git add settings.py
  if git commit -qm "add settings"; then
    echo "RESULT: the commit PASSED"
    git reset -q --soft HEAD~1
  else
    echo "RESULT: the commit was BLOCKED"
  fi
  git rm -q --cached settings.py
  rm settings.py
}

say "A repository with a Husky pre-commit hook that rejects fake keys"
git init -q "$work/shop"
cd "$work/shop"
mkdir .husky
cat >.husky/pre-commit <<'HOOK'
if git diff --cached | grep '^+' | grep -q 'FAKE-KEY-[0-9]'; then
  echo "pre-commit: this commit adds a key"
  exit 1
fi
HOOK
git add -A
git commit -qm "add the hook"
install_husky
cat .husky/pre-commit

say "Commit a fake key in the main checkout"
try_commit

say "Commit the same fake key in a new worktree"
git worktree add -q "$work/shop-agent" -b agent
cd "$work/shop-agent"
try_commit

say "Ask the doctor"
status=0
"$here/wthooks.py" doctor "$work" || status=$?
[ "$status" = 1 ] || { echo "demo: expected exit status 1, got $status" >&2; exit 1; }

say "Apply the fix (the demo stands in for npm and Husky), then commit again"
install_husky
try_commit
"$here/wthooks.py" doctor "$work"
