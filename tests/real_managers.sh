#!/usr/bin/env bash
# Checks the claims in the README against real Husky, Lefthook, prek and pre-commit, which must be on PATH.
# For each one: the doctor's verdict on a new worktree must match what a commit does there.
# Usage: tests/real_managers.sh [husky] [lefthook] [prek] [pre-commit]    (default: all)
set -euo pipefail
here=$(cd "$(dirname "$0")/.." && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
unset "${!GIT_@}"
export HOME="$work/home" GIT_CONFIG_GLOBAL="$work/home/.gitconfig" GIT_CONFIG_NOSYSTEM=1 PYTHONDONTWRITEBYTECODE=1
mkdir -p "$HOME"
git config --global user.name Test
git config --global user.email test@example.invalid
git config --global init.defaultBranch main

die() { echo "FAIL: $*" >&2; exit 1; }

blocked() { # does a commit with a fake key fail in worktree $1?
  echo FAKE-KEY >"$1/leak"
  git -C "$1" add leak
  ! git -C "$1" commit -qm leak >/dev/null 2>&1
}

expect() { # $1 worktree, $2 blocked|passes
  local result=passes verdict=blocked
  if blocked "$1"; then result=blocked; fi
  "$here/wthooks.py" doctor "$1" --json >"$work/report" || true
  python3 - "$work/report" "$1" <<'PY' || verdict=passes
import json, sys
report = json.load(open(sys.argv[1]))
trees = {t["path"]: t["state"] for r in report["repos"] for t in r["worktrees"]}
sys.exit(trees[sys.argv[2]] != "ok")
PY
  echo "$(basename "$1"): commit $result, doctor expects: $verdict"
  [ "$result" = "$2" ] || die "expected: $2"
  [ "$verdict" = "$2" ] || die "the doctor disagrees with git"
}

work=$(cd "$work" && pwd -P)
for tool in "${@:-husky lefthook prek pre-commit}"; do for name in $tool; do
  repo="$work/$name"
  git init -q "$repo"
  cd "$repo"
  check='! git diff --cached | grep -q FAKE-KE[Y]'
  case $name in
    husky) mkdir .husky && echo "$check" >.husky/pre-commit ;;
    lefthook) printf 'pre-commit:\n  commands:\n    keys:\n      run: "%s"\n' "$check" >lefthook.yml ;;
    prek | pre-commit)
      printf 'repos:\n- repo: local\n  hooks:\n  - {id: keys, name: keys, language: system, pass_filenames: false, entry: sh check.sh}\n' >.pre-commit-config.yaml
      echo "$check" >check.sh ;;
  esac
  git add -A
  git commit -qm setup
  expect "$repo" passes # configured, but not installed
  git reset -q --hard HEAD~1
  if [ "$name" = husky ]; then husky; else "$name" install; fi >/dev/null
  expect "$repo" blocked
  git worktree add -q "$repo-worktree"
  if [ "$name" = husky ]; then
    expect "$repo-worktree" passes
    git -C "$repo-worktree" reset -q --hard HEAD~1
    (cd "$repo-worktree" && husky)
  fi
  expect "$repo-worktree" blocked
done; done

# With Git 2.54, the printed fix must work with the real installers while a global core.hooksPath is set.
if ! git -C "$repo" -c hook.probe.command=true -c hook.probe.event=pre-push hook list pre-push >/dev/null 2>&1; then
  echo "PASS (skipped the fixes, which need Git 2.54)"
  exit 0
fi
mkdir "$HOME/hooks"
printf '#!/bin/sh\ntouch "%s/global-hook-ran"\n' "$work" >"$HOME/hooks/commit-msg"
chmod +x "$HOME/hooks/commit-msg"
for tool in "${@:-lefthook pre-commit husky}"; do for name in $tool; do
  case $name in lefthook | pre-commit | husky) ;; *) continue ;; esac
  git config --global --unset core.hooksPath || true
  repo="$work/$name-global"
  git clone -q "$work/$name" "$repo"
  git config --global core.hooksPath "$HOME/hooks"
  expect "$repo" passes
  git -C "$repo" reset -q --hard HEAD~1
  fix=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["repos"][0]["worktrees"][0]["findings"][0]["fix"][0])' "$work/report")
  echo "  fix: $fix"
  bash -c "${fix/npm install && npx husky/husky}" >/dev/null # the real husky, without a download
  rm -f "$work/global-hook-ran"
  git -C "$repo" commit -q --allow-empty -m clean 2>/dev/null || die "the fix broke clean commits"
  [ -e "$work/global-hook-ran" ] || die "the fix turned off the global hook"
  expect "$repo" blocked
done; done
echo PASS
