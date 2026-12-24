#!/usr/bin/env python3
"""wthooks doctor: find git worktrees whose hooks silently do not run, and say why.

Read-only. It runs `git config --list`, `git rev-parse`, `git worktree list`,
`git ls-files` and `git ls-tree`, and reads hook files. It never runs a hook.
"""
from __future__ import annotations

import argparse
import dataclasses
import functools
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

__version__ = "0.1.0"

# githooks(5), minus the p4 hooks and fsmonitor-watchman, which core.fsmonitor names directly.
EVENTS = [
    "pre-commit", "pre-merge-commit", "prepare-commit-msg", "commit-msg", "post-commit",
    "applypatch-msg", "pre-applypatch", "post-applypatch", "pre-rebase", "post-rewrite",
    "post-checkout", "post-merge", "pre-push", "pre-auto-gc", "post-index-change",
    "reference-transaction", "sendemail-validate", "push-to-checkout",
    "pre-receive", "update", "proc-receive", "post-receive", "post-update",
]

# What Git runs in a bare repository when somebody pushes to it.
BARE_EVENTS = ["reference-transaction", "pre-receive", "update", "proc-receive", "post-receive", "post-update"]

# An inherited GIT_DIR (set inside every hook) would point each query at the wrong repo.
REPO_ENV = ["GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_OBJECT_DIRECTORY", "GIT_NAMESPACE", "GIT_CONFIG"]

FAIL, WARN = "fail", "warn"


class GitError(Exception):
    pass


@dataclass
class Setting:
    """One config entry and the file that holds it."""

    scope: str
    origin: str
    key: str
    value: str | None  # None for a key with no "="

    @property
    def in_file(self) -> bool:
        return self.scope != "command" and os.path.isabs(self.origin)


@dataclass
class ConfigHook:
    """One `[hook "<name>"]` block, merged across config files the way git merges it."""

    name: str
    command: Setting | None = None
    events: dict[str, Setting] = field(default_factory=dict)
    enabled: Setting | None = None
    reset: Setting | None = None
    settings: list[Setting] = field(default_factory=list)

    @property
    def disabled(self) -> bool:
        return self.enabled is not None and is_false(self.enabled.value)


@dataclass
class Finding:
    code: str
    level: str
    why: str
    where: str
    fix: list[str]
    events: list[str] = field(default_factory=list)


@dataclass
class Worktree:
    path: str
    branch: str  # "(bare)" for a bare repository, which has hooks but no checkout
    ref: str  # what to name in a git command: the branch, or the commit of a detached HEAD
    state: str = "none"  # ok, warn, fail, none (no hooks configured), skipped, error
    note: str = ""
    runs: dict[str, list[str]] = field(default_factory=dict)  # event -> what git starts
    findings: list[Finding] = field(default_factory=list)

    @property
    def bare(self) -> bool:
        return self.branch == "(bare)"


@dataclass
class Repo:
    path: str
    worktrees: list[Worktree]


# --- asking git ---------------------------------------------------------------


def git(cwd: str, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if k not in REPO_ENV}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", LC_ALL="C")
    # Git runs the command in core.fsmonitor when it reads the index. `git config` would list the override.
    options = [] if args[0] == "config" else ["-c", "core.fsmonitor=false"]
    done = subprocess.run(
        ["git", "-C", cwd, *options, *args], env=env, capture_output=True, check=False
    )
    # Not text mode, which would turn a carriage return in a path into a line break.
    out, err = (raw.decode("utf-8", "surrogateescape") for raw in (done.stdout, done.stderr))
    if done.returncode:
        raise GitError(err.strip() or f"git {args[0]} exited with status {done.returncode}")
    return out


def rev_parse(cwd: str, *queries: tuple[str, ...]) -> list[str]:
    """One path for each query."""
    lines = git(cwd, "rev-parse", *(word for query in queries for word in query)).removesuffix("\n").split("\n")
    if len(lines) == len(queries):
        return lines
    return [git(cwd, "rev-parse", *query).removesuffix("\n") for query in queries]  # a path has a line break


def git_version() -> tuple[int, int]:
    found = re.search(r"(\d+)\.(\d+)", git(".", "version"))
    if not found:
        raise GitError("cannot read the git version")
    return int(found[1]), int(found[2])


def read_settings(top: str) -> list[Setting]:
    """Every config entry that applies in this worktree, in the order git reads them."""
    fields = git(top, "config", "--list", "-z", "--show-scope", "--show-origin").split("\0")
    settings = []
    for scope, origin, entry in zip(fields[0::3], fields[1::3], fields[2::3]):
        key, has_value, value = entry.partition("\n")
        if origin.startswith("file:"):
            origin = os.path.normpath(os.path.join(top, origin[len("file:"):]))
        else:
            origin = origin.rstrip(":")
        settings.append(Setting(scope, origin, key, value if has_value else None))
    return settings


