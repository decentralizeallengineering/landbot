import os
import shutil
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
    while not list(tmp.glob("landbot-*/landbot-*/a.txt")) and time.time() < deadline:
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
    assert "state: idle" in capsys.readouterr().out
    assert landbot.main(["run", "--repo", repo]) == 0


def test_a_lock_with_a_reused_process_number_is_taken_over(repo):
    with open(os.path.join(repo, ".git", "landbot.lock"), "w") as f:
        f.write(str(os.getppid()))  # alive, but not landbot
    add_branch(repo, "a")
    assert landbot.main(["run", "--repo", repo]) == 0
    assert landbot.branches(repo, "landed") == ["a"]


def test_a_second_run_waits_outside(repo, capsys):
    with landbot.Lock(repo):
        assert landbot.main(["run", "--repo", repo]) == landbot.EXIT_LOCKED
        landbot.main(["status", "--repo", repo])
    assert "state: running" in capsys.readouterr().out


@pytest.mark.parametrize("prefix,content", [("rejected", "BAD"), ("landed", "ok")])
def test_a_name_handed_in_again_does_not_stop_the_queue(repo, prefix, content):
    for n in ("fix", "good1"):
        add_branch(repo, n, content if n == "fix" else "ok")
    assert landbot.main(["run", "--repo", repo]) == 0
    git(repo, "checkout", "-q", "-b", "ready/fix", prefix + "/fix")
    git(repo, "commit", "-q", "--allow-empty", "-m", "again")
    git(repo, "checkout", "-q", "main")
    add_branch(repo, "good2")
    assert landbot.main(["run", "--repo", repo]) == 0
    assert set(landbot.branches(repo, prefix)) >= {"fix", "fix-2"} and "good2" in landbot.branches(repo, "landed")
    assert landbot.branches(repo, "ready") == []
    assert prefix == "landed" or os.path.exists(os.path.join(repo, "rejects", "fix-2.log"))


def test_a_name_inside_a_taken_name(repo):
    add_branch(repo, "a", "BAD")
    landbot.main(["run", "--repo", repo])
    git(repo, "branch", "-m", "rejected/a", "ready/a/b")
    git(repo, "branch", "rejected/a", "main")
    assert landbot.main(["run", "--repo", repo]) == 0
    assert set(landbot.branches(repo, "rejected")) == {"a", "a-b-2"}


def test_main_that_fails_its_own_gate_rejects_nothing(repo, capsys):
    set_gate(repo, "echo no module named pytest; false")
    for n in ("a", "b", "c"):
        add_branch(repo, n)
    assert landbot.main(["run", "--repo", repo]) == 5
    assert "no module named pytest" in capsys.readouterr().err
    assert sorted(landbot.branches(repo, "ready")) == ["a", "b", "c"]


def test_a_branch_without_common_history_is_rejected(repo):
    git(repo, "checkout", "-q", "--orphan", "ready/alien")
    git(repo, "commit", "-q", "-m", "alien")
    git(repo, "checkout", "-q", "main")
    add_branch(repo, "good")
    assert landbot.main(["run", "--repo", repo]) == 0
    assert landbot.branches(repo, "rejected") == ["alien"] and landbot.branches(repo, "landed") == ["good"]


def test_your_own_changes_survive_and_say_why_nothing_lands(repo, capsys):
    with open(os.path.join(repo, "a.txt"), "w") as f:
        f.write("mine, not in git\n")
    git(repo, "checkout", "-q", "-b", "ready/a", "main")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-q", "-m", "a")
    git(repo, "checkout", "-q", "main")
    with open(os.path.join(repo, "a.txt"), "w") as f:
        f.write("mine again\n")
    before = git(repo, "rev-parse", "main")
    assert landbot.main(["run", "--repo", repo]) == landbot.EXIT_UNJUDGED
    assert "a.txt" in capsys.readouterr().err and git(repo, "rev-parse", "main") == before
    assert landbot.branches(repo, "ready") == ["a"]
    with open(os.path.join(repo, "a.txt")) as f:
        assert f.read() == "mine again\n"


