"""Temporary repositories for the tests. Nothing here reads the real git config or home folder."""
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FAKE = "FAKE-KEY-0000"
# The pattern does not match its own text, so that committing the hook itself is allowed.
CHECK = "git diff --cached | grep -q 'FAKE-KE[Y]' && { echo 'blocked: fake key' >&2; exit 1; }\nexit 0\n"
HOOK = "#!/bin/sh\n" + CHECK
GIT = tuple(int(n) for n in re.findall(r"\d+", subprocess.check_output(["git", "version"], text=True))[:2])

BRANCH = set("abcdefghijklmnopqrstuvwxyz0123456789-/")

HUSKY_SHIM = '#!/usr/bin/env sh\n. "$(dirname "$0")/h"'
HUSKY_H = '#!/usr/bin/env sh\nn=$(basename "$0")\ns=$(dirname "$(dirname "$0")")/$n\n[ ! -f "$s" ] && exit 0\nsh -e "$s" "$@"\n'
HUSKY_EVENTS = ["pre-commit", "commit-msg", "pre-push", "post-checkout"]
# Does what `husky [dir]` 9 does, so that the printed fix can be run offline.
FAKE_HUSKY = f"""#!{sys.executable}
import os, subprocess, sys
args = [a for a in sys.argv[1:] if a not in ("exec", "husky")]
if args == ["install"]:
    sys.exit(0)
folder = args[0] if args else ".husky"
subprocess.check_call(["git", "config", "core.hooksPath", folder + "/_"])
os.makedirs(folder + "/_", exist_ok=True)
files = {{"h": {HUSKY_H!r}, ".gitignore": "*"}}
files.update({{e: {HUSKY_SHIM!r} for e in {HUSKY_EVENTS!r}}})
for name, text in files.items():
    path = os.path.join(folder, "_", name)
    with open(path, "w") as f:
        f.write(text)
    os.chmod(path, 0o755)
"""
# Does what `lefthook install`, `prek install --git-dir` and `pre-commit install` do: write shims, or refuse.
FAKE_INSTALLER = f"""#!{sys.executable}
import os, subprocess, sys
name = os.path.basename(sys.argv[0])
if sys.argv[1] == "run":
    sys.exit(subprocess.call(["sh", "-c", {CHECK!r}]))
common = subprocess.check_output(["git", "rev-parse", "--git-common-dir"], text=True).strip()
folder = common + "/hooks"
hooks_path = subprocess.run(["git", "config", "core.hooksPath"], capture_output=True, text=True)
if hooks_path.returncode == 0:
    if "--force" in sys.argv:
        folder = hooks_path.stdout.strip()
    elif name == "lefthook" or hooks_path.stdout.strip():
        sys.exit(name + ": core.hooksPath is set")
os.makedirs(folder, exist_ok=True)
path = folder + "/pre-commit"
with open(path, "w") as f:
    f.write("#!/bin/sh\\n# " + name + " run\\n# pre-commit.com\\n" + {CHECK!r})
os.chmod(path, 0o755)
"""