def list_worktrees(path: str, version: tuple[int, int]) -> tuple[list[Worktree], bool]:
    """Every worktree, the main one first, and whether there is a main one. A bare repository comes first instead."""
    nul = version >= (2, 36)
    out = git(path, "worktree", "list", "--porcelain", *(["-z"] if nul else []))
    end = "\0" if nul else "\n"
    trees, has_main = [], True
    for block in out.split(end * 2):
        info = dict(line.partition(" ")[::2] for line in block.split(end) if line)
        if "bare" in info:
            has_main = False
            trees.append(Worktree(rev_parse(info["worktree"], ("--absolute-git-dir",))[0], "(bare)", ""))
        elif "worktree" in info:
            branch = info.get("branch", "").replace("refs/heads/", "", 1)
            trees.append(Worktree(info["worktree"], branch or "(detached)", branch or info.get("HEAD", "")))
    if has_main:
        main = main_checkout(trees[0].path, path)
        if main:
            trees[0].path = main
        else:
            trees[0].state, trees[0].note = "skipped", "Git does not record where this checkout is"
    return trees, has_main


def main_checkout(listed: str, path: str) -> str | None:
    """The main checkout. Git lists the Git folder instead when that is somewhere else, as in a submodule."""
    if not os.path.isdir(listed):
        return listed
    inside = os.path.join(listed, ".git")
    folder = inside if os.path.isdir(inside) else listed
    try:
        return os.path.normpath(os.path.join(folder, git(folder, "config", "--get", "core.worktree").removesuffix("\n")))
    except GitError:
        pass  # not set
    if os.path.exists(inside):
        return listed
    try:  # git init --separate-git-dir: only the checkout knows both places
        top, git_dir = rev_parse(path, ("--show-toplevel",), ("--absolute-git-dir",))
    except GitError:
        return None
    return top if os.path.realpath(git_dir) == os.path.realpath(listed) else None


# --- working out what git would run -------------------------------------------


def is_false(value: str | None) -> bool:
    return value is not None and value.lower() in ("false", "no", "off", "0", "")


def is_hook(path: str) -> bool:
    return os.path.isfile(path) and os.access(path, os.X_OK)


def hook_files(folder: str) -> dict[str, str]:
    """Hooks in this folder that git would start, and that do something."""
    paths = {event: os.path.join(folder, event) for event in EVENTS}
    return {e: p for e, p in paths.items() if is_hook(p) and not is_empty_husky_shim(p)}


def read_text(path: str) -> str:
    if not os.path.isfile(path):
        return ""  # opening a named pipe would wait forever
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read(200_000)
    except OSError:
        return ""


def is_empty_husky_shim(path: str) -> bool:
    """Husky 9 installs a shim for every event. A shim does nothing without .husky/<event>."""
    folder, event = os.path.split(path)
    if not re.search(r'dirname (-- )?"\$0"\)/h"', read_text(path)):
        return False
    return not os.path.isfile(os.path.join(os.path.dirname(folder), event))


def read_config_hooks(settings: list[Setting]) -> dict[str, ConfigHook]:
    hooks: dict[str, ConfigHook] = {}
    for setting in settings:
        section, _, rest = setting.key.partition(".")
        name, _, variable = rest.rpartition(".")
        if section != "hook" or not name:
            continue
        hook = hooks.setdefault(name, ConfigHook(name))
        hook.settings.append(setting)
        if variable == "command":
            hook.command = setting
        elif variable == "enabled":
            hook.enabled = setting
        elif variable == "event" and setting.value == "":
            hook.events, hook.reset = {}, setting
        elif variable == "event":
            hook.events[setting.value or ""] = setting
    return hooks


# --- hook managers ------------------------------------------------------------


@dataclass
class Manager:
    name: str
    config: str  # the file that shows this worktree expects the manager
    events: list[str]
    shim: str  # a pattern that a hook started by this manager matches
    install: str  # the command that installs its shims, run in the worktree


def first_file(top: str, names: list[str]) -> str | None:
    return next((p for p in (os.path.join(top, n) for n in names) if os.path.isfile(p)), None)


def install_beside_hooks_path(manager: Manager) -> str:
    """Install into .git/hooks although core.hooksPath is set, which Lefthook and pre-commit refuse to do."""
    if manager.name == "lefthook":
        return manager.install + " --force"
    if manager.name == "pre-commit":
        return "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0= " + manager.install
    return manager.install


def husky_install(top: str, folder: str) -> str:
    runner, run = "npm", "npx husky"
    for lock, name, command in (
        ("pnpm-lock.yaml", "pnpm", "pnpm exec husky"),
        ("yarn.lock", "yarn", "yarn husky"),
        ("bun.lock", "bun", "bunx husky"),
        ("bun.lockb", "bun", "bunx husky"),
    ):
        if os.path.isfile(os.path.join(top, lock)):
            runner, run = name, command
    if folder != ".husky":
        run += f" {shlex.quote(folder)}"
    if os.path.isdir(os.path.join(top, "node_modules", "husky")):
        return run
    return f"{runner} install && {run}"


def lefthook_events(path: str) -> list[str]:
    text = read_text(path)
    if path.endswith(("json", "jsonc")):
        try:
            data = json.loads(text)
            keys = list(data) if isinstance(data, dict) else []
        except ValueError:  # it has comments, so this also finds names further down
            keys = re.findall(r'"([a-z-]+)"\s*:', text)
    elif path.endswith("toml"):
        keys = re.findall(r'^\s*\[+\s*"?([a-z-]+)', text, re.MULTILINE)
    else:
        keys = re.findall(r"""^["']?([a-z-]+)["']?\s*:""", text, re.MULTILINE)
    return [e for e in EVENTS if e in keys]


