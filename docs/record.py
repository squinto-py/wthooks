#!/usr/bin/env python3
"""Records what Git and the doctor really do, and writes it into docs/explorer.html. Usage: docs/record.py

Each setup is a repository with a main checkout and one linked worktree, in a temporary folder with its own Git config.
The script commits a fake key in both, asks the doctor, runs the fix that the doctor prints, and does it all again.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PAGE = ROOT / "docs" / "explorer.html"
HOOK = """#!/bin/sh
if git diff --cached | grep '^+' | grep -q 'FAKE-KEY-[0-9]'; then
  echo "pre-commit: this commit adds a key"
  exit 1
fi
"""


def run(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(args, cwd=cwd, env=ENV, check=check, capture_output=True, text=True)


def hook(path: Path, mode: int = 0o755, text: str = HOOK) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)


def save(repo: Path) -> None:
    run(repo, "git", "add", "-A")
    run(repo, "git", "commit", "-qm", "add the hook")


def install_husky(checkout: Path) -> None:
    """Creates the same files and the same setting as `npx husky` 9, like examples/demo.sh."""
    shims = checkout / ".husky" / "_"
    hook(shims / "h", 0o644, '#!/usr/bin/env sh\ns=$(dirname "$(dirname "$0")")/$(basename "$0")\n[ ! -f "$s" ] && exit 0\nsh -e "$s" "$@"\n')
    hook(shims / "pre-commit", 0o755, '#!/usr/bin/env sh\n. "$(dirname "$0")/h"')
    (shims / ".gitignore").write_text("*\n")
    run(checkout, "git", "config", "core.hooksPath", ".husky/_")


def worktree(repo: Path, start: str = "HEAD") -> Path:
    run(repo, "git", "worktree", "add", "-q", "../shop-agent", "-b", "agent", start)
    return repo.parent / "shop-agent"


def plain(repo: Path) -> None:
    hook(repo / ".git/hooks/pre-commit")
    worktree(repo)


def husky(repo: Path) -> None:
    hook(repo / ".husky/pre-commit")
    save(repo)
    install_husky(repo)
    worktree(repo)


def committed_folder(repo: Path) -> None:
    hook(repo / ".githooks/pre-commit")
    save(repo)
    run(repo, "git", "config", "core.hooksPath", ".githooks")
    worktree(repo, "HEAD~1")


def private_folder(repo: Path) -> None:
    hook(repo / ".git/hooks/pre-commit")
    (repo / ".git/hooks/pre-commit").unlink()
    worktree(repo)
    hook(repo / ".git/worktrees/shop-agent/hooks/pre-commit")


def global_path(repo: Path) -> None:
    hook(repo / ".git/hooks/pre-commit")
    hook(Path(ENV["HOME"]) / "githooks/commit-msg", text="#!/bin/sh\n")
    run(repo, "git", "config", "--global", "core.hooksPath", "~/githooks")
    worktree(repo)


def not_executable(repo: Path) -> None:
    hook(repo / ".git/hooks/pre-commit", 0o644)
    worktree(repo)


def misspelled(repo: Path) -> None:
    hook(repo / "check-keys")
    save(repo)
    run(repo, "git", "config", "hook.keys.command", "./check-keys")
    run(repo, "git", "config", "hook.keys.event", "precommit")
    worktree(repo)


SETUPS = [
    (husky, "Husky 9", "Husky points core.hooksPath at .husky/_, a folder that Git ignores. A new worktree doesn't have it."),
    (committed_folder, "Committed hooks folder", "core.hooksPath is .githooks. The agent branch is older than that folder."),
    (private_folder, "Hook in the wrong Git folder", "A script used git rev-parse --git-dir and put the hook in the worktree's private Git folder."),
    (global_path, "Global core.hooksPath", "Your own ~/.gitconfig sets a hooks folder, and it hides the hook of the repository."),
    (not_executable, "Hook without the executable bit", "The hook is in .git/hooks, but nobody ran chmod +x."),
    (misspelled, "Misspelled event in config", "hook.keys.event says precommit. Git knows only pre-commit."),
    (plain, "Script in .git/hooks", "The classic setup. All worktrees share this folder, so the hook runs in all of them."),
]


def try_commit(checkout: Path) -> dict:
    (checkout / "settings.py").write_text('api_key = "FAKE-KEY-0000"\n')
    run(checkout, "git", "add", "settings.py")
    done = run(checkout, "git", "commit", "-qm", "add settings", check=False)
    if done.returncode == 0:
        run(checkout, "git", "reset", "-q", "--soft", "HEAD~1")
    run(checkout, "git", "rm", "-q", "--cached", "settings.py")
    (checkout / "settings.py").unlink()
    return {"blocked": done.returncode != 0, "says": (done.stdout + done.stderr).strip()}


def observe(repo: Path) -> dict:
    def doctor(*args: str) -> str:
        return run(repo, sys.executable, str(ROOT / "wthooks.py"), "doctor", *args, check=False).stdout

    commits = {tree: try_commit(repo.parent / tree) for tree in ("shop", "shop-agent")}
    found = json.loads(doctor("--json"))["repos"][0]["worktrees"]
    return {"commits": commits, "states": [t["state"] for t in found], "doctor": doctor().rstrip(), "found": found}


def record(setup, title: str, about: str) -> dict:
    with tempfile.TemporaryDirectory() as folder:
        work = Path(folder).resolve()
        ENV.update(HOME=str(work / "home"), GIT_CONFIG_GLOBAL=str(work / "home/.gitconfig"))
        (work / "home").mkdir()
        for key, value in {"user.name": "Demo", "user.email": "demo@example.invalid", "init.defaultBranch": "main"}.items():
            run(work, "git", "config", "--global", key, value)
        repo = work / "shop"
        run(work, "git", "init", "-q", str(repo))
        run(repo, "git", "commit", "-q", "--allow-empty", "-m", "start")
        setup(repo)
        before = observe(repo)
        fixes = list(dict.fromkeys(f["fix"][0] for t in before.pop("found") for f in t["findings"]))
        after = None
        if fixes:
            for fix in fixes:
                if fix.endswith("npx husky"):
                    install_husky(work / "shop-agent")  # stands in for npm and Husky
                else:
                    run(repo, "sh", "-ec", fix)
            after = observe(repo)
            after.pop("found")
        entry = {"title": title, "about": about, "fixes": fixes, "before": before, "after": after}
        return json.loads(json.dumps(entry).replace(str(work), "/tmp/demo"))


ENV = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
ENV.update(GIT_CONFIG_NOSYSTEM="1", PYTHONDONTWRITEBYTECODE="1", LC_ALL="C")

if __name__ == "__main__":
    if not shutil.which("git"):
        sys.exit("record: needs git")
    data = json.dumps([record(*s) for s in SETUPS], indent=1).replace("</", "<\\/")
    page = PAGE.read_text()
    new, count = re.subn(r'(<script type="application/json" id="data">\n).*?(\n</script>)', lambda m: m[1] + data + m[2], page, flags=re.DOTALL)
    if count != 1:
        sys.exit(f"record: no data block in {PAGE}")
    PAGE.write_text(new)
