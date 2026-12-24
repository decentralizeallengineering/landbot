"""landbot: a local merge queue for branches written by AI agents.

Agents push branches named ready/<name>. `landbot run` merges them onto main
in a temporary worktree, runs the gate command once on the batch, and lands
the batch if green. If red it bisects to find the bad refs and rejects them.
"""
import argparse
import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time

DEFAULTS = {"gate": "pytest -q", "main": "main", "batch_size": 8, "timeout": 600}
IDENT = ["-c", "user.name=landbot", "-c", "user.email=landbot@example.invalid"]
EXIT_PAUSED, EXIT_LOCKED, EXIT_UNJUDGED = 3, 4, 5


class Locked(Exception):
    pass


def git(*args, cwd, check=True):
    # git's own clean-up in the background can remove the entry of a worktree that is in use
    p = subprocess.run(["git", "-c", "maintenance.auto=false", *args], cwd=cwd, capture_output=True, text=True, check=False)
    if check and p.returncode:
        raise RuntimeError("git %s failed: %s" % (" ".join(args), p.stderr.strip()))
    return p


def repo_root(path):
    return git("rev-parse", "--show-toplevel", cwd=path).stdout.strip()


def load_config(root):
    """Read flat key = value pairs from landbot.toml, falling back to defaults."""
    cfg = dict(DEFAULTS)
    path = os.path.join(root, "landbot.toml")
    if not os.path.exists(path):
        return cfg
    try:
        import tomllib  # Python 3.11+
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except ImportError:  # Python 3.10: minimal parser for flat string/int keys
        data = {}
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.split("#", 1)[0].strip() if '"' not in line else line.strip()
                if "=" in line and not line.startswith("["):
                    k, v = (s.strip() for s in line.split("=", 1))
                    data[k] = v[1:-1] if v[:1] in "\"'" else int(v)
    cfg.update({k: data[k] for k in DEFAULTS if k in data})
    return cfg


def branches(root, prefix):
    """Branch names under prefix, oldest commit first."""
    out = git("for-each-ref", "--sort=committerdate", "--format=%(refname:short)",
              "refs/heads/" + prefix + "/", cwd=root).stdout
    return [b[len(prefix) + 1:] for b in out.split() if b]


class Lock:
    """An flock on a file in the git dir. The kernel lets go of it when its process ends, however it ends.

    The file holds the process number while a run is on, so a number without a lock tells of a killed run.
    """

    def __init__(self, root):
        self.path = os.path.join(git("rev-parse", "--absolute-git-dir", cwd=root).stdout.strip(), "landbot.lock")

    def _take(self, how):
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, how | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return None
        return fd

    def state(self):
        """"running", "killed" or "idle"."""
        fd = self._take(fcntl.LOCK_SH)
        if fd is None:
            return "running"
        try:
            return "killed" if os.read(fd, 20).strip() else "idle"
        finally:
            os.close(fd)

    def __enter__(self):
        for _ in range(5):  # `landbot status` looks at the lock for a moment
            self.fd = self._take(fcntl.LOCK_EX)
            if self.fd is not None:
                break
            time.sleep(0.1)
        else:
            raise Locked(self.path)
        os.ftruncate(self.fd, 0)
        try:
            os.write(self.fd, b"%d" % os.getpid())
        except OSError:  # a full disk: the lock holds without the number
            pass
        return self

    def __exit__(self, *exc):
        os.ftruncate(self.fd, 0)
        os.close(self.fd)


def run_gate(cmd, cwd, timeout):
    """Run the gate command; returns (exit code, combined output). A timeout is code 1."""
    p = subprocess.Popen(cmd, shell=True, cwd=cwd, text=True, start_new_session=True,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        with open(os.path.join(os.path.dirname(cwd), "gate.pid"), "w") as f:
            f.write(str(p.pid))
        out, _ = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, signal.SIGKILL)
        out = (p.communicate()[0] or "") + "\nlandbot: gate timed out after %ss\n" % timeout
        return 1, out
    except BaseException:  # landbot itself is being stopped
        os.killpg(p.pid, signal.SIGKILL)
        raise
    return p.returncode, out