def pre_commit_events(path: str) -> list[str]:
    text = re.sub(r"#.*", "", read_text(path))
    found = re.search(r"^default_install_hook_types\s*[:=]\s*(\[[^\]]*\]|(?:\s*-[^\n]*)+)", text, re.MULTILINE)
    names = re.findall(r"[a-z]+(?:-[a-z]+)+", found[1]) if found else []
    return [e for e in EVENTS if e in names] or ["pre-commit"]


def find_managers(top: str, hooks_path: str) -> list[Manager]:
    managers = []
    # `husky <dir>` sets core.hooksPath to `<dir>/_`.
    folder = hooks_path[:-2] if hooks_path.endswith("/_") and not os.path.isabs(hooks_path) else ".husky"
    events = [e for e in EVENTS if os.path.isfile(os.path.join(top, folder, e))]
    if events:
        config = os.path.join(top, folder)
        managers.append(Manager("husky", config, events, r"husky|/h\"", husky_install(top, folder)))

    stems = ["lefthook", ".lefthook", ".config/lefthook"]
    config = first_file(top, [f"{s}.{x}" for s in stems for x in ("yml", "yaml", "json", "jsonc", "toml")])
    if config and lefthook_events(config):
        managers.append(Manager("lefthook", config, lefthook_events(config), "lefthook", "lefthook install"))

    config = first_file(top, ["prek.toml", ".pre-commit-config.yaml", ".pre-commit-config.yml"])
    if config:
        prek = config.endswith("prek.toml") or bool(shutil.which("prek")) and not shutil.which("pre-commit")
        name = "prek" if prek else "pre-commit"
        shim = r"\bprek\b|pre_commit|pre-commit\.com|pre-commit (run|hook-impl)"
        managers.append(Manager(name, config, pre_commit_events(config), shim, f"{name} install"))
    return managers


# --- the checks ---------------------------------------------------------------


def command(*args: str) -> str:
    return " ".join(shlex.quote(a) for a in args)


def config_command(setting: Setting, *args: str) -> str:
    """A fix that edits the file at fault, or advice when no file holds the setting."""
    if setting.in_file:
        return command("git", "config", "--file", setting.origin, *args)
    return f"stop setting {setting.key} on the command line or in GIT_CONFIG_* variables"


def valueless(hook: ConfigHook) -> list[Setting]:
    return [s for s in hook.settings if s.value is None and s.key.endswith((".command", ".event"))]


def section_command(hook: ConfigHook, *args: str) -> str:
    """The same edit in every file that holds a part of this hook."""
    loose = next((s for s in hook.settings if not s.in_file), None)
    if loose:
        return config_command(loose)  # advice, which cannot be part of a command
    first_in_file = {s.origin: s for s in hook.settings}
    return " && ".join(config_command(s, *args) for s in first_in_file.values())


def register(config: str, event: str, name: str, run: str) -> str:
    """A fix that adds a config hook. It runs as well as the others, so no hook is lost."""
    edit = ("git", "config", "--file", config)
    return command(*edit, f"hook.{name}-{event}.command", run) + " && " + command(*edit, f"hook.{name}-{event}.event", event)


def source(setting: Setting) -> str:
    return f"{setting.origin} ({setting.scope})" if setting.in_file else setting.origin


