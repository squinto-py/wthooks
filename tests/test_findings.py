"""One fixture per finding. Where a fix is a command, the test runs it and commits again."""
import os
import subprocess
import unittest

from tests.support import CHECK, GIT, HOOK, RepoCase

CONFIG_HOOKS = unittest.skipUnless(GIT >= (2, 54), "needs config hooks (Git 2.54)")


class HooksPath(RepoCase):
    def test_husky_worktree_has_no_shims(self):
        self.husky()
        tree = self.worktree()
        self.assertTrue(self.commit_is_blocked(self.repo))
        self.assertEqual(self.tree(self.repo)["state"], "ok")
        finding = self.only_finding(tree, "hooks-path-broken")
        self.assertIn(str(self.repo / ".git/config"), finding["where"])
        self.assertEqual(finding["events"], ["pre-commit"])
        self.assertEqual(finding["fix"], [f"cd {tree} && npm install && npx husky"])
        self.assert_fix_works(tree, finding)

    def test_husky_fix_uses_the_package_manager_and_the_custom_folder(self):
        self.write(self.repo / "web/.husky/pre-commit", CHECK)
        self.write(self.repo / "pnpm-lock.yaml", "")
        self.save(self.repo)
        self.shell(self.repo, "npx husky web/.husky")
        tree = self.worktree()
        finding = self.only_finding(tree, "hooks-path-broken")
        self.assertEqual(finding["fix"], [f"cd {tree} && pnpm install && pnpm exec husky web/.husky"])
        self.assert_fix_works(tree, finding)

    def test_branch_from_before_husky(self):
        self.git(self.repo, "branch", "old")
        self.husky()
        tree = self.worktree(base="old")
        self.assert_fix_works(tree, self.only_finding(tree, "hooks-path-broken"))

    def test_branch_without_the_hooks_folder(self):
        self.git(self.repo, "branch", "old")
        self.write(self.repo / ".githooks/pre-commit", HOOK, 0o755)
        self.save(self.repo)
        self.git(self.repo, "config", "core.hooksPath", ".githooks/")
        tree = self.worktree(base="old")
        finding = self.only_finding(tree, "hooks-path-broken")
        self.assertEqual(finding["fix"], [f"git -C {tree} checkout main -- .githooks"])
        self.assert_fix_works(tree, finding)

    def test_the_folder_comes_from_any_worktree_that_has_it(self):
        """A bare repository has no main checkout, and a detached main checkout has no branch."""
        self.write(self.repo / ".githooks/pre-commit", HOOK, 0o755)
        old = self.git(self.repo, "rev-parse", "HEAD")
        self.save(self.repo)
        bare = self.dir / "hub.git"
        self.git(self.dir, "clone", "-q", "--bare", str(self.repo), str(bare))
        self.git(self.repo, "checkout", "-q", "--detach")
        for name, repo in (("bare", bare), ("detached", self.repo)):
            with self.subTest(name):
                self.git(repo, "config", "core.hooksPath", ".githooks")
                good = self.worktree(name + "-good", repo=repo) if name == "bare" else repo
                tree = self.worktree(name + "-old", old, repo=repo)
                self.repo = repo
                self.assertTrue(self.commit_is_blocked(good))
                finding = self.only_finding(tree, "hooks-path-broken")
                self.assertRegex(finding["fix"][0], f"^git -C {tree} checkout [^ ]+ -- .githooks$")
                self.assert_fix_works(tree, finding)

    def test_untracked_folder_is_copied_and_the_setting_stays(self):
        self.write(self.repo / "tools/hooks/pre-commit", HOOK, 0o755)
        self.git(self.repo, "config", "core.hooksPath", "tools/hooks")
        tree = self.worktree()
        self.assert_fix_works(tree, self.only_finding(tree, "hooks-path-broken"))

    def test_file_in_the_place_of_the_folder(self):
        self.write(self.repo / ".githooks/pre-commit", HOOK, 0o755)
        self.git(self.repo, "config", "core.hooksPath", ".githooks")
        tree = self.worktree()
        self.write(tree / ".githooks", "a file")
        self.assertTrue(self.only_finding(tree, "hooks-path-broken")["fix"][0].startswith("replace the file "))

    def test_husky_behind_a_per_worktree_setting(self):
        self.husky()
        tree = self.worktree()
        self.git(self.repo, "config", "extensions.worktreeConfig", "true")
        self.git(tree, "config", "--worktree", "core.hooksPath", "/nonexistent/_")
        self.assert_fix_works(tree, self.only_finding(tree, "hooks-path-broken"))

    @CONFIG_HOOKS
    def test_lost_hook_is_a_failure_even_when_another_event_runs(self):
        old = self.git(self.repo, "rev-parse", "HEAD")
        self.write(self.repo / ".githooks/pre-commit", HOOK, 0o755)
        self.save(self.repo)
        self.git(self.repo, "config", "core.hooksPath", ".githooks")
        self.git(self.repo, "config", "hook.msg.event", "commit-msg")
        self.git(self.repo, "config", "hook.msg.command", "true")
        tree = self.worktree(base=old)
        finding = self.only_finding(tree, "hooks-path-broken")
        self.assertEqual(finding["events"], ["pre-commit"])
        self.assert_fix_works(tree, finding)

    def test_lost_hook_is_a_failure_under_a_global_relative_path(self):
        old = self.git(self.repo, "rev-parse", "HEAD")
        self.write(self.repo / ".githooks/pre-commit", HOOK, 0o755)
        self.save(self.repo)
        self.git(self.repo, "config", "--global", "core.hooksPath", ".githooks")
        tree = self.worktree(base=old)
        self.assert_fix_works(tree, self.only_finding(tree, "hooks-path-broken"))

    def test_absolute_path_that_is_gone(self):
        self.write(self.repo / ".git/hooks/pre-commit", HOOK, 0o755)
        self.git(self.repo, "config", "core.hooksPath", str(self.dir / "removed-worktree/.husky/_"))
        finding = self.only_finding(self.repo, "hooks-path-broken")
        self.assert_fix_works(self.repo, finding)

    def test_dev_null_and_empty(self):
        for value in ("/dev/null", ""):
            with self.subTest(value=value):
                self.write(self.repo / ".git/hooks/pre-commit", HOOK, 0o755)
                self.git(self.repo, "config", "core.hooksPath", value)
                finding = self.only_finding(self.repo, "hooks-path-broken")
                self.assert_fix_works(self.repo, finding)

    def test_hooks_turned_off_on_purpose_are_a_warning(self):
        for value in ("/dev/null", "", "/nonexistent"):
            with self.subTest(value=value):
                self.git(self.repo, "config", "core.hooksPath", value)
                self.only_finding(self.repo, "hooks-path-broken", "warn")
                self.assertEqual(self.run_doctor().returncode, 0)

    def test_per_worktree_setting_names_that_worktrees_file(self):
        self.write(self.repo / ".git/hooks/pre-commit", HOOK, 0o755)
        tree = self.worktree()
        self.git(self.repo, "config", "extensions.worktreeConfig", "true")
        self.git(tree, "config", "--worktree", "core.hooksPath", "/nonexistent")
        self.assertEqual(self.tree(self.repo)["state"], "ok")
        finding = self.only_finding(tree, "hooks-path-broken")
        self.assertIn(str(self.repo / ".git/worktrees/agent-1/config.worktree"), finding["where"])
        self.assert_fix_works(tree, finding)

    def test_removing_a_setting_does_not_let_husky_hide_working_hooks(self):
        for shared in (None, ".githooks"):
            with self.subTest(shared):
                self.repo = self.new_repo(f"repo-{shared}")
                self.write(self.repo / (shared or ".git/hooks") / "pre-commit", HOOK, 0o755)
                if shared:
                    self.save(self.repo)
                    self.git(self.repo, "config", "core.hooksPath", shared)
                tree = self.worktree(f"tree{shared}")
                self.write(tree / ".husky/pre-commit", CHECK)
                self.git(self.repo, "config", "extensions.worktreeConfig", "true")
                self.git(tree, "config", "--worktree", "core.hooksPath", "/nonexistent")
                finding = self.only_finding(tree, "hooks-path-broken")
                self.assertIn("run the doctor again", finding["fix"].pop())
                self.assert_fix_works(tree, finding)

    @CONFIG_HOOKS
    def test_a_global_path_takes_over_when_the_broken_setting_is_removed(self):
        """Lefthook and pre-commit then refuse to install, and Husky hides the global hooks."""
        self.write(self.dir / "home/hooks/commit-msg", f"#!/bin/sh\ntouch {self.dir}/ran\n", 0o755)
        self.git(self.repo, "config", "--global", "core.hooksPath", str(self.dir / "home/hooks"))
        for config in ("lefthook.yml", ".pre-commit-config.yaml", ".husky/pre-commit"):
            with self.subTest(config):
                self.repo = self.new_repo("repo-" + config.split("/")[0])
                self.write(self.repo / config, CHECK if "husky" in config else "pre-commit:\n  jobs: []\n")
                self.git(self.repo, "config", "core.hooksPath", "/nonexistent")
                finding = self.only_finding(self.repo, "hooks-path-broken")
                self.assertIn("run the doctor again", finding["fix"].pop())
                self.shell(self.dir, finding["fix"][0])
                self.assert_fix_works(self.repo, self.tree(self.repo)["findings"][0])
                self.assertEqual(self.tree(self.repo)["state"], "ok")
                (self.dir / "ran").unlink()
                self.git(self.repo, "commit", "-q", "--allow-empty", "-m", "clean")
                self.assertTrue((self.dir / "ran").exists())

    def test_included_file_is_the_one_at_fault(self):
        self.write(self.repo / ".git/hooks/pre-commit", HOOK, 0o755)
        extra = self.write(self.dir / "extra config", "[core]\n\thooksPath = /nonexistent\n")
        self.git(self.repo, "config", "include.path", str(extra))
        finding = self.only_finding(self.repo, "hooks-path-broken")
        self.assertIn(str(extra), finding["where"])
        self.assert_fix_works(self.repo, finding)

    def test_setting_from_the_environment_has_no_file_to_fix(self):
        env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.hooksPath", "GIT_CONFIG_VALUE_0": "/dev/null"}
        self.write(self.repo / ".git/hooks/pre-commit", HOOK, 0o755)
        finding = self.only_finding(self.repo, "hooks-path-broken", **env)
        self.assertEqual(finding["where"], "command line")
        self.assertIn("GIT_CONFIG_*", finding["fix"][0])

    def test_global_relative_path_is_harmless_where_no_hook_is_lost(self):
        self.git(self.repo, "config", "--global", "core.hooksPath", ".githooks")
        self.only_finding(self.repo, "hooks-path-broken", "warn")
        self.write(self.repo / ".git/hooks/pre-commit", HOOK, 0o755)
        other = self.new_repo("other")
        self.write(other / ".githooks/pre-commit", HOOK, 0o755)
        self.assert_fix_works(self.repo, self.only_finding(self.repo, "hooks-path-broken"), [other])

    def test_path_into_another_linked_worktree(self):
        self.write(self.repo / ".githooks/pre-commit", HOOK, 0o755)
        self.save(self.repo)
        tree = self.worktree()
        self.git(self.repo, "config", "core.hooksPath", str(tree / ".githooks"))
        self.assertIn(str(tree), self.only_finding(self.repo, "hooks-path-in-linked-worktree", "warn")["why"])
        self.assertEqual(self.tree(tree)["state"], "ok")


