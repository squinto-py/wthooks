"""The command: what it finds, what it returns, and that it changes nothing."""
import contextlib
import io
import os
import subprocess
import sys
import unittest
from pathlib import Path

import wthooks
from tests.support import GIT, HOOK, ROOT, RepoCase


def snapshot(folder):
    """Every path below `folder`, with its mode, modification time and content."""
    seen = {}
    for base, folders, files in os.walk(folder):
        for name in folders + files:
            path = os.path.join(base, name)
            info = os.lstat(path)
            content = Path(path).read_bytes() if os.path.isfile(path) else None
            seen[path] = (info.st_mode, info.st_mtime_ns, content)
    return seen


class Command(RepoCase):
    def broken_repo(self):
        self.husky(events=("pre-commit", "commit-msg"))
        return self.worktree()

    def test_changes_nothing_and_runs_no_hook(self):
        self.broken_repo()
        self.write(self.repo / ".husky/pre-commit", f"touch {self.dir}/a-hook-ran\n")
        os.utime(self.repo / "README")  # a stale index entry that `git status` would refresh
        before = snapshot(self.dir)
        self.assertEqual(self.run_doctor().returncode, 1)
        self.assertEqual(self.run_doctor(self.dir, "--json").returncode, 1)
        self.assertEqual(snapshot(self.dir), before)

    def test_runs_no_command_that_the_repository_configures(self):
        self.write(self.repo / ".githooks/pre-commit", HOOK)
        self.save(self.repo)
        self.git(self.repo, "config", "core.hooksPath", ".githooks")
        self.git(self.repo, "config", "core.fsmonitor", f"touch {self.dir}/ran; false")
        self.git(self.repo, "ls-files")
        self.assertTrue((self.dir / "ran").exists(), "the fixture does not work")
        (self.dir / "ran").unlink()
        self.assertEqual(self.run_doctor().returncode, 1)
        self.assertFalse((self.dir / "ran").exists())

    def test_submodule(self):
        self.write(self.repo / ".githooks/pre-commit", HOOK, 0o755)
        self.save(self.repo)
        parent = self.new_repo("parent")
        self.git(parent, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(self.repo), "deps/sub")
        sub = parent / "deps/sub"
        self.git(sub, "config", "core.hooksPath", ".githooks")
        self.assertTrue(self.commit_is_blocked(sub))
        self.assertEqual(self.tree(sub, cwd=sub)["state"], "ok")
        linked = self.worktree("sub-linked", repo=sub)
        self.assertEqual([self.tree(p, cwd=linked)["state"] for p in (sub, linked)], ["ok", "ok"])
        self.git(sub, "config", "--unset", "core.hooksPath")
        self.write(sub / "lefthook.yml", "pre-commit:\n  jobs: []\n")
        self.only_finding(sub, "lefthook-shim-missing", cwd=sub)

    def test_separate_git_folder(self):
        repo = self.dir / "checkout"
        self.git(self.dir, "init", "-q", "--separate-git-dir", str(self.dir / "sep.git"), str(repo))
        self.write(repo / ".githooks/pre-commit", HOOK, 0o755)
        self.save(repo)
        self.git(repo, "config", "core.hooksPath", ".githooks")
        linked = self.worktree("linked", repo=repo)
        self.assertEqual([self.tree(p, cwd=repo)["state"] for p in (repo, linked)], ["ok", "ok"])
        trees = self.doctor(cwd=linked)["repos"][0]["worktrees"]
        self.assertEqual([t["state"] for t in trees], ["skipped", "ok"], "Git cannot tell where the main checkout is")

    def test_exit_status(self):
        self.assertEqual(self.run_doctor().returncode, 0)
        self.write(self.repo / ".git/hooks/pre-commit", HOOK)
        self.assertEqual(self.run_doctor().returncode, 1)
        self.assertEqual(self.run_doctor(self.dir / "missing").returncode, 2)
        self.assertEqual(self.run_doctor(self.dir / "home").returncode, 2)

    def test_text_report(self):
        tree = self.broken_repo()
        done = self.run_doctor()
        self.assertIn("OK       app      main     runs pre-commit, commit-msg\n", done.stdout)
        self.assertIn("FAIL     agent-1  agent-1  runs no hooks\n", done.stdout)
        self.assertIn(f"    fix  cd {tree} && npm install && npx husky\n", done.stdout)
        self.assertIn("Hooks do not run as set up in 1 of 2 worktrees", done.stdout)

    def test_same_problem_in_many_worktrees_is_explained_once(self):
        self.broken_repo()
        self.worktree("agent-2")
        out = self.run_doctor().stdout
        self.assertEqual(out.count("    why  "), 1)
        self.assertEqual(out.count("    fix  "), 2)
        self.assertIn("hooks-path-broken: agent-1, agent-2", out)

    def test_finds_every_repository_below_a_folder_once(self):
        self.broken_repo()  # agent-1 is a sibling folder that belongs to app
        other = self.new_repo("group/other")
        self.new_repo("node_modules/ignored")
        self.assertEqual([r["path"] for r in self.doctor(self.dir)["repos"]], [str(self.repo), str(other)])
        self.assertEqual(len(self.doctor(self.dir, "--depth", 1)["repos"]), 1)
        negative = self.run_doctor(self.dir, "--depth", -1)
        self.assertEqual(negative.returncode, 2)
        self.assertIn("must not be negative", negative.stderr)

    def test_looks_inside_a_repository_only_from_a_subfolder(self):
        """A home folder under Git must not hide the projects in it."""
        inner = self.new_repo("app/src/inner")
        self.assertEqual([r["path"] for r in self.doctor(self.repo)["repos"]], [str(self.repo)])
        self.assertEqual([r["path"] for r in self.doctor(self.repo / "src")["repos"]], [str(self.repo), str(inner)])

    def test_from_a_linked_worktree_or_a_subfolder(self):
        tree = self.broken_repo()
        (tree / "deep/er").mkdir(parents=True)
        for cwd in (tree, tree / "deep/er"):
            report = self.doctor(cwd=cwd)
            self.assertEqual([len(r["worktrees"]) for r in report["repos"]], [2])

    def test_inherited_git_dir_is_ignored(self):
        self.write(self.repo / ".git/hooks/pre-commit", HOOK)
        other = self.new_repo("other")
        report = self.doctor(cwd=self.repo, GIT_DIR=str(other / ".git"), GIT_WORK_TREE=str(other))
        self.assertEqual([r["path"] for r in report["repos"]], [str(self.repo)])
        self.assertEqual(report["status"], 1)

    def test_removed_worktree_is_skipped(self):
        tree = self.worktree()
        subprocess.check_call(["mv", str(tree), str(self.dir / "moved")])
        self.assertEqual(self.tree(tree)["state"], "skipped")
        self.assertEqual(self.run_doctor().returncode, 0)

    def test_unreadable_worktree_is_an_error_and_not_ok(self):
        tree = self.worktree()
        self.write(self.repo / ".git/worktrees/agent-1/HEAD", "garbage\n")
        self.git(self.repo, "config", "extensions.worktreeConfig", "true")
        self.write(self.repo / ".git/worktrees/agent-1/config.worktree", "[broken\n")
        self.assertEqual(self.tree(tree)["state"], "error")
        self.assertEqual(self.run_doctor().returncode, 2)

    def test_bare_repository_with_worktrees(self):
        self.write(self.repo / ".githooks/pre-commit", HOOK, 0o755)
        self.save(self.repo)
        bare = self.dir / "hub/.bare"
        self.git(self.dir, "clone", "-q", "--bare", str(self.repo), str(bare))
        self.write(self.dir / "hub/.git", "gitdir: ./.bare\n")
        tree = self.worktree("hub/one", repo=bare)
        self.write(bare / "hooks/pre-commit", HOOK, 0o755)
        self.git(bare, "config", "core.hooksPath", ".husky/_")
        report = self.doctor(self.dir / "hub")
        states = [(t["path"], t["state"]) for t in report["repos"][0]["worktrees"]]
        self.assertEqual(states, [(str(bare), "none"), (str(tree), "fail")])
        self.assertEqual(report["status"], 1)

    def test_path_that_is_not_utf8_or_has_spaces(self):
        name = os.fsdecode(b"odd \xff name")
        try:
            tree = self.worktree(name)
        except (OSError, AssertionError):
            self.skipTest("this system does not allow the name")
        self.write(self.repo / ".git/hooks/pre-commit", HOOK)
        self.assertIn("odd ", self.run_doctor().stdout)
        self.assertEqual(self.tree(tree)["state"], "fail")

    def test_path_with_control_characters(self):
        # Before Git 2.36, `git worktree list` can't tell a line break in a path from the end of the path.
        for name in ("carriage\rreturn", *(["line\nbreak"] if GIT >= (2, 36) else [])):
            with self.subTest(name):
                repo = self.new_repo(name)
                self.write(repo / ".git/hooks/pre-commit", HOOK)
                report = self.doctor(cwd=repo)
                self.assertEqual([(t["path"], t["state"]) for t in report["repos"][0]["worktrees"]], [(str(repo), "fail")])

    def test_reader_that_closes_the_pipe(self):
        self.broken_repo()
        read, write = os.pipe()
        os.close(read)
        command = [sys.executable, str(ROOT / "wthooks.py"), "doctor"]
        done = subprocess.run(command, cwd=self.repo, env=self.env, stdout=write, stderr=subprocess.PIPE, text=True, check=False)
        os.close(write)
        self.assertEqual((done.returncode, done.stderr), (141, ""))

    def test_main_with_another_stdout(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(wthooks.main(["doctor", str(self.repo)]), 0)
        self.assertIn(str(self.repo), out.getvalue())

    @unittest.skipUnless(GIT >= (2, 54), "needs `git hook list` with config hooks (Git 2.54)")
    def test_agrees_with_git_hook_list(self):
        self.write(self.dir / "home/hooks/commit-msg", HOOK, 0o755)
        self.git(self.repo, "config", "--global", "core.hooksPath", "~/hooks")
        self.git(self.repo, "config", "--global", "hook.a.command", "true")
        self.git(self.repo, "config", "--global", "hook.a.event", "pre-commit")
        self.git(self.repo, "config", "--global", "--add", "hook.a.event", "pre-push")
        self.git(self.repo, "config", "hook.b.command", "true")
        self.git(self.repo, "config", "hook.b.event", "pre-commit")
        self.git(self.repo, "config", "hook.b.enabled", "no")
        self.write(self.repo / ".git/hooks/post-merge", HOOK, 0o755)
        runs = self.tree(self.repo)["runs"]
        for event in ("pre-commit", "commit-msg", "pre-push", "post-merge", "pre-rebase"):
            done = subprocess.run(
                ["git", "hook", "list", event], cwd=self.repo, env=self.env, capture_output=True, text=True, check=False
            )
            listed = [line for line in done.stdout.splitlines() if not line.startswith("disabled")]
            self.assertEqual(len(runs.get(event, [])), len(listed), event)


if __name__ == "__main__":
    unittest.main()