class Examiner:
    """Checks one worktree. A fix must not turn off a hook elsewhere, so the checks can look at the siblings."""

    def __init__(self, tree: Worktree, version: tuple[int, int]):
        self.tree, self.top, self.version = tree, tree.path, version
        self.siblings: list[Examiner] = []  # the other worktrees, the main one first
        self.is_main = False
        self.events = BARE_EVENTS if tree.bare else EVENTS
        found = rev_parse(self.top, ("--git-dir",), ("--git-common-dir",), ("--git-path", "hooks"))
        self.git_dir, self.common_dir, self.hooks_dir = (os.path.normpath(os.path.join(self.top, p)) for p in found)
        self.shared_hooks = os.path.join(self.common_dir, "hooks")
        self.shared_config = os.path.join(self.common_dir, "config")
        self.settings = read_settings(self.top)
        paths = [s for s in self.settings if s.key == "core.hookspath"]
        self.hooks_path = paths[-1] if paths else None
        self.overridden_paths = paths[:-1]
        value = (self.hooks_path.value or "") if self.hooks_path else ""
        self.broken = self.hooks_path is not None and (not value or not os.path.isdir(self.hooks_dir))
        self.files = {} if self.broken else self.hook_files(self.hooks_dir)
        self.managers = [] if tree.bare else find_managers(self.top, value)
        self.config_hooks = read_config_hooks(self.settings)
        self.explained: set[str] = set()  # events that a finding already accounts for

    def hook_files(self, folder: str) -> dict[str, str]:
        return {event: path for event, path in hook_files(folder).items() if event in self.events}

    def add(self, code: str, level: str, why: str, where: str, fix: list[str], events: list[str] | None = None) -> None:
        events = events or []
        self.tree.findings.append(Finding(code, level, why, where, fix, events))
        self.explained.update(events)

    def run(self) -> None:
        self.check_config_hooks()
        for event, path in self.files.items():
            self.tree.runs.setdefault(event, []).append(path)
        self.check_hooks_path()
        self.check_skipped_files()
        self.check_worktree_git_dir()
        self.check_shadowed()
        self.check_managers()
        self.check_runs_twice()
        levels = {f.level for f in self.tree.findings}
        self.tree.state = FAIL if FAIL in levels else WARN if WARN in levels else "ok" if self.tree.runs else "none"

    # Git 2.54 hook.<name>.*

    def check_config_hooks(self) -> None:
        switched_off = set()
        for hook in self.config_hooks.values():
            if not hook.events and not hook.command and not valueless(hook):
                continue  # hook.<event>.enabled or hook.<event>.jobs
            for event in self.check_config_hook(hook):
                switch = self.config_hooks.get(event)
                if self.version >= (2, 55) and switch and switch.disabled:
                    switched_off.add(event)
                else:
                    self.tree.runs.setdefault(event, []).append(f"hook.{hook.name}")
        for event in sorted(switched_off):
            switch = self.config_hooks[event].enabled
            self.add(
                "config-hook-disabled", WARN, f"hook.{event}.enabled turns off every config hook for {event}.",
                source(switch), [config_command(switch, "--unset-all", f"hook.{event}.enabled")], [event],
            )

    def check_config_hook(self, hook: ConfigHook) -> list[str]:
        """Reports what is wrong with one config hook. Returns the events that it runs for."""
        name = hook.name
        any_event = next(iter(hook.events.values()), None)
        known = [e for e in hook.events if e in self.events]
        if self.version < (2, 54):
            if known:
                self.add(
                    "config-hook-ignored", FAIL,
                    f"hook.{name} is a config hook. Git %d.%d ignores it, because config hooks need Git 2.54." % self.version,
                    source(any_event), ["install Git 2.54 or later"], known,
                )
            return []
        if any_event and name in EVENTS:
            fatal = self.version >= (2, 55)
            effect = "This Git refuses" if fatal else "Git 2.55 and later refuse"
            self.add(
                "config-hook-fatal", FAIL if fatal else WARN,
                f"hook.{name} is named after a hook event. {effect} to run any hook, so every add and commit fails.",
                source(any_event), [section_command(hook, "--rename-section", f"hook.{name}", f"hook.my-{name}")],
            )
            if fatal:
                return []
        # Git also stops at an entry that a later one replaces.
        empty = valueless(hook)
        no_command = hook.events and not hook.disabled and not (hook.command and hook.command.value)
        if empty or no_command:
            at = empty[0] if empty else hook.command or any_event
            missing = at.key if empty else f"hook.{name}.command"
            complete = hook.command and hook.command.value and any(hook.events)  # without this entry
            twins = [s for s in hook.settings if s.value and (s.origin, s.key) == (at.origin, at.key)]
            if complete and not twins:
                fix = config_command(at, "--unset-all", at.key)
            else:
                fix = section_command(hook, "--remove-section", f"hook.{name}")
            self.add(
                "config-hook-fatal", FAIL, f"{missing} has no value, so Git stops with an error instead of committing.",
                source(at), [fix],
            )
            return []
        for event, setting in hook.events.items():
            meant = next((e for e in self.events if e.replace("-", "") == re.sub(r"[-_ ]", "", event.lower())), None)
            if meant and event not in EVENTS:
                fix = config_command(setting, "--replace-all", f"hook.{name}.event", meant, f"^{re.escape(event)}$")
                self.add(
                    "config-hook-unknown-event", FAIL,
                    f'hook.{name}.event is "{event}". Git ignores it, because the event is called "{meant}".',
                    source(setting), [fix], [meant],
                )
        off = hook.enabled if hook.disabled else hook.reset if not hook.events else None
        if off:
            variable = off.key.rpartition(".")[2]
            pattern = [r"^$"] if off is hook.reset else []
            self.add(
                "config-hook-disabled", WARN, f"hook.{name} is turned off here by hook.{name}.{variable}.",
                source(off), [config_command(off, "--unset-all", f"hook.{name}.{variable}", *pattern)], known,
            )
        elif not hook.events:
            self.add(
                "config-hook-no-event", WARN, f"hook.{name} has a command but no event, so it never runs.",
                source(hook.command), [config_command(hook.command, "--add", f"hook.{name}.event", "EVENT")],
            )
        else:
            return known
        return []

    # core.hooksPath

    def check_hooks_path(self) -> None:
        setting = self.hooks_path
        if not setting:
            return
        if not self.broken:
            linked = [x for x in self.siblings if not x.is_main]
            home = next((x.top for x in linked if is_inside(self.hooks_dir, x.top)), None)
            if home:
                self.add(
                    "hooks-path-in-linked-worktree", WARN,
                    f"core.hooksPath points into the linked worktree {home}. Hooks stop when that worktree is removed.",
                    source(setting), [f"copy {shlex.quote(self.hooks_dir)} to a lasting place and set core.hooksPath to it"],
                )
            return
        value = setting.value or ""
        if not value:
            problem = "is empty, so Git runs nothing from any hooks folder"
        elif os.path.exists(self.hooks_dir):
            problem = f'is "{value}", which is not a folder. Git runs nothing from it and prints no error'
        else:
            problem = f'is "{value}", and that folder does not exist. Git skips it and prints no error'
        files = hook_files(self.shared_hooks)
        for overridden in self.overridden_paths:
            files.update(hook_files(self.folder_of(overridden)))
        for sibling in self.sharing_siblings():
            files = {**sibling.files, **files}
        waiting = {e for m in self.managers for e in m.events} | set(files)
        lost = [e for e in self.events if e in waiting and e not in self.tree.runs]
        fixes = [self.fix_hooks_path(setting, value)]
        if self.tree.bare and self.siblings and value and not value.startswith(("/", "~")):
            # The setting is there for the worktrees, so it must stay.
            if not lost:
                return
            fixes = [command("mkdir", "-p", self.hooks_dir) + " && " + command("ln", "-s", *(files[e] for e in lost), self.hooks_dir)]
        if self.managers and fixes[0] == config_command(setting, "--unset-all", "core.hooksPath"):
            names = " and ".join(m.name for m in self.managers)
            fixes.append(f"after that, run the doctor again to see whether {names} must be installed")
        self.add(
            "hooks-path-broken", FAIL if lost else WARN, f"core.hooksPath {problem}.", source(setting), fixes, lost,
        )

    def folder_of(self, setting: Setting) -> str:
        return os.path.normpath(os.path.join(self.top, os.path.expanduser(setting.value or self.shared_hooks)))

    def sharing_siblings(self) -> list[Examiner]:
        """Worktrees where the setting that is broken here works, because it is a relative path."""
        here = (self.hooks_path.origin, self.hooks_path.value)
        return [
            x for x in self.siblings if x.hooks_path and not x.broken and (x.hooks_path.origin, x.hooks_path.value) == here
        ]

    def fix_hooks_path(self, setting: Setting, value: str) -> str:
        if not setting.in_file:
            return config_command(setting)
        here = command("cd", self.top)
        husky = next((m for m in self.managers if m.name == "husky"), None)
        installs = [here, *(m.install for m in self.managers)] if self.can_install_after_unset(setting) else []
        unset = config_command(setting, "--unset-all", "core.hooksPath")
        if setting.scope == "worktree":
            return " && ".join([unset, *installs])  # only this worktree reads the file
        if value.endswith("/_") and husky:
            # Husky sets core.hooksPath in the shared config. An included file could still override that.
            included = setting.scope == "local" and setting.origin != self.shared_config
            return " && ".join(([unset] if included else []) + [here, husky.install])
        relative = value and not os.path.isabs(value) and not value.startswith("~")
        if relative:
            folder = (value.removesuffix("/_")).rstrip("/")
            holders = (x for x in self.siblings if os.path.isdir(os.path.join(x.top, folder)))
            donor = next((x for x in holders if is_committed(x.top, x.tree.ref, folder)), None)
            if donor:
                copy = command("git", "-C", self.top, "checkout", donor.tree.ref, "--", folder)
                return f"{copy} && {here} && {husky_install(self.top, folder)}" if value.endswith("/_") else copy
            sharing = self.sharing_siblings()
            if sharing:
                if os.path.lexists(self.hooks_dir):
                    return f"replace the file {shlex.quote(self.hooks_dir)} with the folder {shlex.quote(sharing[0].hooks_dir)}"
                copy = command("cp", "-R", sharing[0].hooks_dir, self.hooks_dir)
                parent = os.path.dirname(self.hooks_dir)
                return copy if os.path.isdir(parent) else command("mkdir", "-p", parent) + " && " + copy
            if setting.scope in ("global", "system"):
                # Other repositories may have the folder, so override the setting here only. Husky does that itself.
                override = command("git", "config", "--file", self.shared_config, "core.hooksPath", self.shared_hooks)
                steps = [here, *(install_beside_hooks_path(m) for m in self.managers)] if self.managers else []
                return " && ".join([here, husky.install] if husky else [override, *steps])
        return " && ".join([unset, *installs])

    def can_install_after_unset(self, setting: Setting) -> bool:
        """Otherwise the fix only removes the setting. The next run of the doctor sees what is left and how to install."""
        if self.overridden_paths:  # one of these takes over, and Lefthook and pre-commit then refuse to install
            husky_takes_over = self.overridden_paths[-1].value == ".husky/_" and setting.scope == "worktree"
            return husky_takes_over and [m.name for m in self.managers] == ["husky"]
        hides = any(m.name == "husky" for m in self.managers) and hook_files(self.shared_hooks)
        return bool(self.managers) and not hides

    # hook files

    def check_skipped_files(self) -> None:
        if self.broken:
            return
        for event in self.events:
            path = os.path.join(self.hooks_dir, event)
            if os.path.islink(path) and not os.path.exists(path):
                target = os.path.normpath(os.path.join(self.hooks_dir, os.readlink(path)))
                self.add(
                    "hook-link-broken", FAIL, f"The {event} hook is a link to {target}, which does not exist. Git skips it.",
                    path, [f"restore {shlex.quote(target)}, or delete the link: {command('rm', path)}"], [event],
                )
            if not os.path.isfile(path) or os.access(path, os.X_OK) or is_empty_husky_shim(path):
                continue
            fix = command("chmod", "+x", path)
            if is_inside(path, self.top) and not self.tree.bare:
                name = os.path.relpath(path, self.top)
                if git(self.top, "ls-files", "--stage", "--", name).startswith("100644"):
                    fix += " && " + command("git", "-C", self.top, "update-index", "--chmod=+x", "--", name)
            self.add(
                "hook-not-executable", FAIL, f"The {event} hook is not executable, so Git skips it.", path, [fix], [event]
            )

    def check_worktree_git_dir(self) -> None:
        private = os.path.join(self.git_dir, "hooks")
        if self.git_dir == self.common_dir or os.path.realpath(private) == os.path.realpath(self.hooks_dir):
            return
        for event, path in hook_files(private).items():
            target = os.path.join(self.hooks_dir, event)
            if os.path.lexists(target):
                fix = f"compare it with {shlex.quote(target)}, which Git uses, then delete one"
            elif self.hooks_path:
                fix = f"move it to the folder that core.hooksPath should name. That is {self.hooks_dir} now"
            else:
                fix = command("mkdir", "-p", self.hooks_dir) + " && " + command("mv", path, target)
            self.add(
                "hook-in-worktree-git-dir", WARN if event in self.tree.runs else FAIL,
                f"A {event} hook is in this worktree's private Git folder. Git never looks there.", path, [fix], [event],
            )

    def check_shadowed(self) -> None:
        if not self.hooks_path or self.broken:
            return
        hidden = {self.shared_hooks: "repository"}
        for setting in self.overridden_paths:
            hidden.setdefault(self.folder_of(setting), setting.scope)
        hidden.pop(self.hooks_dir, None)
        for folder, owner in hidden.items():
            for event, path in self.hook_files(folder).items():
                self.add_shadowed(event, path, owner)

    def add_shadowed(self, event: str, path: str, owner: str) -> None:
        setting = self.hooks_path
        whose = "This repository" if owner == "repository" else f"The {owner} core.hooksPath"
        why = f"{whose} has a {event} hook in {os.path.dirname(path)}. "
        why += f"Git ignores that folder, because core.hooksPath is {self.hooks_dir}"
        running = self.tree.runs.get(event, [])
        if any(self.starts(r, path) for r in running):
            return  # it runs after all, for example through the fix below
        if running:
            fix = f"check that {running[-1]} calls it, or delete {shlex.quote(path)}"
            self.add("hook-shadowed", WARN, f"{why}. A different {event} hook runs instead.", source(setting), [fix])
            return
        outside = setting.scope in ("global", "system")
        if not setting.in_file:
            fix = config_command(setting)
        elif self.version >= (2, 54):
            # In the file that hides the hook, so that worktrees which still run it do not run it twice.
            fix = register(self.shared_config if outside else setting.origin, event, f"{owner}-hooks", shlex.quote(path))
        elif outside:
            fix = command("git", "config", "--file", self.shared_config, "core.hooksPath", self.shared_hooks)
            fix = f"install Git 2.54 or later, or use only this repository's hooks: {fix}"
        else:
            fix = f"install Git 2.54 or later, or call {shlex.quote(path)} from this repository's {event} hook"
        self.add("hook-shadowed", FAIL, f"{why}, which has no {event} hook.", source(setting), [fix], [event])

    # hook managers

    def check_managers(self) -> None:
        if any(f.code == "hooks-path-broken" and f.level == FAIL for f in self.tree.findings):
            return  # its fix already runs the installers
        for manager in self.managers:
            here = command("cd", self.top)
            missing, replaced = [], []
            for event in manager.events:
                if event in self.explained:
                    continue
                running = self.tree.runs.get(event)
                if not running:
                    missing.append(event)
                elif not any(self.belongs_to(manager, r) for r in running):
                    replaced.append(event)
            code, config = f"{manager.name}-shim-missing", os.path.relpath(manager.config, self.top)
            if missing:
                self.add(
                    code, FAIL, f"{config} defines {', '.join(missing)}, but {manager.name} is not installed for it.",
                    source(self.hooks_path) if self.hooks_path else self.hooks_dir,
                    [self.fix_manager(manager, missing)], missing,
                )
            if replaced:
                self.add(
                    code, WARN,
                    f"{config} defines {', '.join(replaced)}, but the hook that runs does not mention {manager.name}.",
                    self.hooks_dir, [f"check that it calls {manager.name}, or run: {here} && {manager.install}"],
                )

    def fix_manager(self, manager: Manager, events: list[str]) -> str:
        here, setting = command("cd", self.top), self.hooks_path
        install = f"{here} && {manager.install}"
        if manager.name == "husky":
            return self.fix_husky(install)
        if not setting or (manager.name == "prek" and self.version >= (2, 54)):
            return install
        if not setting.in_file:
            return config_command(setting)
        if self.hooks_dir == self.shared_hooks:
            return f"{here} && {install_beside_hooks_path(manager)}"
        if self.version < (2, 54):
            blocked = f"{manager.name} does not install while core.hooksPath is set in {setting.origin}"
            return f"{blocked}. Remove the setting if nothing else needs it, then run: {install}"
        # Add config hooks, which run beside the hooks in core.hooksPath.
        config = self.shared_config if setting.scope in ("global", "system") else setting.origin
        if manager.name == "lefthook":
            return " && ".join(register(config, e, "lefthook", f"lefthook run {e}") for e in events)
        paths = {e: shlex.quote(os.path.join(self.shared_hooks, e)) for e in events}
        added = " && ".join(register(config, e, "pre-commit", path) for e, path in paths.items())
        return f"{here} && {install_beside_hooks_path(manager)} && {added}"

    def fix_husky(self, install: str) -> str:
        """Husky sets core.hooksPath for the whole repository, which hides the hooks that run now."""
        setting = self.hooks_path
        outside = not setting or setting.scope in ("global", "system")
        elsewhere = setting and any(x.files and x.hooks_dir != self.hooks_dir for x in self.sharing_siblings())
        if outside and not elsewhere and (self.version >= (2, 54) or not self.files):
            keep = [register(self.shared_config, e, "kept", shlex.quote(p)) for e, p in self.files.items()]
            return " && ".join([install, *keep])
        already = setting and re.fullmatch(r"[^/~].*/_", setting.value or "")  # Husky set it, and would set the same
        if setting and setting.origin == self.shared_config and (already or not elsewhere) and not self.files:
            return install
        if setting and not setting.in_file:
            return config_command(setting)
        if setting and not outside and setting.origin != self.shared_config:
            why = f"Husky writes {self.shared_config}, but core.hooksPath in {setting.origin} overrides that"
            return f"{why}. Move the hooks that you still need to .husky, remove that setting, then run: {install}"
        now = f"core.hooksPath in {setting.origin}" if setting else self.hooks_dir
        return f"Husky replaces {now}. Move the hooks that you still need from there to .husky, then run: {install}"

    def starts(self, running: str, path: str) -> bool:
        """Does this hook run the hook file at `path`, as far as its text shows?"""
        body = self.body(running)
        same = os.path.realpath(path) == os.path.realpath(self.script_of(running))
        return same or path in body or shlex.quote(path) in body

    def belongs_to(self, manager: Manager, running: str) -> bool:
        return is_inside(running, manager.config) or bool(re.search(manager.shim, self.body(running)))

    def script_of(self, running: str) -> str:
        """The file that a hook starts: the hook file, or the first word of a config hook's command."""
        if not running.startswith("hook."):
            return running
        try:
            first = shlex.split(self.command_of(running))[0]
        except (ValueError, IndexError):
            return ""  # not a simple command
        return os.path.join(self.top, os.path.expanduser(first))

    def command_of(self, running: str) -> str:
        return self.config_hooks[running[len("hook."):]].command.value or "" if running.startswith("hook.") else ""

    def body(self, running: str) -> str:
        return self.command_of(running) + "\n" + read_text(self.script_of(running))

    def check_runs_twice(self) -> None:
        for event, running in self.tree.runs.items():
            path = running[-1]
            if path.startswith("hook."):
                continue
            for other in running[:-1]:
                both = any(self.belongs_to(m, path) and self.belongs_to(m, other) for m in self.managers)
                if both or self.starts(other, path):
                    at = self.config_hooks[other[len("hook."):]].command.origin
                    self.add(
                        "hook-runs-twice", WARN, f"{event} runs twice: once from {other}, and once from the hooks folder.",
                        path, [f"keep one of them: {other} in {at}, or {path}. Another worktree or repository may use either"],
                    )