class HookFiles(RepoCase):
    def test_not_executable_in_the_shared_folder(self):
        hook = self.write(self.repo / ".git/hooks/pre-commit", HOOK)
        finding = self.only_finding(self.repo, "hook-not-executable")
        self.assertEqual(finding["fix"], [f"chmod +x {hook}"])
        self.assert_fix_works(self.repo, finding)

    def test_link_to_a_file_that_is_gone(self):
        (self.repo / ".git/hooks").mkdir(exist_ok=True)
        (self.repo / ".git/hooks/pre-commit").symlink_to("../../scripts/check")
        self.assertFalse(self.commit_is_blocked(self.repo))
        finding = self.only_finding(self.repo, "hook-link-broken")
        self.assertIn(str(self.repo / "scripts/check"), finding["why"])

    def test_not_executable_and_committed_that_way(self):
        self.write(self.repo / ".githooks/pre-commit", HOOK)
        self.save(self.repo)
        self.git(self.repo, "config", "core.hooksPath", ".githooks")
        finding = self.only_finding(self.repo, "hook-not-executable")
        self.assert_fix_works(self.repo, finding)
        self.assertTrue(self.git(self.repo, "ls-files", "--stage", ".githooks").startswith("100755"))

    def test_committed_in_a_folder_whose_name_starts_with_a_dash(self):
        self.write(self.repo / "-hooks/pre-commit", HOOK)
        self.save(self.repo)
        self.git(self.repo, "config", "core.hooksPath", "-hooks")
        self.shell(self.dir, self.only_finding(self.repo, "hook-not-executable")["fix"][0])
        self.assertTrue(self.git(self.repo, "ls-files", "--stage", "--", "-hooks").startswith("100755"))

    def test_private_git_folder_that_hooks_path_names(self):
        tree = self.worktree()
        folder = self.repo / ".git/worktrees/agent-1/hooks"
        self.write(folder / "pre-commit", HOOK, 0o755)
        self.git(self.repo, "config", "core.hooksPath", str(folder))
        self.assertTrue(self.commit_is_blocked(tree))
        self.assertEqual(self.tree(tree)["findings"], [])

    def test_hook_in_the_private_git_folder_of_a_worktree(self):
        tree = self.worktree()
        hook = self.write(self.repo / ".git/worktrees/agent-1/hooks/pre-commit", HOOK, 0o755)
        finding = self.only_finding(tree, "hook-in-worktree-git-dir")
        self.assertEqual(finding["where"], str(hook))
        self.assert_fix_works(tree, finding)

    def test_private_folder_fix_never_overwrites(self):
        tree = self.worktree()
        self.write(self.repo / ".git/worktrees/agent-1/hooks/pre-commit", HOOK, 0o755)
        self.write(self.repo / ".git/hooks/pre-commit", HOOK, 0o755)
        finding = self.only_finding(tree, "hook-in-worktree-git-dir", "warn")
        self.assertTrue(finding["fix"][0].startswith("compare it with"))

    def test_private_folder_fix_never_moves_a_hook_out_of_the_repository(self):
        tree = self.worktree()
        (self.dir / "home/hooks").mkdir()
        self.git(self.repo, "config", "--global", "core.hooksPath", "~/hooks")
        self.write(self.repo / ".git/worktrees/agent-1/hooks/pre-commit", HOOK, 0o755)
        self.assertNotIn("mv ", self.only_finding(tree, "hook-in-worktree-git-dir")["fix"][0])

    def test_sample_hooks_are_not_hooks(self):
        self.write(self.repo / ".git/hooks/pre-commit.sample", HOOK, 0o755)
        self.git(self.repo, "config", "core.hooksPath", str(self.dir))
        self.assertEqual(self.tree(self.repo)["state"], "none")


