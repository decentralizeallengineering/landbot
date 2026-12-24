import os
import signal
import subprocess
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import landbot


def git(repo, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="Ann Example", GIT_AUTHOR_EMAIL="ann@example.invalid",
               GIT_COMMITTER_NAME="Ann Example", GIT_COMMITTER_EMAIL="ann@example.invalid")
    return subprocess.run(["git", *args], cwd=repo, env=env, check=True,
                          capture_output=True, text=True).stdout


def add_branch(repo, name, content="ok"):
    """Create ready/<name> from main with one new file holding content."""
    git(repo, "checkout", "-q", "-b", "ready/" + name, "main")
    with open(os.path.join(repo, name + ".txt"), "w") as f:
        f.write(content)
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", name)
    git(repo, "checkout", "-q", "main")


@pytest.fixture
def repo(tmp_path):
    r = str(tmp_path / "repo")
    os.mkdir(r)
    git(r, "init", "-q", "-b", "main")
    with open(os.path.join(r, "landbot.toml"), "w") as f:
        # The gate fails when any file in the tree contains the word BAD.
        f.write('gate = "! grep -rq BAD --include=*.txt ."\ntimeout = 30\n')
    git(r, "add", ".")
    git(r, "commit", "-q", "-m", "init")
    return r


def test_green_batch_lands(repo):
    for n in ("a", "b", "c"):
        add_branch(repo, n)
    assert landbot.main(["run", "--repo", repo]) == 0
    assert landbot.branches(repo, "ready") == []
    assert sorted(landbot.branches(repo, "landed")) == ["a", "b", "c"]
    files = git(repo, "ls-tree", "--name-only", "main").split()
    assert {"a.txt", "b.txt", "c.txt"} <= set(files)


def test_bad_ref_in_batch_of_four_is_isolated(repo):
    add_branch(repo, "one")
    add_branch(repo, "two")
    add_branch(repo, "three", content="BAD")
    add_branch(repo, "four")
    assert landbot.main(["run", "--repo", repo]) == 0
    assert landbot.branches(repo, "rejected") == ["three"]
    assert sorted(landbot.branches(repo, "landed")) == ["four", "one", "two"]
    assert landbot.branches(repo, "ready") == []
    assert os.path.exists(os.path.join(repo, "rejects", "three.log"))
    assert "three.txt" not in git(repo, "ls-tree", "--name-only", "main")


def test_pause_stops_run(repo):
    add_branch(repo, "a")
    open(os.path.join(repo, ".pause"), "w").close()
    assert landbot.main(["run", "--repo", repo]) == landbot.EXIT_PAUSED
    assert landbot.branches(repo, "ready") == ["a"]


def test_lock_blocks_second_run(repo):
    add_branch(repo, "a")
    with landbot.Lock(repo):
        assert landbot.main(["run", "--repo", repo]) == landbot.EXIT_LOCKED
    assert landbot.branches(repo, "ready") == ["a"]
    assert landbot.main(["run", "--repo", repo]) == 0  # lock released, run proceeds
    assert landbot.branches(repo, "landed") == ["a"]


def test_stale_lock_is_taken_over(repo):
    add_branch(repo, "a")
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    with open(landbot.Lock(repo).path, "w") as f:
        f.write(str(p.pid))  # a pid that has exited
    assert landbot.main(["run", "--repo", repo]) == 0
    assert landbot.branches(repo, "landed") == ["a"]


def test_status_lists_queue(repo, capsys):
    add_branch(repo, "a")
    assert landbot.main(["status", "--repo", repo]) == 0
    out = capsys.readouterr().out
    assert "ready (1)" in out and "  a" in out


def set_gate(repo, command):
    with open(os.path.join(repo, "landbot.toml"), "w") as f:
        f.write('gate = "%s"\ntimeout = 30\n' % command)
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "gate")


def test_gate_that_cannot_run_rejects_nothing(repo, capsys):
    set_gate(repo, "no-such-program -q")
    for n in ("a", "b"):
        add_branch(repo, n)
    assert landbot.main(["run", "--repo", repo]) == 5
    err = capsys.readouterr().err
    assert "no-such-program: not found" in err or "no-such-program: command not found" in err
    assert landbot.branches(repo, "ready") == ["a", "b"] and landbot.branches(repo, "rejected") == []


def test_branch_that_removes_the_gate_script_is_rejected(repo):
    with open(os.path.join(repo, "check.sh"), "w") as f:
        f.write("#!/bin/sh\n")
    os.chmod(os.path.join(repo, "check.sh"), 0o755)
    set_gate(repo, "./check.sh")
    add_branch(repo, "good")
    git(repo, "checkout", "-q", "-b", "ready/bad", "main")
    git(repo, "rm", "-q", "check.sh")
    git(repo, "commit", "-q", "-m", "bad")
    git(repo, "checkout", "-q", "main")
    assert landbot.main(["run", "--repo", repo]) == 0
    assert landbot.branches(repo, "rejected") == ["bad"] and landbot.branches(repo, "landed") == ["good"]


@pytest.mark.parametrize("sig", [signal.SIGKILL, signal.SIGTERM])
def test_a_killed_run_leaves_nothing_behind(repo, tmp_path, capsys, sig):
    set_gate(repo, "sleep 61")
    add_branch(repo, "a")
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    env = dict(os.environ, TMPDIR=str(tmp))
    p = subprocess.Popen([sys.executable, landbot.__file__, "run", "--repo", repo], env=env)
    deadline = time.time() + 20
    while not list(tmp.glob("landbot-*/wt/a.txt")) and time.time() < deadline:
        time.sleep(0.05)
    landbot.main(["status", "--repo", repo])
    assert "state: running" in capsys.readouterr().out
    p.send_signal(sig)
    p.wait(20)
    if sig == signal.SIGTERM:  # a polite stop cleans up at once
        assert list(tmp.iterdir()) == []
    landbot.main(["status", "--repo", repo])
    assert ("state: idle, the last run was killed" if sig == signal.SIGKILL else "state: idle\n") in capsys.readouterr().out
    gate = subprocess.run(["pgrep", "-f", "^sleep 61$"], capture_output=True, text=True).stdout
    assert bool(gate) == (sig == signal.SIGKILL)
    git(repo, "worktree", "add", "-q", "--detach", str(tmp_path / "mine"), "main")  # a worktree of the user
    set_gate(repo, "true")
    assert landbot.main(["run", "--repo", repo]) == 0
    assert landbot.branches(repo, "landed") == ["a"]
    assert list(tmp.iterdir()) == []
    assert subprocess.run(["pgrep", "-f", "^sleep 61$"]).returncode == 1  # its gate is stopped too
    assert git(repo, "worktree", "list").count("\n") == 2 and (tmp_path / "mine").exists()


def test_an_empty_lock_is_not_a_running_process(repo, capsys):
    with open(os.path.join(repo, ".git", "landbot.lock"), "w"):
        pass
    landbot.main(["status", "--repo", repo])
    assert "running" not in capsys.readouterr().out
    assert landbot.main(["run", "--repo", repo]) == 0