@functools.cache
def is_committed(top: str, ref: str, folder: str) -> bool:
    try:
        return bool(ref and git(top, "ls-tree", "-d", ref, "--", folder))
    except GitError:
        return False  # a branch with no commits


def is_inside(path: str, folder: str) -> bool:
    return os.path.isabs(path) and os.path.commonpath([path, folder]) == folder


def compare_with_main(repo: Repo) -> None:
    """Catch-all: an event that runs in the main checkout, but not here, for no reason found above."""
    main = repo.worktrees[0]
    for tree in repo.worktrees[1:]:
        if tree.state in ("skipped", "error"):
            continue
        explained = {e for f in tree.findings for e in f.events}
        lost = [e for e in main.runs if e not in tree.runs and e not in explained]
        if lost:
            why = f"{', '.join(lost)} runs in the main checkout but not here."
            fix = f"compare {shlex.quote(tree.path)} with {shlex.quote(main.path)}"
            tree.findings.append(Finding("differs-from-main", WARN, why, main.path, [fix], lost))
            tree.state = FAIL if tree.state == FAIL else WARN


# --- finding repositories -----------------------------------------------------


def is_repo(folder: str) -> bool:
    if os.path.exists(os.path.join(folder, ".git")):
        return True
    return all(os.path.exists(os.path.join(folder, n)) for n in ("HEAD", "objects", "refs"))