class Shadowed(RepoCase):
    @CONFIG_HOOKS
    def test_global_path_hides_the_repository_hook(self):
        self.write(self.dir / "global hooks/commit-msg", "#!/bin/sh\n", 0o755)
        self.git(self.repo, "config", "--global", "core.hooksPath", "~/../global hooks")
        self.write(self.repo / ".git/hooks/pre-commit", HOOK, 0o755)
        tree = self.worktree()
        finding = self.only_finding(tree, "hook-shadowed")
        self.assertIn(str(self.dir / "home/.gitconfig"), finding["where"])
        self.assert_fix_works(tree, finding, [self.new_repo("unrelated")])
        self.assertIn("commit-msg", self.tree(tree)["runs"], "the fix must keep the global hooks")

    @CONFIG_HOOKS
    def test_quote_in_the_path(self):
        self.repo = self.new_repo("it's")
        (self.dir / "empty").mkdir()
        self.git(self.repo, "config", "--global", "core.hooksPath", str(self.dir / "empty"))
        self.write(self.repo / ".git/hooks/pre-commit", HOOK, 0o755)
        self.assert_fix_works(self.repo, self.only_finding(self.repo, "hook-shadowed"))
        self.assertEqual(self.tree(self.repo)["state"], "ok")

    @unittest.skipIf(GIT >= (2, 54), "needs a Git without config hooks")
    def test_old_git_fix_stays_inside_the_repository(self):
        (self.dir / "home/hooks").mkdir()
        self.git(self.repo, "config", "--global", "core.hooksPath", "~/hooks")
        self.write(self.repo / ".git/hooks/pre-commit", HOOK, 0o755)
        finding = self.only_finding(self.repo, "hook-shadowed")
        self.assertTrue(finding["fix"][0].startswith("install Git 2.54 or later, or use only this repository's hooks: "))
        finding["fix"] = [finding["fix"][0].partition(": ")[2]]
        self.assert_fix_works(self.repo, finding, [self.new_repo("unrelated")])

    @unittest.skipIf(GIT >= (2, 54), "needs a Git without config hooks")
    def test_old_git_gets_advice_when_the_repository_hides_a_global_hook(self):
        self.write(self.dir / "home/hooks/pre-push", HOOK, 0o755)
        self.git(self.repo, "config", "--global", "core.hooksPath", "~/hooks")
        self.husky()
        finding = self.only_finding(self.repo, "hook-shadowed")
        self.assertIn("call " + str(self.dir / "home/hooks/pre-push"), finding["fix"][0])

    def test_link_to_the_hidden_hook_counts(self):
        hook = self.write(self.repo / ".git/hooks/pre-commit", HOOK, 0o755)
        folder = self.dir / "home/hooks"
        folder.mkdir()
        (folder / "pre-commit").symlink_to(hook)
        self.git(self.repo, "config", "--global", "core.hooksPath", "~/hooks")
        self.assertTrue(self.commit_is_blocked(self.repo))
        self.assertEqual(self.tree(self.repo)["state"], "ok")

    @CONFIG_HOOKS
    def test_worktree_setting_hides_the_repository_folder(self):
        self.write(self.repo / ".githooks/pre-commit", HOOK, 0o755)
        self.save(self.repo)
        self.git(self.repo, "config", "core.hooksPath", ".githooks")
        tree = self.worktree()
        (self.dir / "empty").mkdir()
        self.git(self.repo, "config", "extensions.worktreeConfig", "true")
        self.git(tree, "config", "--worktree", "core.hooksPath", str(self.dir / "empty"))
        finding = self.only_finding(tree, "hook-shadowed")
        self.assertIn("agent-1/config.worktree", finding["where"])
        self.assert_fix_works(tree, finding)
        self.assertEqual(self.tree(self.repo)["runs"], {"pre-commit": [str(self.repo / ".githooks/pre-commit")]})

    def test_environment_hides_the_repository_folder(self):
        self.write(self.repo / ".githooks/pre-commit", HOOK, 0o755)
        self.git(self.repo, "config", "core.hooksPath", ".githooks")
        value = str(self.dir / "home")
        env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.hooksPath", "GIT_CONFIG_VALUE_0": value}
        finding = self.only_finding(self.repo, "hook-shadowed", **env)
        self.assertEqual((finding["where"], "GIT_CONFIG_*" in finding["fix"][0]), ("command line", True))

    @CONFIG_HOOKS
    def test_repository_path_hides_the_global_hook(self):
        self.write(self.dir / "home/my hooks/pre-commit", HOOK, 0o755)
        self.git(self.repo, "config", "--global", "core.hooksPath", "~/my hooks")
        self.write(self.repo / ".githooks/commit-msg", "#!/bin/sh\n", 0o755)
        self.save(self.repo)
        self.git(self.repo, "config", "core.hooksPath", ".githooks")
        finding = self.only_finding(self.repo, "hook-shadowed")
        self.assertIn(str(self.repo / ".git/config"), finding["where"])
        self.assertIn("The global core.hooksPath has a pre-commit hook", finding["why"])
        self.assert_fix_works(self.repo, finding)
        self.assertEqual(self.tree(self.repo)["state"], "ok")

    @CONFIG_HOOKS
    def test_two_hidden_hooks_for_one_event(self):
        self.write(self.dir / "home/hooks/pre-commit", f"#!/bin/sh\ntouch {self.dir}/global-ran\n", 0o755)
        self.git(self.repo, "config", "--global", "core.hooksPath", "~/hooks")
        self.write(self.repo / ".git/hooks/pre-commit", HOOK, 0o755)
        (self.dir / "empty").mkdir()
        self.git(self.repo, "config", "core.hooksPath", str(self.dir / "empty"))
        fixes = [f["fix"][0] for f in self.tree(self.repo)["findings"]]
        self.assertEqual(len(fixes), 2)
        self.assert_fix_works(self.repo, {"fix": fixes})
        self.assertTrue((self.dir / "global-ran").exists())
        self.assertEqual(self.tree(self.repo)["state"], "ok")

    @CONFIG_HOOKS
    def test_registered_but_disabled_is_still_shadowed(self):
        path = self.write(self.repo / ".git/hooks/pre-commit", HOOK, 0o755)
        self.git(self.repo, "config", "--global", "core.hooksPath", "~")
        self.git(self.repo, "config", "hook.keys.command", str(path))
        self.git(self.repo, "config", "hook.keys.event", "pre-commit")
        self.assertEqual(self.tree(self.repo)["state"], "ok")
        self.git(self.repo, "config", "hook.keys.enabled", "false")
        self.assertFalse(self.commit_is_blocked(self.repo))
        codes = [f["code"] for f in self.tree(self.repo)["findings"]]
        self.assertEqual(codes, ["config-hook-disabled", "hook-shadowed"])

    def test_same_event_in_both_folders_is_a_warning(self):
        self.write(self.dir / "home/hooks/pre-commit", HOOK, 0o755)
        self.git(self.repo, "config", "--global", "core.hooksPath", "~/hooks")
        self.write(self.repo / ".git/hooks/pre-commit", HOOK, 0o755)
        self.only_finding(self.repo, "hook-shadowed", "warn")