KILL_IN_LANDING = """
import os, signal, sys
sys.path.insert(0, %r)
import landbot
real, step = landbot.git, int(sys.argv[2])
seen = [0]
def git(*args, cwd, check=True):
    landing = os.path.exists(os.path.join(sys.argv[1], ".git", "landbot.landing"))
    if landing or args[:2] == ("merge", "--ff-only"):
        seen[0] += 1
        if seen[0] == step:
            if args[0] in ("read-tree", "merge"):  # cut while the files are written
                repo = sys.argv[1]
                open(os.path.join(repo, ".git", "index.lock"), "w").close()
                with open(os.path.join(repo, "a.txt"), "w") as f:
                    f.write("half")
                os.path.exists(repo + "/gone.txt") and os.unlink(repo + "/gone.txt")
            os.kill(os.getpid(), signal.SIGKILL)
    return real(*args, cwd=cwd, check=check)
landbot.git = git
landbot.main(["run", "--repo", sys.argv[1]])
"""


@pytest.mark.parametrize("step", range(1, 7))
def test_killed_at_every_step_of_a_landing(repo, tmp_path, step):
    for name in ("gone.txt", "mine.txt"):
        with open(os.path.join(repo, name), "w") as f:
            f.write("old\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "files")
    add_branch(repo, "a", "a" * 5000)
    git(repo, "checkout", "-q", "-b", "ready/b", "main")
    git(repo, "rm", "-q", "gone.txt")
    git(repo, "commit", "-q", "-m", "b")
    git(repo, "checkout", "-q", "main")
    with open(os.path.join(repo, "mine.txt"), "w") as f:
        f.write("my open work\n")
    script = tmp_path / "kill.py"
    script.write_text(KILL_IN_LANDING % os.path.dirname(landbot.__file__))
    p = subprocess.run([sys.executable, str(script), repo, str(step)], capture_output=True, text=True)
    assert p.returncode in (-signal.SIGKILL, 0), p.stderr
    add_branch_beside(repo, tmp_path, "later")
    assert landbot.main(["run", "--repo", repo]) == 0
    assert sorted(landbot.branches(repo, "landed")) == ["a", "b", "later"] and landbot.branches(repo, "ready") == []
    assert git(repo, "status", "--porcelain").split() == ["M", "mine.txt"]
    with open(os.path.join(repo, "a.txt")) as f:
        assert len(f.read()) == 5000
    with open(os.path.join(repo, "mine.txt")) as f:
        assert f.read() == "my open work\n"


@pytest.mark.parametrize("name", ["index.lock", "refs/heads/main.lock", "refs/heads/ready/a.lock", "refs/heads/landed/a.lock",
                                  "packed-refs.lock", "HEAD.lock"])
def test_a_git_lock_left_by_a_killed_landing_is_cleared(repo, monkeypatch, name):
    add_branch(repo, "a")
    real, git_dir = landbot.git, os.path.join(repo, ".git")

    def cut(*args, cwd, check=True):
        if args[0] == "read-tree" and "-n" not in args:
            raise KeyboardInterrupt
        return real(*args, cwd=cwd, check=check)
    monkeypatch.setattr(landbot, "git", cut)
    with pytest.raises(KeyboardInterrupt):
        landbot.main(["run", "--repo", repo])
    monkeypatch.setattr(landbot, "git", real)
    real_restore = landbot.restore

    def late(*args):  # the dying git makes its lock only now
        if not made:
            made.append(1)
            os.makedirs(os.path.dirname(os.path.join(git_dir, name)), exist_ok=True)
            open(os.path.join(git_dir, name), "w").close()
        return real_restore(*args)
    made = []
    monkeypatch.setattr(landbot, "restore", late)
    assert landbot.main(["run", "--repo", repo]) == 0
    assert landbot.branches(repo, "landed") == ["a"] and git(repo, "status", "--porcelain") == ""


def test_a_ref_lock_from_a_killed_run_is_cleared_before_the_next(repo):
    add_branch(repo, "a")
    open(os.path.join(repo, ".git", "refs", "heads", "main.lock"), "w").close()
    assert landbot.main(["run", "--repo", repo]) == 0
    assert landbot.branches(repo, "landed") == ["a"]


def test_the_log_names_the_rejected_commit(repo):
    add_branch(repo, "a", "BAD")
    add_branch(repo, "b")
    commit = git(repo, "rev-parse", "ready/a").strip()
    landbot.main(["run", "--repo", repo])
    with open(os.path.join(repo, "rejects", "a.log")) as f:
        assert f.readline() == "commit %s\n" % commit


def add_branch_beside(repo, tmp_path, name):
    """A new ready branch without touching the checkout of main."""
    wt = str(tmp_path / ("wt-" + name))
    git(repo, "worktree", "add", "-q", "-b", "ready/" + name, wt, "main")
    with open(os.path.join(wt, name + ".txt"), "w") as f:
        f.write("ok")
    git(wt, "add", ".")
    git(wt, "commit", "-q", "-m", name)


@pytest.mark.skipif(not os.environ.get("LANDBOT_SMALL_DISK"), reason="needs a small file system of its own")
@pytest.mark.parametrize("free_kb", [0, 8, 16, 32, 48, 64, 100, 200, 400])
@pytest.mark.parametrize("gate", ["true", "head -c 300000 /dev/zero > out.tmp"])
def test_full_disk_rejects_nothing_and_the_next_run_lands(tmp_path, monkeypatch, free_kb, gate):
    disk = os.environ["LANDBOT_SMALL_DISK"]
    r = os.path.join(disk, "repo-%d-%d" % (free_kb, len(gate)))
    os.mkdir(r)
    git(r, "init", "-q", "-b", "main")
    set_gate(r, gate)
    for n in ("a", "b", "c"):
        add_branch(r, n, n * 9000)
    os.mkdir(os.path.join(disk, "tmp"))
    monkeypatch.setenv("TMPDIR", os.path.join(disk, "tmp"))
    monkeypatch.setattr(landbot.tempfile, "tempdir", None)
    ballast = os.path.join(disk, "ballast")
    free = shutil.disk_usage(disk).free
    with open(ballast, "wb") as f:
        f.write(b"x" * (free - free_kb * 1024))
    full = landbot.main(["run", "--repo", r])
    landed = landbot.branches(r, "landed")
    assert landbot.branches(r, "rejected") == [] and full == (0 if len(landed) == 3 else landbot.EXIT_UNJUDGED)
    os.unlink(ballast)
    assert landbot.main(["run", "--repo", r]) == 0
    assert sorted(landbot.branches(r, "landed")) == ["a", "b", "c"]
    assert git(r, "status", "--porcelain") == "" and os.listdir(os.path.join(disk, "tmp")) == []
    shutil.rmtree(os.path.join(disk, "tmp"))
    shutil.rmtree(r)


def test_another_working_copy_that_took_our_name_in_git_is_not_landed(repo, tmp_path):
    """git tidies its list of worktrees in the background. A moment late, it removes the entry of a copy that is in use, and the next copy gets its name."""
    add_branch(repo, "a")
    git(repo, "checkout", "-q", "-b", "draft", "main")
    git(repo, "commit", "-q", "--allow-empty", "-m", "nobody judged this")
    git(repo, "checkout", "-q", "main")
    before = git(repo, "rev-parse", "main")
    set_gate(repo, 'rm -r $(git rev-parse --absolute-git-dir) && git -C %s worktree add -q --detach %s draft' % (repo, tmp_path / "wt"))
    assert landbot.main(["run", "--repo", repo]) == landbot.EXIT_UNJUDGED
    assert git(repo, "log", "--format=%s", "main").count("nobody judged this") == 0
    assert git(repo, "merge-base", "main", before.strip()) == before and landbot.branches(repo, "ready") == ["a"]


def test_a_worktree_of_yours_on_a_disk_that_is_away_is_not_forgotten(repo, tmp_path):
    git(repo, "worktree", "add", "-q", "--detach", str(tmp_path / "mine"), "main")
    os.rename(tmp_path / "mine", tmp_path / "away")
    add_branch(repo, "a")
    assert landbot.main(["run", "--repo", repo]) == 0
    os.rename(tmp_path / "away", tmp_path / "mine")
    assert git(tmp_path / "mine", "status", "--porcelain") == ""


def test_the_entry_of_a_killed_run_goes_also_when_its_folder_is_gone(repo, tmp_path):
    git(repo, "worktree", "add", "-q", "--detach", str(tmp_path / "landbot-x" / "wt"), "main")
    subprocess.run(["rm", "-r", str(tmp_path / "landbot-x")], check=True)
    assert landbot.main(["run", "--repo", repo]) == 0
    assert git(repo, "worktree", "list").count("\n") == 1
