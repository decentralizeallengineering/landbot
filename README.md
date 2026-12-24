![landbot](docs/banner.gif)

# landbot

A local merge queue for git branches. It tests a batch, halves it when the tests fail, lands the good branches and rejects the bad one with its log.

The number in the picture: sixteen demo branches, one of them broken, with `batch_size = 16`. Nine test runs, fifteen landed, one rejected.

Python 3.10+, git 2.25+, Linux or macOS. Apache-2.0.

## How it works

Agents push branches named `ready/<name>`. `landbot run` merges them onto main in a temporary worktree, runs your gate command once on the whole batch, and lands the batch if it is green. If it is red, landbot halves the batch and re-gates until the bad refs are found. Landed refs are renamed `landed/<name>`. Bad refs are renamed `rejected/<name>` and their gate output is saved to `rejects/<name>.log`. Branches are taken oldest first, so a single bad branch cannot block the others. One `landbot run` takes at most `batch_size` branches (8 by default); run it again, or use the timer, for the rest.

If your branches meet on GitHub, use its merge queue; landbot is for one machine without a server.

## Install

Ubuntu and Debian refuse `pip install` outside a virtual environment. There, first run `sudo apt install git python3-venv && python3 -m venv .venv && . .venv/bin/activate`.

    pip install git+https://github.com/decentralizeallengineering/landbot

or run `python3 landbot.py` directly.

## Configure

Copy `landbot.toml.example` to `landbot.toml` in the repo root. Keys: `gate` (command, default `pytest -q`), `main` (default `main`), `batch_size` (default 8), `timeout` (seconds, default 600). Add `.pause` and `rejects/` to the repo's `.gitignore`.

- `touch .pause` stops runs (exit code 3); delete it to resume.
- Two runs never work at once (exit code 4). The lock ends with its process, so a killed run blocks nobody: the next one removes its worktree and gate process (finding that process needs Linux) and finishes a landing that was cut.
- Landing moves main to the gated batch commit. If main is checked out in the repo, its files follow. Your own uncommitted changes stay; if they are in the way, nothing lands and landbot says which file it is.
- A branch is rejected only for a merge conflict, or when it fails a gate that passes without it. If main itself fails the gate, a program is missing or the disk is full, the branches stay in `ready/` and landbot prints the reason (exit code 5).
- A name that is taken gets a number: `rejected/fix-2`, `rejects/fix-2.log`.

## Example

A new repository with two branches; the gate fails when a file named `broken` exists.

```console
$ git init -q -b main demo && cd demo && git config user.name Ann && git config user.email ann@example.invalid
$ echo 'gate = "test ! -e broken"' > landbot.toml && echo 'rejects/' > .gitignore && git add . && git commit -qm start
$ git switch -qc ready/docs && touch docs && git add . && git commit -qm docs
$ git switch -qc ready/parser main && touch broken && git add . && git commit -qm parser && git switch -q main
$ landbot run
landed   docs
rejected parser (log: rejects/parser.log)
```

From another clone, an agent hands in a branch with `git push origin my-branch:ready/fix-parser`.

The `systemd/` directory has a oneshot service, a path unit that fires when a `ready/*` branch appears, and a five-minute timer. Edit the paths, then copy them to `/etc/systemd/system/` and enable the path or timer unit. The path unit only sees loose refs; run `git config gc.packRefs false` if the repo packs refs, or use the timer.

## Update and remove

    pip install -U git+https://github.com/decentralizeallengineering/landbot
    pip uninstall landbot

Disable the systemd units first if you use them. Each repository keeps its `landed/*` and `rejected/*` branches, `landbot.toml` and `rejects/` until you delete them.

## Tests

    python3 -m pytest -q