class Managers(RepoCase):
    def test_husky_never_installed(self):
        self.write(self.repo / ".husky/pre-commit", CHECK)
        finding = self.only_finding(self.repo, "husky-shim-missing")
        self.assert_fix_works(self.repo, finding)

    def test_husky_shims_do_nothing_without_a_user_hook(self):
        self.husky()
        self.assertEqual(list(self.tree(self.repo)["runs"]), ["pre-commit"])

    def test_husky_shims_without_a_user_hook_need_no_executable_bit(self):
        self.husky()
        (self.repo / ".husky/_/commit-msg").chmod(0o644)
        self.assertEqual(self.tree(self.repo)["findings"], [])
        (self.repo / ".husky/_/pre-commit").chmod(0o644)  # this one has a user hook
        self.assert_fix_works(self.repo, self.only_finding(self.repo, "hook-not-executable"))

    def test_lefthook_command_named_after_an_event(self):
        self.write(self.repo / ".lefthook.json", '{"pre-commit": {"commands": {"update": {"run": "true"}}}}')
        self.assertEqual(self.only_finding(self.repo, "lefthook-shim-missing")["events"], ["pre-commit"])

    def test_lefthook_file_without_settings(self):
        self.write(self.repo / ".lefthook.json", "null")
        self.assertEqual(self.tree(self.repo)["findings"], [])

    def test_lefthook_never_installed(self):
        for name, text in {
            "lefthook.yml": "# x\npre-commit:\n  commands: {}\ncolors: false\n",
            ".config/lefthook.toml": "[pre-commit.commands.a]\nrun = 'x'\n",
            ".lefthook.json": '{"pre-commit": {"commands": {}}}',
        }.items():
            with self.subTest(name=name):
                config = self.write(self.repo / name, text)
                hook = self.repo / ".git/hooks/pre-commit"
                hook.unlink(missing_ok=True)
                finding = self.only_finding(self.repo, "lefthook-shim-missing")
                self.assertEqual(finding["events"], ["pre-commit"])
                self.assert_fix_works(self.repo, finding)
                config.unlink()

    def test_lefthook_behind_a_broken_hooks_path(self):
        self.write(self.repo / "lefthook.yml", "pre-commit:\n  commands: {}\n")
        self.git(self.repo, "config", "core.hooksPath", ".husky/_")
        finding = self.only_finding(self.repo, "hooks-path-broken")
        self.assert_fix_works(self.repo, finding)

    def test_pre_commit_never_installed(self):
        self.write(self.repo / ".pre-commit-config.yaml", "repos: []\n")
        finding = self.only_finding(self.repo, "pre-commit-shim-missing")
        self.assertEqual(finding["fix"], [f"cd {self.repo} && pre-commit install"])
        self.assert_fix_works(self.repo, finding)

    @CONFIG_HOOKS
    def test_installers_that_refuse_while_hooks_path_is_set(self):
        for config, scope in (("lefthook.yml", "local"), (".pre-commit-config.yaml", "global")):
            with self.subTest(config):
                self.repo = self.new_repo("repo-" + scope)
                self.write(self.repo / config, "pre-commit:\n  jobs: []\n")
                self.write(self.dir / scope / "commit-msg", "#!/bin/sh\n", 0o755)
                self.git(self.repo, "config", f"--{scope}", "core.hooksPath", str(self.dir / scope))
                name = "lefthook" if scope == "local" else "pre-commit"
                finding = self.only_finding(self.repo, f"{name}-shim-missing")
                self.assertIn("config", finding["where"])
                self.assert_fix_works(self.repo, finding, [self.new_repo("unrelated-" + scope)])
                after = self.tree(self.repo)
                self.assertEqual(after["state"], "ok", after["findings"])
                self.assertIn("commit-msg", after["runs"], "the fix must keep the other hooks")

    def test_husky_never_silently_replaces_the_repository_hooks_folder(self):
        self.write(self.repo / ".githooks/README", "x")
        self.save(self.repo)
        old = self.git(self.repo, "rev-parse", "HEAD")
        self.write(self.repo / ".githooks/pre-commit", HOOK, 0o755)
        self.save(self.repo)
        self.git(self.repo, "config", "core.hooksPath", ".githooks")
        tree = self.worktree(base=old)  # has the folder, but no hook in it
        self.write(tree / ".husky/pre-commit", CHECK)
        self.write(self.repo / ".husky/commit-msg", CHECK)
        for path in (tree, self.repo):
            self.assertTrue(self.only_finding(path, "husky-shim-missing")["fix"][0].startswith("Husky replaces "))

    @CONFIG_HOOKS
    def test_husky_fix_keeps_the_hooks_that_run_now(self):
        """They are in .git/hooks (Git LFS, for example) or in a global folder."""
        for scope in ("repository", "global"):
            with self.subTest(scope):
                self.repo = self.new_repo("repo-" + scope)
                folder = self.repo / ".git/hooks"
                if scope == "global":
                    folder = self.dir / "home/hooks"
                    self.git(self.repo, "config", "--global", "core.hooksPath", str(folder))
                self.write(folder / "commit-msg", f"#!/bin/sh\ntouch {self.dir}/{scope}-ran\n", 0o755)
                self.write(self.repo / ".husky/pre-commit", CHECK)
                self.assert_fix_works(self.repo, self.only_finding(self.repo, "husky-shim-missing"))
                (self.dir / f"{scope}-ran").unlink()
                self.git(self.repo, "commit", "-q", "--allow-empty", "-m", "clean")
                self.assertTrue((self.dir / f"{scope}-ran").exists())
                self.assertEqual(self.tree(self.repo)["state"], "ok")

    def test_husky_behind_a_setting_that_it_cannot_replace(self):
        self.write(self.repo / ".husky/pre-commit", CHECK)
        (self.dir / "empty").mkdir()
        self.git(self.repo, "config", "extensions.worktreeConfig", "true")
        self.git(self.repo, "config", "--worktree", "core.hooksPath", str(self.dir / "empty"))
        finding = self.only_finding(self.repo, "husky-shim-missing")
        self.assertIn("config.worktree overrides that", finding["fix"][0])

    def test_husky_folder_without_its_shims(self):
        self.husky()
        tree = self.worktree()
        (tree / ".husky/_").mkdir()
        self.assert_fix_works(tree, self.only_finding(tree, "husky-shim-missing"))

    def test_managers_under_a_global_relative_path(self):
        self.git(self.repo, "config", "--global", "core.hooksPath", ".githooks")
        for name, config in (("lefthook", "lefthook.yml"), ("pc", ".pre-commit-config.yaml"), ("husky", ".husky/pre-commit")):
            with self.subTest(name):
                self.repo = self.new_repo("repo-" + name)
                self.write(self.repo / config, CHECK if name == "husky" else "pre-commit:\n  jobs: []\n")
                self.assert_fix_works(self.repo, self.only_finding(self.repo, "hooks-path-broken"))
                self.assertEqual(self.tree(self.repo)["state"], "ok")

    def test_hooks_path_that_names_the_default_folder(self):
        for name, config in (("lefthook", "lefthook.yml"), ("pc", ".pre-commit-config.yaml")):
            with self.subTest(name):
                self.repo = self.new_repo("repo-" + name)
                (self.repo / ".git/hooks").mkdir(exist_ok=True)
                self.git(self.repo, "config", "core.hooksPath", str(self.repo / ".git/hooks"))
                self.write(self.repo / config, "pre-commit:\n  jobs: []\n")
                self.assert_fix_works(self.repo, self.tree(self.repo)["findings"][0])
                self.assertEqual(self.tree(self.repo)["state"], "ok")

    def test_pre_commit_hook_types(self):
        for text in (
            "default_install_hook_types: [pre-commit,\n  commit-msg]\nrepos: []\n",
            "default_install_hook_types:\n- pre-commit\n- commit-msg\nrepos: []\n",
            "default_install_hook_types: # these\n- pre-commit\n#- pre-push\n- commit-msg\nrepos: []\n",
        ):
            with self.subTest(text=text):
                self.write(self.repo / ".pre-commit-config.yaml", text)
                events = self.only_finding(self.repo, "pre-commit-shim-missing")["events"]
                self.assertEqual(events, ["pre-commit", "commit-msg"])

    def test_prek_config(self):
        self.write(self.repo / "prek.toml", 'default_install_hook_types = ["pre-push"]\n')
        finding = self.only_finding(self.repo, "prek-shim-missing")
        self.assertEqual((finding["events"], finding["fix"]), (["pre-push"], [f"cd {self.repo} && prek install"]))

    @CONFIG_HOOKS
    def test_prek_installed_as_a_config_hook(self):
        self.write(self.repo / "prek.toml", "repos = []\n")
        self.git(self.repo, "config", "hook.prek-managed-pre-commit.event", "pre-commit")
        self.git(self.repo, "config", "hook.prek-managed-pre-commit.command", "exec prek hook-impl --")
        self.assertEqual(self.tree(self.repo)["state"], "ok")

    def test_a_different_hook_is_a_warning(self):
        self.write(self.repo / "lefthook.yml", "pre-commit:\n  commands: {}\n")
        self.write(self.repo / ".git/hooks/pre-commit", HOOK, 0o755)
        self.only_finding(self.repo, "lefthook-shim-missing", "warn")