class CannotJudge(Exception):
    """Something other than the branch is in the way, so the branch is neither landed nor rejected."""


def need_room(*folders):
    """Raise when a folder has no room for 1 MB: then a red gate may be the disk and not the branch."""
    for folder in folders:
        try:
            with tempfile.TemporaryFile(dir=folder) as f:
                f.write(b"x" * 2**20)
                f.flush()
        except OSError as e:
            raise CannotJudge("no room in %s: %s" % (folder, e))


def write_whole(path, text):
    """Write a file so that it is there whole or not at all."""
    new = path + ".new"
    try:
        with open(new, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(new, path)
    finally:
        if os.path.exists(new):
            os.unlink(new)


def restore(root, old, new, saved):
    """Bring the files that differ between two commits to the new one, whatever state a cut left them in.

    Files that are neither old, new nor the beginning of new are somebody's work: they are copied to `saved` first.
    """
    names = [n for n in git("diff", "--no-renames", "--name-only", "-z", old, new, cwd=root).stdout.split("\0") if n]
    if not set(names) & set(git("diff", "--no-renames", "--cached", "--name-only", "-z", new, cwd=root).stdout.split("\0")):
        return  # git had finished: it moves the index last
    for n in names:
        path = os.path.join(root, n)
        if not os.path.isfile(path) or os.path.islink(path):
            continue
        with open(path, "rb") as f:
            have = f.read()
        blobs = [subprocess.run(["git", "cat-file", "--filters", "%s:%s" % (c, n)], cwd=root, capture_output=True).stdout
                 for c in (old, new)]
        if have != blobs[0] and not blobs[1].startswith(have):
            copy = os.path.join(saved, n)
            os.makedirs(os.path.dirname(copy), exist_ok=True)
            shutil.copy2(path, copy)
            print("kept a copy of %s in %s" % (n, copy))
    p = subprocess.run(["git", "restore", "--source=" + new, "--staged", "--worktree",
                        "--pathspec-from-file=-", "--pathspec-file-nul"], cwd=root, text=True, capture_output=True,
                       input="\0".join(":(literal)" + n for n in names))
    if p.returncode:
        raise RuntimeError("git restore failed: " + p.stderr.strip())


def clean_up(root):
    """Remove what a killed run left: its gate process, worktree and folder. Call it only with the lock held."""
    for line in git("worktree", "list", "--porcelain", cwd=root).stdout.splitlines():
        wt = line[len("worktree "):]
        tmp = os.path.dirname(wt)
        if not line.startswith("worktree ") or os.path.basename(wt) not in ("wt", os.path.basename(tmp)) \
                or not os.path.basename(tmp).startswith("landbot-"):
            continue
        try:
            with open(os.path.join(tmp, "gate.pid")) as f:
                pid = int(f.read())
            if os.readlink("/proc/%d/cwd" % pid) == os.path.realpath(wt):  # still ours, not a reused number
                os.killpg(pid, signal.SIGKILL)
        except (OSError, ValueError):
            pass
        git("worktree", "remove", "--force", wt, cwd=root, check=False)
        shutil.rmtree(tmp, ignore_errors=True)
        print("cleaned up after a killed run: %s" % tmp)


class Queue:
    def __init__(self, root, cfg):
        self.root, self.cfg = root, cfg
        self.main = "refs/heads/" + cfg["main"]
        self.green = False   # the gate passed at least once in this run, so it can run here
        self.suspects = []   # (name, gate output)
        self.unjudged = []   # (name, reason)
        self.journal = os.path.join(
            git("rev-parse", "--absolute-git-dir", cwd=root).stdout.strip(), "landbot.landing")

    def main_tip(self):
        return git("rev-parse", self.main, cwd=self.root).stdout.strip()

    def try_batch(self, names):
        """Merge names onto main in a temp worktree and gate it.

        Returns (status, tip, culprit, output); status is "green", "red", "conflict" or "unjudged".
        """
        tmp = tempfile.mkdtemp(prefix="landbot-")
        wt = os.path.join(tmp, os.path.basename(tmp))  # git lists it by this name; one used twice could show us the commit of another copy
        try:
            git("worktree", "add", "--detach", wt, self.main, cwd=self.root)
            for n in names:
                m = git(*IDENT, "merge", "--no-edit", "refs/heads/ready/" + n, cwd=wt, check=False)
                if m.returncode:
                    alien = git("merge-base", self.main, "refs/heads/ready/" + n, cwd=self.root, check=False).returncode == 1
                    unmerged = git("ls-files", "-u", cwd=wt, check=False).stdout
                    return "conflict" if unmerged or alien else "unjudged", None, n, m.stdout + m.stderr
            code, out = run_gate(self.cfg["gate"], wt, self.cfg["timeout"])
            tip = git("rev-parse", "HEAD", cwd=wt).stdout.strip()
            if code:
                need_room(tmp, os.path.dirname(self.journal))
            return ("red" if code else "green"), tip, None, out
        finally:
            git("worktree", "remove", "--force", wt, cwd=self.root, check=False)
            shutil.rmtree(tmp, ignore_errors=True)

    def land(self, names, tip):
        old = self.main_tip()
        head = git("symbolic-ref", "-q", "HEAD", cwd=self.root, check=False).stdout.strip()
        files = head == self.main  # main is checked out: bring its files along
        if files:
            dry = git("read-tree", "-n", "-m", "-u", old, tip, cwd=self.root, check=False)
            if dry.returncode:
                raise CannotJudge("your own changes in %s are in the way:\n%s" % (self.root, dry.stderr.strip()))
        write_whole(self.journal, json.dumps({"old": old, "new": tip, "files": files, "names": names}))
        git("update-ref", self.main, tip, old, cwd=self.root)
        if files:
            git("read-tree", "-m", "-u", old, tip, cwd=self.root)
        self.finish(names)

    def finish(self, names):
        for n in names:
            if n in branches(self.root, "ready"):
                print("landed   %s" % n + self.rename(n, "landed"))
        os.unlink(self.journal)

    def recover(self):
        """Finish a landing that was cut. A killed git can still leave a lock just after we looked, so try again then."""
        for last in (False, False, True):
            self.clear_locks()
            try:
                return self.finish_cut()
            except RuntimeError as e:
                if last or ".lock" not in str(e):
                    raise

    def clear_locks(self):
        """Remove lock files a killed git left on what landbot writes. A git at work holds them only for a moment."""
        top = os.path.dirname(self.journal)
        heads = os.path.join(top, "refs", "heads")
        locks = [os.path.join(top, self.main + ".lock"), os.path.join(top, "packed-refs.lock")]
        if os.path.exists(self.journal):
            locks += [os.path.join(top, "index.lock"), os.path.join(top, "HEAD.lock")]
        for prefix in ("ready", "landed", "rejected"):
            for folder, _, files in os.walk(os.path.join(heads, prefix)):
                locks += [os.path.join(folder, f) for f in files if f.endswith(".lock")]

        def mark(path):
            try:
                return os.stat(path).st_mtime_ns, os.stat(path).st_ino
            except FileNotFoundError:
                return None
        seen = {path: mark(path) for path in locks if mark(path)}
        if seen:
            time.sleep(2)
        for path, was in seen.items():
            if mark(path) == was:
                os.unlink(path)

    def finish_cut(self):
        """The journal says from where to where the landing went."""
        try:
            with open(self.journal) as f:
                cut = json.load(f)
        except FileNotFoundError:
            return
        moved = git("merge-base", "--is-ancestor", cut["new"], self.main, cwd=self.root, check=False).returncode == 0
        if not moved:  # cut before main moved: nothing has happened
            return os.unlink(self.journal)
        head = git("symbolic-ref", "-q", "HEAD", cwd=self.root, check=False).stdout.strip()
        if cut["files"] and head == self.main:
            restore(self.root, cut["old"], cut["new"], os.path.join(os.path.dirname(self.journal), "landbot-saved"))
        print("finished a landing that was cut")
        self.finish(cut["names"])

    def rename(self, name, prefix):
        """Move ready/<name> to <prefix>/<name>, with a number when that is taken. Returns " as NEW" if so."""
        taken, new, i = branches(self.root, prefix), name, 1
        while any(t == new or t.startswith(new + "/") or new.startswith(t + "/") for t in taken):
            i += 1
            new = "%s-%d" % (name.replace("/", "-"), i)
        if prefix == "rejected":
            log = os.path.join(self.root, "rejects", new + ".log")
            os.makedirs(os.path.dirname(log), exist_ok=True)
            commit = git("rev-parse", "refs/heads/ready/" + name, cwd=self.root).stdout
            write_whole(log, "commit " + commit + self.log)
        git("branch", "-m", "ready/" + name, prefix + "/" + new, cwd=self.root)
        self.renamed = new
        return "" if new == name else " as " + new

    def reject(self, name, log):
        self.log = log
        other = self.rename(name, "rejected")
        print("rejected %s%s (log: rejects/%s.log)" % (name, other, self.renamed))

    def solve(self, names):
        """Land the batch if green, otherwise halve it and recurse."""
        if not names:
            return
        status, tip, culprit, out = self.try_batch(names)
        if status == "green":
            self.green = True
            return self.land(names, tip)
        if status == "conflict":
            self.reject(culprit, out)
        elif status == "unjudged":
            self.unjudged.append((culprit, out))
        elif len(names) == 1:
            self.suspects.append((names[0], out))
            return
        else:
            mid = len(names) // 2
            self.solve(names[:mid])  # lands what it can, so the right half gates on the new main
            return self.solve(names[mid:])
        self.solve([n for n in names if n != culprit])

    def run(self, names):
        """Judge the batch. A branch is rejected only when the gate is known to pass without it."""
        self.solve(names)
        if self.suspects and not self.green:
            status, _, _, out = self.try_batch([])
            if status != "green":
                raise CannotJudge("%s\nmain itself does not pass the gate: %s" % (out.strip(), self.cfg["gate"]))
        for name, out in self.suspects:
            self.reject(name, out)
        if self.unjudged:
            raise CannotJudge("\n".join("%s: %s" % (n, out.strip()) for n, out in self.unjudged))


def cmd_run(root):
    if os.path.exists(os.path.join(root, ".pause")):
        print("paused: remove .pause to resume")
        return EXIT_PAUSED
    try:
        with Lock(root):
            clean_up(root)
            cfg = load_config(root)
            queue = Queue(root, cfg)
            queue.recover()
            batch = branches(root, "ready")[: int(cfg["batch_size"])]
            if not batch:
                print("queue empty")
                return 0
            queue.run(batch)
    except Locked:
        print("another landbot run holds the lock")
        return EXIT_LOCKED
    except (CannotJudge, RuntimeError, OSError) as e:
        print("%s\nlandbot stopped; what is still in ready/ was not judged" % e, file=sys.stderr)
        return EXIT_UNJUDGED
    return 0


def cmd_status(root):
    cfg = load_config(root)
    paused = os.path.exists(os.path.join(root, ".pause"))
    print("main: %s   gate: %s   batch_size: %s   timeout: %ss" %
          (cfg["main"], cfg["gate"], cfg["batch_size"], cfg["timeout"]))
    state = Lock(root).state()
    print("state: %s%s%s" % ("running" if state == "running" else "idle", ", paused" if paused else "",
                             ", the last run was killed" if state == "killed" else ""))
    for prefix in ("ready", "landed", "rejected"):
        names = branches(root, prefix)
        print("%s (%d)" % (prefix, len(names)))
        for n in names:
            print("  " + n)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="landbot", description="Local merge queue for ready/* branches.")
    ap.add_argument("command", choices=["run", "status"])
    ap.add_argument("--repo", default=".", help="path to the git repo (default: current directory)")
    args = ap.parse_args(argv)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # so that a stopped run cleans up
    root = repo_root(args.repo)
    return {"run": cmd_run, "status": cmd_status}[args.command](root)


if __name__ == "__main__":
    sys.exit(main())
