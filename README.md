# wthooks

[![CI](https://github.com/squinto-py/wthooks/actions/workflows/ci.yml/badge.svg)](https://github.com/squinto-py/wthooks/actions/workflows/ci.yml)

**Your pre-commit hook blocks a leaked key in one worktree and lets it through in the next. Git prints nothing.**
`wthooks doctor` finds the worktrees whose hooks silently do not run, and says why.

![The same commit in two worktrees. The hook blocks it in the main checkout. In the new worktree the hook folder is missing, so the commit passes. wthooks doctor names the cause and the fix.](docs/overview.svg)

- **It checks everything at once.** It looks at every worktree of every repository you point it at.
- **It says what to do.** For each problem it names the file at fault and prints the command that fixes it, or says what to decide.
- **It is read-only.** It never changes a repository or a config file, and it never runs a hook.
- **It is one Python file.** It needs Python 3.9 or later and Git 2.26 or later, and has no other dependencies. It is tested with Git 2.34, 2.39, 2.54 and 2.56.

## Quickstart

```sh
git clone https://github.com/squinto-py/wthooks
cd wthooks
./wthooks.py doctor ~/src     # every repository up to 3 folders below ~/src
```

## The problem

When Git can't find a hook, it prints nothing and carries on. New worktrees make that easy to hit.

Husky is the common case. `npx husky` sets `core.hooksPath` to `.husky/_` in `.git/config`, which all worktrees share.
The `.husky/_` folder is in `.gitignore`, so a new worktree doesn't have it. Your pre-commit checks don't run there until someone runs the installer in that worktree.
Coding agents that work in worktrees often skip that step.

This is what happens to a commit that a pre-commit hook should block:

| Hook style | Main checkout | New worktree |
| --- | --- | --- |
| Script in `.git/hooks` | Blocked | Blocked |
| `core.hooksPath` set to a committed folder | Blocked | Blocked, but **passes** on a branch without the folder |
| Husky 9 | Blocked | **Passes** until Husky is installed in that worktree |
| Lefthook 2 | Blocked | Blocked |
| prek 0.6 on Git 2.54 or later | Blocked | Blocked |
| `hook.<name>.command` in config, Git 2.54 or later | Blocked | Blocked |
| `hook.<name>.command` in config, older Git | **Passes** | **Passes** |

`tests/real_managers.sh` checks the Husky, Lefthook and prek rows with the real tools. The other tests cover the rest.

## See it work

```sh
examples/demo.sh
```

The demo makes a repository with a Husky hook that rejects fake keys. The hook blocks a commit in the main checkout, and the same commit passes in a new worktree. Then it asks the doctor:

```text
/tmp/demo/shop  (2 worktrees)
  OK       shop        main   runs pre-commit
  FAIL     shop-agent  agent  runs no hooks

  FAIL hooks-path-broken: shop-agent
    why  core.hooksPath is ".husky/_", and that folder does not exist. Git skips it and prints no error.
    at   /tmp/demo/shop/.git/config (local)
    fix  cd /tmp/demo/shop-agent && npm install && npx husky

Hooks do not run as set up in 1 of 2 worktrees (git 2.54)
```

It takes a few seconds, uses a temporary folder and leaves nothing behind.

To compare seven ways to set up a hook, open `docs/explorer.html` from your clone in a browser. For each one it shows where the commit passes, what the doctor says, and what the fix changes. It is one file and works offline.

## Install

Use [pipx](https://pipx.pypa.io):

```sh
pipx install git+https://github.com/squinto-py/wthooks
```

You can also run `./wthooks.py` from the clone without installing it.

## Usage

```sh
wthooks doctor                # this repository, all its worktrees
wthooks doctor ~/src          # every repository up to 3 folders below ~/src
wthooks doctor a b --json     # several places, as JSON
```

| Option | Meaning |
| --- | --- |
| `--depth N` | How many folders deep to look for repositories. The default is 3, and 0 looks only at the path itself |
| `--json` | Print the report as JSON |

| Exit status | Meaning |
| --- | --- |
| 0 | No failures. There may be warnings |
| 1 | At least one worktree has a failure |
| 2 | Something could not be checked, such as a path that is not a repository |
| 130, 141 | Interrupted, or the reader closed the pipe, as `head` does |

The search doesn't look inside a repository that it finds. To check a submodule, give its path. If you start in a subfolder of a repository, the search does go on below that subfolder, so a home folder under Git doesn't hide your projects.

A bare repository is listed as one more worktree, with the branch `(bare)`. For it, only the hooks that a push starts count, such as `pre-receive` and `update`.

## Why not the usual ways

| | Checks all worktrees | Checks many repositories | Names the config file | Says what is missing |
| --- | --- | --- | --- | --- |
| Making a test commit | No | No | No | No |
| `git config --show-origin core.hooksPath` | No | No | Yes | No. It prints a folder that may not exist |
| `git hook list pre-commit` (Git 2.54) | No | No | No, only the scope | No. It says that no hook was found |
| `lefthook install`, `npx husky`, `prek install` | No | No | No | No. They install, for one tool |
| [git-hook-doctor](https://github.com/cuijialin8888-code/git-hook-doctor) (Python) | One at a time | No | Yes | Yes |
| [git-hook-doctor](https://github.com/6t9xstar/git-hook-doctor) (Go) | One at a time | No | Yes | Yes |
| **wthooks** | Yes | Yes | Yes | Yes |

The two git-hook-doctor projects were compared by their READMEs in December 2026. For one checkout they look deeper than wthooks does: they also check line endings, `#!` lines and missing interpreters, and the Go one can apply fixes. Use them when a hook runs but breaks.

## What it reports

A **failure** means that a hook is set up and Git will not run it, or that Git stops with an error. A **warning** needs a person to decide.

| Code | Meaning | Level |
| --- | --- | --- |
| `hooks-path-broken` | `core.hooksPath` is empty, or its folder doesn't exist in this worktree | Failure. Warning if no hook is lost, for example with `/dev/null` in a repository that has no hooks |
| `hooks-path-in-linked-worktree` | `core.hooksPath` points into another linked worktree, so hooks stop when that worktree is removed | Warning |
| `hook-not-executable` | The hook file has no executable bit | Failure |
| `hook-link-broken` | The hook is a link to a file that doesn't exist | Failure |
| `hook-in-worktree-git-dir` | The hook is in `.git/worktrees/<name>/hooks`, where Git never looks. Scripts that use `git rev-parse --git-dir` put it there | Failure. Warning if the event has another hook |
| `hook-shadowed` | `core.hooksPath` hides a hook. For example, a global path hides the repository's hooks, or a repository's path hides your global ones | Failure. Warning if the event has another hook, which may call it |
| `husky-shim-missing`, `lefthook-shim-missing`, `prek-shim-missing`, `pre-commit-shim-missing` | The manager's config is there, but its hook isn't installed | Failure. Warning if the event has another hook |
| `config-hook-ignored` | `hook.<name>` is set, but Git is older than 2.54 | Failure |
| `config-hook-unknown-event` | `hook.<name>.event` is misspelled, such as `precommit` | Failure |
| `config-hook-fatal` | `hook.<name>` has no command, or has the name of an event. Git stops with an error | Failure. Warning if only a newer Git stops |
| `config-hook-disabled` | `enabled = false` or an empty `event` turns the hook off here | Warning |
| `config-hook-no-event` | `hook.<name>` has a command but no event | Warning |
| `hook-runs-twice` | The same hook is in config and in the hooks folder | Warning |
| `differs-from-main` | An event runs in the main checkout but not here, and no check above explains it | Warning |

Read a fix before you run it. A printed command should not turn off a hook that works now, here or in another worktree or repository. Some commands add a hook to every worktree by editing `.git/config`.
When several settings interact and no single command is safe, the fix is a sentence that says what to decide.
Run the doctor again after a fix, because one problem can hide another.

## Limits

- It checks that Git starts a hook. It can't check that the hook does its job. For example, a Lefthook hook that can't find the `lefthook` program prints a message and lets the commit through.
- `HUSKY=0`, `LEFTHOOK=0` and `git commit --no-verify` turn hooks off at run time. It doesn't look for them.
- It uses the first `git` on your `PATH` and your current environment. An editor may use another Git or pass its own settings.
- It finds a manager's hooks by reading its config with simple patterns, not a full YAML or TOML parser. It doesn't follow Lefthook's `extends` and `remotes`.
- It can't tell whether a custom hook calls another hook, so it warns and leaves that to you.
- It reads the text of a hook to see which manager or script it starts, and can miss an indirect call.
- It expects Husky 9. For older versions, the printed `npx husky` doesn't install the hooks.
- With `git init --separate-git-dir`, run it from the main checkout. Git doesn't record that place, so from a linked worktree the main checkout is skipped.
- With a bare repository there is no main checkout, so `differs-from-main` isn't checked.
- It doesn't check fsmonitor or Perforce hooks.
- It is tested on Linux. macOS should work but is untested. Windows isn't supported.

## Development

`tests/run.sh` runs the test suite offline, in temporary repositories. For most failures, a test makes a commit that should be blocked, sees it pass, runs the printed fix, and sees the commit blocked. It also checks that the fix changes nothing in the other worktrees.

`tests/real_managers.sh` needs `husky`, `lefthook`, `prek` and `pre-commit` on your `PATH`.

`docs/record.py` records the results in `docs/explorer.html` again. Run it after you change what the doctor prints.

## License

[MIT](LICENSE)