@CONFIG_HOOKS
class ConfigHooks(RepoCase):
    def hook(self, name="keys", event="pre-commit", command=CHECK, where="--local"):
        if event is not None:
            self.git(self.repo, "config", where, "--add", f"hook.{name}.event", event)
        if command is not None:
            self.git(self.repo, "config", where, f"hook.{name}.command", command)

    def git_refuses_to_commit(self):
        commit = ["git", "commit", "--allow-empty", "-m", "x"]
        done = subprocess.run(commit, cwd=self.repo, env=self.env, capture_output=True, text=True, check=False)
        return done.returncode != 0

    def test_runs_in_every_worktree(self):
        self.hook("my.keys")
        tree = self.worktree()
        self.assertTrue(self.commit_is_blocked(tree))
        self.assertEqual(self.tree(tree)["runs"], {"pre-commit": ["hook.my.keys"]})

    def test_command_that_is_a_named_pipe(self):
        os.mkfifo(self.dir / "pipe")
        self.write(self.repo / "lefthook.yml", "pre-commit:\n  jobs: []\n")
        self.hook(command=str(self.dir / "pipe"))
        self.only_finding(self.repo, "lefthook-shim-missing", "warn")

    def test_disabled_in_one_worktree(self):
        self.hook(where="--global")
        tree = self.worktree()
        self.git(self.repo, "config", "extensions.worktreeConfig", "true")
        self.git(tree, "config", "--worktree", "hook.keys.enabled", "false")
        self.assertEqual(self.tree(self.repo)["state"], "ok")
        finding = self.only_finding(tree, "config-hook-disabled", "warn")
        self.assertIn("agent-1/config.worktree", finding["where"])
        self.assert_fix_works(tree, finding)

    def test_events_reset_by_an_empty_value(self):
        self.hook(where="--global")
        self.git(self.repo, "config", "hook.keys.event", "")
        finding = self.only_finding(self.repo, "config-hook-disabled", "warn")
        self.assert_fix_works(self.repo, finding)

    def test_misspelled_event(self):
        self.hook(event="precommit")
        self.assert_fix_works(self.repo, self.only_finding(self.repo, "config-hook-unknown-event"))

    def test_events_of_other_tools_are_left_alone(self):
        self.hook(event="mytool-start-tests")
        self.assertEqual(self.tree(self.repo)["findings"], [])

    def test_no_event(self):
        self.hook(event=None)
        finding = self.only_finding(self.repo, "config-hook-no-event", "warn")
        finding["fix"] = [f.replace("EVENT", "pre-commit") for f in finding["fix"]]
        self.assert_fix_works(self.repo, finding)

    def test_no_command_stops_every_commit(self):
        for command in (None, ""):
            with self.subTest(command=command):
                self.hook(command=command)
                self.assertTrue(self.git_refuses_to_commit())
                finding = self.only_finding(self.repo, "config-hook-fatal")
                self.shell(self.dir, finding["fix"][0])
                self.assertFalse(self.git_refuses_to_commit())

    def test_entry_without_a_value_stops_git_even_if_a_later_one_replaces_it(self):
        for variable, value in (("command", CHECK), ("event", "pre-commit")):
            with self.subTest(variable):
                self.write(self.dir / "home/extra", f'[hook "keys"]\n\t{variable}\n')
                self.git(self.repo, "config", "--global", "include.path", "~/extra")
                self.hook()
                self.assertTrue(self.git_refuses_to_commit())
                finding = self.only_finding(self.repo, "config-hook-fatal")
                self.assertIn("home/extra", finding["where"])
                self.shell(self.dir, finding["fix"][0])
                self.assertTrue(self.commit_is_blocked(self.repo), "the fix must keep the hook")
                self.assertFalse(self.git_refuses_to_commit())
                self.git(self.repo, "config", "--remove-section", "hook.keys")

    def test_entry_without_a_value_stops_git_even_if_nothing_else_is_left(self):
        self.write(self.dir / "home/extra", '[hook "keys"]\n\tevent\n')
        self.git(self.repo, "config", "--global", "include.path", "~/extra")
        self.git(self.repo, "config", "hook.keys.event", "")
        self.assertTrue(self.git_refuses_to_commit())
        self.shell(self.dir, self.only_finding(self.repo, "config-hook-fatal")["fix"][0])
        self.assertFalse(self.git_refuses_to_commit())

    def test_fix_is_advice_when_a_part_comes_from_the_environment(self):
        self.git(self.repo, "config", "hook.keys.event", "pre-commit")
        env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "hook.keys.command", "GIT_CONFIG_VALUE_0": ""}
        fix = self.only_finding(self.repo, "config-hook-fatal", **env)["fix"][0]
        self.assertTrue(fix.startswith("stop setting hook.keys.command "), fix)
        self.assertNotIn("&&", fix)

    def test_named_after_an_event(self):
        self.hook("pre-push", "pre-push", "true")
        fatal = GIT >= (2, 55)
        self.assertEqual(self.git_refuses_to_commit(), fatal)
        finding = self.only_finding(self.repo, "config-hook-fatal", "fail" if fatal else "warn")
        self.shell(self.dir, finding["fix"][0])
        self.assertEqual(self.tree(self.repo)["state"], "ok")
        self.assertFalse(self.git_refuses_to_commit())

    def test_named_after_an_event_across_two_files(self):
        self.hook("pre-push", None, "true", "--global")
        self.hook("pre-push", "pre-push", None)
        finding = self.only_finding(self.repo, "config-hook-fatal", "fail" if GIT >= (2, 55) else "warn")
        self.shell(self.dir, finding["fix"][0])
        self.assertEqual(self.tree(self.repo)["state"], "ok")
        self.assertFalse(self.git_refuses_to_commit())

    @unittest.skipUnless(GIT >= (2, 55), "needs event switches (Git 2.55)")
    def test_event_switch_turns_off_config_hooks_but_not_hook_files(self):
        self.hook()
        self.hook("second", command="true")
        self.git(self.repo, "config", "hook.pre-commit.enabled", "false")
        finding = self.only_finding(self.repo, "config-hook-disabled", "warn")
        self.assert_fix_works(self.repo, finding)
        self.git(self.repo, "config", "hook.pre-commit.enabled", "false")
        self.write(self.repo / ".git/hooks/pre-commit", HOOK, 0o755)
        self.assertTrue(self.commit_is_blocked(self.repo))
        self.assertIn("pre-commit", self.tree(self.repo)["runs"])

    def test_config_hook_and_hook_file_run_the_same_script(self):
        path = self.write(self.repo / ".git/hooks/pre-commit", HOOK, 0o755)
        for command in (str(path), "./.git/hooks/pre-commit", "~/../app/.git/hooks/pre-commit"):
            with self.subTest(command=command):
                self.git(self.repo, "config", "hook.keys.event", "pre-commit")
                self.git(self.repo, "config", "hook.keys.command", command)
                finding = self.only_finding(self.repo, "hook-runs-twice", "warn")
                self.assertTrue(finding["fix"][0].startswith("keep one of them: hook.keys in "))

    def test_leftover_shim_beside_a_config_hook(self):
        self.write(self.repo / "lefthook.yml", "pre-commit:\n  jobs: []\n")
        self.shell(self.repo, "lefthook install")
        self.hook(command="lefthook run pre-commit")
        self.only_finding(self.repo, "hook-runs-twice", "warn")

    def test_two_different_hooks_are_fine(self):
        self.write(self.repo / ".git/hooks/pre-commit", HOOK, 0o755)
        self.hook()
        self.assertEqual(self.tree(self.repo)["state"], "ok")