def find_repos(path: str, depth: int) -> list[str]:
    """The repository that holds `path`, and every repository up to `depth` folders below it."""
    if is_repo(path):
        return [path]
    found = []
    try:
        git(path, "rev-parse", "--git-dir")
        found.append(path)
    except GitError:
        pass
    level = [path]
    for _ in range(depth):
        below = []
        for folder in level:
            try:
                with os.scandir(folder) as entries:
                    below += sorted(e.path for e in entries if e.is_dir(follow_symlinks=False) and e.name != "node_modules")
            except OSError:
                continue
        found += [f for f in below if is_repo(f)]
        level = [f for f in below if not is_repo(f)]
    return found


def audit(path: str, version: tuple[int, int]) -> Repo:
    trees, has_main = list_worktrees(path, version)

    def read(tree: Worktree) -> Examiner | None:
        if tree.state == "skipped":
            return None
        if not os.path.isdir(tree.path):
            tree.state, tree.note = "skipped", "folder is gone"
            return None
        try:
            return Examiner(tree, version)
        except GitError as error:
            tree.state, tree.note = "error", str(error).split("\n")[0]
            return None

    def examine(examiner: Examiner) -> None:
        examiner.siblings = [x for x in examiners if x is not examiner and not x.tree.bare]
        try:
            examiner.run()
        except GitError as error:
            examiner.tree.state, examiner.tree.note = "error", str(error).split("\n")[0]

    with ThreadPoolExecutor(max_workers=min(16, 2 * (os.cpu_count() or 4))) as pool:
        examiners = [x for x in pool.map(read, trees) if x]
        if has_main and examiners and examiners[0].tree is trees[0]:
            examiners[0].is_main = True
        list(pool.map(examine, examiners))
    repo = Repo(trees[0].path if has_main else path, trees)
    if has_main and trees[0].state not in ("skipped", "error"):
        compare_with_main(repo)
    return repo