class RepoCase(unittest.TestCase):
    def setUp(self):
        self.dir = Path(os.path.realpath(tempfile.mkdtemp(prefix="wthooks-test-")))
        self.addCleanup(shutil.rmtree, self.dir)
        self.bin = self.dir / "bin"
        self.count = itertools.count(1)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(
            HOME=str(self.dir / "home"),
            GIT_CONFIG_GLOBAL=str(self.dir / "home/.gitconfig"),
            GIT_CONFIG_NOSYSTEM="1",
            PATH=f"{self.bin}:{os.environ['PATH']}",
        )
        (self.dir / "home").mkdir()
        for name in ("npm", "npx", "pnpm"):
            self.tool(name, FAKE_HUSKY)
        for name in ("lefthook", "pre-commit"):
            self.tool(name, FAKE_INSTALLER)
        self.git(self.dir, "config", "--global", "user.name", "Test")
        self.git(self.dir, "config", "--global", "user.email", "test@example.invalid")
        self.git(self.dir, "config", "--global", "init.defaultBranch", "main")
        self.repo = self.new_repo("app")

    # building

    def tool(self, name, text):
        self.write(self.bin / name, text, 0o755)

    def write(self, path, text, mode=0o644):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        path.chmod(mode)
        return path

    def git(self, cwd, *args, **env):
        done = subprocess.run(
            ["git", "-C", str(cwd), *args],
            env={**self.env, **env}, capture_output=True, encoding="utf-8", errors="surrogateescape", check=False,
        )
        self.assertEqual(done.returncode, 0, f"git {args}: {done.stderr}")
        return done.stdout.strip()

    def new_repo(self, name):
        repo = self.dir / name
        self.git(self.dir, "init", "-q", str(repo))
        self.write(repo / "README", "x\n")
        self.save(repo)
        return repo

    def save(self, tree):
        self.git(tree, "add", "-A")
        self.git(tree, "commit", "-q", "--no-verify", "-m", "setup")

    def worktree(self, name="agent-1", base="HEAD", repo=None):
        path = self.dir / name
        self.git(repo or self.repo, "worktree", "add", "-q", "--no-track", "-b", f"wt{next(self.count)}" if set(name) - BRANCH else name, str(path), base)
        return path

    def husky(self, repo=None, events=("pre-commit",)):
        repo = repo or self.repo
        for event in events:
            self.write(repo / ".husky" / event, CHECK)
        self.save(repo)
        self.shell(repo, "npx husky")

    # observing

    def shell(self, cwd, command):
        done = subprocess.run(command, shell=True, cwd=cwd, env=self.env, capture_output=True, text=True, check=False)
        self.assertEqual(done.returncode, 0, f"{command}\n{done.stdout}{done.stderr}")
        return done.stdout

    def commit_is_blocked(self, tree, text=FAKE):
        """The ground truth: try to commit a fake key."""
        leak = self.write(Path(tree) / "leak.txt", text + "\n")
        self.git(tree, "add", "leak.txt")
        head = self.git(tree, "rev-parse", "HEAD")
        done = subprocess.run(
            ["git", "-C", str(tree), "commit", "-m", "leak"], env=self.env, capture_output=True, text=True, check=False
        )
        if done.returncode == 0:
            self.git(tree, "reset", "-q", "--soft", head)
        self.git(tree, "rm", "-q", "--cached", "leak.txt")
        leak.unlink()
        return done.returncode != 0

    def push_is_blocked(self, bare):
        """The ground truth for a bare repository: push to it."""
        done = subprocess.run(
            ["git", "-C", str(self.repo), "push", "-q", str(bare), f"HEAD:refs/heads/push-{next(self.count)}"],
            env=self.env, capture_output=True, text=True, check=False,
        )
        return done.returncode != 0

    def run_doctor(self, *args, cwd=None, **env):
        return subprocess.run(
            [sys.executable, str(ROOT / "wthooks.py"), "doctor", *map(str, args)],
            cwd=cwd or self.repo, env={**self.env, **env}, capture_output=True, text=True, check=False,
        )

    def doctor(self, *args, **options):
        done = self.run_doctor(*args, "--json", **options)
        self.assertTrue(done.stdout, done.stderr)
        report = json.loads(done.stdout)
        report["status"] = done.returncode
        return report

    def tree(self, path, **options):
        """The doctor's report for one worktree."""
        report = self.doctor(**options)
        return next(t for r in report["repos"] for t in r["worktrees"] if t["path"] == str(path))

    def only_finding(self, path, code, level="fail", **options):
        found = self.tree(path, **options)["findings"]
        self.assertEqual([(f["code"], f["level"]) for f in found], [(code, level)], found)
        return found[0]

    def assert_fix_works(self, tree, finding, bystanders=()):
        """A commit with a fake key passes. After the printed fix, it is blocked, and a clean commit passes.

        The fix must not change what happens in any other worktree, or in the bystanders.
        """
        self.assertFalse(self.commit_is_blocked(tree), "the fixture is not broken")
        others = [t["path"] for r in self.doctor()["repos"] for t in r["worktrees"] if t["path"] != str(tree) and t["branch"] != "(bare)"]
        others += map(str, bystanders)
        before = {o: self.commit_is_blocked(o) for o in others}
        for fix in finding["fix"]:
            self.shell(self.dir, fix)
        self.assertTrue(self.commit_is_blocked(tree), finding["fix"])
        for other in others:
            if before[other] or other in map(str, bystanders):
                self.assertEqual(self.commit_is_blocked(other), before[other], f"the fix changed {other}")
        self.assertFalse(self.commit_is_blocked(tree, "harmless"), "the fix must not break commits")
        after = self.tree(tree)
        self.assertNotEqual(after["state"], "fail", after["findings"])