@unittest.skipIf(GIT >= (2, 54), "needs a Git without config hooks")
class ConfigHooksOnOldGit(RepoCase):
    def test_ignored(self):
        self.git(self.repo, "config", "hook.keys.event", "pre-commit")
        self.git(self.repo, "config", "hook.keys.command", CHECK)
        self.assertFalse(self.commit_is_blocked(self.repo))
        self.only_finding(self.repo, "config-hook-ignored")


class Bare(RepoCase):
    REJECT = "#!/bin/sh\nexit 1\n"

    def setUp(self):
        super().setUp()
        self.bare = self.dir / "hub.git"
        self.git(self.dir, "clone", "-q", "--bare", str(self.repo), str(self.bare))

    def assert_push_fix_works(self, finding):
        self.assertFalse(self.push_is_blocked(self.bare), "the fixture is not broken")
        self.shell(self.dir, finding["fix"][0])
        self.assertTrue(self.push_is_blocked(self.bare), finding["fix"])
        self.assertEqual(self.tree(self.bare, cwd=self.bare)["state"], "ok")

    def test_its_own_hook_runs(self):
        self.write(self.bare / "hooks/pre-receive", self.REJECT, 0o755)
        self.assertTrue(self.push_is_blocked(self.bare))
        tree = self.tree(self.bare, cwd=self.bare)
        self.assertEqual((tree["state"], tree["branch"], list(tree["runs"])), ("ok", "(bare)", ["pre-receive"]))

    def test_its_own_hook_is_not_executable(self):
        self.write(self.bare / "hooks/pre-receive", self.REJECT)
        self.assertEqual(self.run_doctor(self.bare).returncode, 1)
        self.assert_push_fix_works(self.only_finding(self.bare, "hook-not-executable", cwd=self.bare))

    @CONFIG_HOOKS
    def test_a_global_path_hides_its_hook(self):
        self.write(self.dir / "home/hooks/pre-commit", HOOK, 0o755)
        self.git(self.repo, "config", "--global", "core.hooksPath", "~/hooks")
        self.write(self.bare / "hooks/pre-receive", self.REJECT, 0o755)
        self.assert_push_fix_works(self.only_finding(self.bare, "hook-shadowed", cwd=self.bare))

    def test_the_path_that_its_worktrees_use_hides_its_hook(self):
        self.write(self.repo / ".githooks/pre-commit", HOOK, 0o755)
        self.save(self.repo)
        self.git(self.repo, "push", "-q", str(self.bare), "HEAD:main")
        tree = self.worktree("hub-tree", "main", repo=self.bare)
        self.git(self.bare, "config", "core.hooksPath", ".githooks")
        self.assertEqual(self.tree(self.bare, cwd=self.bare)["findings"], [])
        self.write(self.bare / "hooks/pre-receive", self.REJECT, 0o755)
        self.assert_push_fix_works(self.only_finding(self.bare, "hooks-path-broken", cwd=self.bare))
        self.assertTrue(self.commit_is_blocked(tree), "the fix must keep the hooks of the worktrees")

    def test_the_fix_uses_its_own_hook_and_not_that_of_a_worktree(self):
        self.write(self.repo / ".githooks/pre-receive", "#!/bin/sh\n", 0o755)
        self.save(self.repo)
        self.git(self.repo, "push", "-q", str(self.bare), "HEAD:main")
        self.worktree("hub-tree", "main", repo=self.bare)
        self.git(self.bare, "config", "core.hooksPath", ".githooks")
        self.write(self.bare / "hooks/pre-receive", self.REJECT, 0o755)
        self.assert_push_fix_works(self.only_finding(self.bare, "hooks-path-broken", cwd=self.bare))

    def test_hooks_for_commits_do_not_matter(self):
        self.write(self.bare / "hooks/pre-commit", HOOK)
        self.assertEqual(self.tree(self.bare, cwd=self.bare)["state"], "none")


class DiffersFromMain(RepoCase):
    def test_hooks_folder_without_the_hook(self):
        self.write(self.repo / ".githooks/README", "x")
        self.save(self.repo)
        self.git(self.repo, "branch", "old")
        self.write(self.repo / ".githooks/pre-commit", HOOK, 0o755)
        self.save(self.repo)
        self.git(self.repo, "config", "core.hooksPath", ".githooks")
        tree = self.worktree(base="old")
        self.assertFalse(self.commit_is_blocked(tree))
        self.assertEqual(self.only_finding(tree, "differs-from-main", "warn")["events"], ["pre-commit"])


if __name__ == "__main__":
    unittest.main()