# --- the report ---------------------------------------------------------------


def print_repo(repo: Repo) -> None:
    count = len(repo.worktrees)
    print(f"{repo.path}  ({count} worktree{'s' if count != 1 else ''})")
    names = {t.path: os.path.relpath(t.path, os.path.dirname(repo.path)) for t in repo.worktrees}
    names = {path: path if name.startswith("..") else name for path, name in names.items()}
    wide = max((len(n) for n in names.values()), default=0)
    branch_wide = max((len(t.branch) for t in repo.worktrees), default=0)
    for tree in repo.worktrees:
        runs = tree.note or ("runs " + ", ".join(tree.runs) if tree.runs else "runs no hooks")
        print(f"  {tree.state.upper():<7}  {names[tree.path]:<{wide}}  {tree.branch:<{branch_wide}}  {runs}")

    groups: dict[tuple, tuple[list[str], list[str]]] = {}
    for tree in repo.worktrees:
        for finding in tree.findings:
            key = (finding.level != FAIL, finding.code, finding.why, finding.where)
            where, fixes = groups.setdefault(key, ([], []))
            where.append(names[tree.path])
            fixes += [f for f in finding.fix if f not in fixes]
    for (warning, code, why, where), (trees, fixes) in sorted(groups.items(), key=lambda g: g[0][0]):
        print(f"\n  {'WARN' if warning else 'FAIL'} {code}: {', '.join(trees)}")
        print(f"    why  {why}")
        print(f"    at   {where}")
        for fix in fixes:
            print(f"    fix  {fix}")
    print()


def doctor(paths: list[str], depth: int, as_json: bool) -> int:
    version = git_version()
    repos: dict[str, Repo] = {}
    errors = []
    for path in paths:
        path = os.path.abspath(path)
        if not os.path.isdir(path):
            errors.append(f"{path}: not a folder")
            continue
        found = find_repos(path, depth)
        if not found:
            errors.append(f"{path}: no git repository here or up to {depth} folders below")
        for folder in found:
            try:
                common = os.path.realpath(os.path.join(folder, rev_parse(folder, ("--git-common-dir",))[0]))
                if common not in repos:
                    repos[common] = audit(folder, version)
            except GitError as error:
                errors.append(f"{folder}: {error}")

    trees = [t for r in repos.values() for t in r.worktrees]
    count = {state: sum(t.state == state for t in trees) for state in ("ok", WARN, FAIL, "none", "skipped", "error")}
    status = 2 if errors or count["error"] else 1 if count[FAIL] else 0
    if as_json:
        report = {
            "wthooks": __version__,
            "git": "{}.{}".format(*version),
            "summary": count,
            "repos": [dataclasses.asdict(r) for r in repos.values()],
            "errors": errors,
        }
        print(json.dumps(report, indent=2))
        return status
    for repo in repos.values():
        print_repo(repo)
    if trees:
        print(f"Hooks do not run as set up in {count[FAIL]} of {len(trees)} worktrees (git %d.%d)" % version)
    for error in errors:
        print(f"wthooks: {error}", file=sys.stderr)
    return status


def folders_deep(text: str) -> int:
    number = int(text)
    if number < 0:
        raise argparse.ArgumentTypeError("must not be negative")
    return number


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="wthooks", description="Find git worktrees whose hooks silently do not run.")
    parser.add_argument("--version", action="version", version=f"wthooks {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    sub = commands.add_parser(
        "doctor",
        help="check every worktree of every repository, without changing anything",
        epilog="Exit status: 0 no failures, 1 a worktree failed, 2 something could not be checked.",
    )
    sub.add_argument("paths", nargs="*", default=["."], help="a repository, or a folder that holds some (default: .)")
    sub.add_argument("--depth", type=folders_deep, default=3, help="how many folders deep to look for repositories (default: 3)")
    sub.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")  # a path need not be valid UTF-8
    try:
        status = doctor(args.paths, args.depth, args.json)
        sys.stdout.flush()
        return status
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:  # the reader, such as `head`, has seen enough
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())  # Python flushes again at exit
        return 141
    except (GitError, FileNotFoundError) as error:
        print(f"wthooks: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
