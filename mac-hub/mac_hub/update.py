"""The hub updates itself: one pinned-sha deploy that tests before it switches, and a poller that restarts on new code.

  python3 -m mac_hub.update --sha <40 hex>     fetch, check out in a staging worktree, run the tests, switch, restart
  python3 -m mac_hub.update --status           print deploy.json (what is deployed, confirmed or not, last error)
  bash mac-hub/update.sh <sha>                 the same command, what Hermes runs (it can run git and kill, not launchctl)

`deploy` (all steps through the injected `run`, so tests never run git or kill):
  1. the sha must be 40 lowercase hex, not in deploy.json "failed", and an ancestor of origin/master after a fetch;
  2. it is checked out in the staging worktree <state_dir>/staging (never in the live checkout), where the whole test
     suite runs (600 s) plus `import mac_hub.loop, mac_hub.bridge_tools`;
  3. only when both pass: deploy.json is written and the live checkout is switched (`checkout --detach <sha>`);
  4. the bridge process ends (`pgrep -f hermes/bridge/server.py`, SIGTERM; launchd KeepAlive restarts it) only when
     `git diff --name-only <previous> <sha> -- mac-hub/mac_hub mac-hub/bridge` is not empty. No hot reload (Ruling 5).
  The poller is never killed by a deploy: its own on_tick sees the code fingerprint change and ends itself (SIGTERM to
  its own pid; loop.py's handler finishes the tick and returns; launchd restarts it on the new code).

Only the live poller: on_start and on_tick do nothing unless cfg["update_live"] is true, which only loop.main() (the
launchd poller) sets. A test that calls loop.tick or registry.on_tick in a dev checkout therefore never writes
~/.mac-hub, checks out the DEPLOY sha, or SIGTERMs itself. A flag in cfg, not an environment variable: the detached
deploy inherits the poller's environment and runs the suite in staging, where an env var would turn the updater on again.
Safety net: on_start counts starts of an unconfirmed deploy; the 4th start without a confirmed tick checks the
previous sha out again, adds the failed one to deploy.json "failed" (never deployed again, not even by the pointer) and
returns "exit" so launchd starts the old code. A tick confirms the deploy when the tick before it left no poller error.
Pointer: every 10 minutes the poller reads `origin/master:mac-hub/DEPLOY` (first 40-hex token on a line that is not
a comment) and, when it differs from HEAD, spawns a detached `python3 -m mac_hub.update --sha <it>`.
Records: docs/decisions/2026-11-10-mac-hub-deploys-from-a-pointer.md, ...-bridge-restart-by-kill-not-hot-reload.md.
"""
import argparse
import hashlib
import json
import os
import re
import signal
import subprocess
import sys

from . import cli

DEFAULT_STATE_DIR = os.environ.get("MAC_HUB_STATE_DIR") or os.path.expanduser("~/.mac-hub")
BRANCH = "origin/master"
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
TEST_TIMEOUT = 600
LOCK_STALE_SECONDS = 25 * 60
POINTER_EVERY = 600
LIVE_KEY = "update_live"   # set in cfg by loop.main() only
MAX_STARTS = 3
BRIDGE_MATCH = "hermes/bridge/server.py"
CODE_PATHS = ("mac-hub/mac_hub", "mac-hub/bridge")

_S = {}   # per-process state of the poller: start fingerprint, ticks seen, last pointer check


def _reset():
    _S.clear()


def run_cmd(argv, timeout=60, cwd=None):
    """(returncode, stdout, stderr); 127 when the program is missing, 124 on timeout; never raises."""
    env = dict(os.environ)
    env["PATH"] = os.pathsep.join([p for p in env.get("PATH", "").split(os.pathsep) if p]
                                  + [d for d in (os.path.expanduser(x) for x in cli.TOOL_PATH_DIRS)])
    env.setdefault("SSL_CERT_FILE", "/etc/ssl/cert.pem")
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False, env=env, cwd=cwd)
    except FileNotFoundError as e:
        return 127, "", str(e)
    except subprocess.TimeoutExpired:
        return 124, "", "timed out after %ss" % timeout
    return p.returncode, p.stdout, p.stderr


def spawn_detached(argv, cwd):
    """Start `argv` without waiting; its output goes to <state>/logs/update.log."""
    logs = os.path.join(DEFAULT_STATE_DIR, "logs")
    os.makedirs(logs, exist_ok=True)
    with open(os.path.join(logs, "update.log"), "ab") as log:
        subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                         start_new_session=True)


# --- paths and files ---

def _root():
    """The mac-hub folder of the live checkout."""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _repo_of(root):
    return os.path.dirname(root)


def _paths(cfg):
    root = os.path.expanduser(cfg.get("update_root") or _root())
    repo = os.path.expanduser(cfg.get("update_repo") or _repo_of(root))
    state = os.path.expanduser(cfg.get("update_state_dir") or DEFAULT_STATE_DIR)
    return root, repo, state


def code_fingerprint(root):
    """sha1 over the sorted (relpath, size, mtime_ns) of mac_hub/**/*.py and bridge/*.py under `root` (mac-hub/)."""
    rows = []
    for sub, deep in (("mac_hub", True), ("bridge", False)):
        base = os.path.join(root, sub)
        for dirpath, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d != "__pycache__"] if deep else []
            for f in files:
                if f.endswith(".py"):
                    p = os.path.join(dirpath, f)
                    try:
                        st = os.stat(p)
                    except OSError:
                        continue
                    rows.append((os.path.relpath(p, root), st.st_size, st.st_mtime_ns))
    return hashlib.sha1(json.dumps(sorted(rows)).encode("utf-8")).hexdigest()


def load_state(state_dir):
    """deploy.json as a dict with every key present, or None when there is none (or it is unreadable)."""
    try:
        with open(os.path.join(state_dir, "deploy.json")) as f:
            s = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(s, dict):
        return None
    for k, v in (("current", None), ("previous", None), ("at", None), ("confirmed", True), ("starts", 0),
                 ("failed", []), ("refused", {}), ("last_error", None)):
        s.setdefault(k, v)
    return s


def save_state(state_dir, s):
    os.makedirs(state_dir, exist_ok=True)
    path = os.path.join(state_dir, "deploy.json")
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(s, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


def _blank():
    return {"current": None, "previous": None, "at": None, "confirmed": True, "starts": 0, "failed": [],
            "refused": {}, "last_error": None}


def _note_error(state_dir, message, now, sha=None, refused=False):
    s = load_state(state_dir) or _blank()
    s["last_error"] = message[:300]
    s["last_error_at"] = now
    if refused and sha:
        s["refused"][sha] = message[:200]
    save_state(state_dir, s)


def _tail(err, out):
    return ((err or "").strip() or (out or "").strip())[-300:] or "failed"


# --- the deploy lock ---

def _take_lock(state_dir, now):
    os.makedirs(state_dir, exist_ok=True)
    path = os.path.join(state_dir, "deploy.lock")
    for _ in range(2):
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            try:
                with open(path) as f:
                    at = json.load(f).get("at", 0)
            except (OSError, ValueError, AttributeError):
                at = 0
            if now - at <= LOCK_STALE_SECONDS:
                return False
            try:
                os.remove(path)
            except OSError:
                return False
            continue
        with os.fdopen(fd, "w") as f:
            json.dump({"pid": os.getpid(), "at": now}, f)
        return True
    return False


def _drop_lock(state_dir):
    try:
        os.remove(os.path.join(state_dir, "deploy.lock"))
    except OSError:
        pass


# --- deploy ---

def _refuse(state_dir, sha, message, now, stage="refused", record=True, refused=False):
    if record:
        _note_error(state_dir, message, now, sha, refused=refused)
    return {"ok": False, "stage": stage, "sha": sha, "previous": None, "bridge_restarted": False, "error": message}


def deploy(repo, sha, state_dir, now, run=run_cmd, kill=os.kill, py=None):
    """See the module text. Returns {"ok", "stage": "refused"|"tests"|"switched", "sha", "previous", "bridge_restarted",
    "error"?}. Never raises for an expected failure."""
    py = py or sys.executable
    if not isinstance(sha, str) or not SHA_RE.match(sha):
        return _refuse(state_dir, sha, "sha must be 40 lowercase hex characters", now, record=False)
    state = load_state(state_dir) or _blank()
    if sha in state["failed"]:
        return _refuse(state_dir, sha, "this sha failed before (rolled back) and is never deployed again", now)
    if not _take_lock(state_dir, now):
        return _refuse(state_dir, sha, "another deploy is running", now, record=False)
    try:
        return _deploy_locked(repo, sha, state_dir, now, run, kill, py)
    finally:
        _drop_lock(state_dir)


def _deploy_locked(repo, sha, state_dir, now, run, kill, py):
    g = ["git", "-C", repo]
    rc, out, err = run(g + ["fetch", "origin"], timeout=120)
    if rc != 0:
        return _refuse(state_dir, sha, "fetch failed: " + _tail(err, out), now)
    rc, out, err = run(g + ["merge-base", "--is-ancestor", sha, BRANCH], timeout=30)
    if rc != 0:
        return _refuse(state_dir, sha, "sha is not on " + BRANCH, now)
    rc, out, err = run(g + ["rev-parse", "HEAD"], timeout=30)
    previous = out.strip() if rc == 0 and SHA_RE.match(out.strip()) else None
    if previous is None:
        return _refuse(state_dir, sha, "cannot read the live HEAD: " + _tail(err, out), now)
    staging = os.path.join(state_dir, "staging")
    if os.path.exists(os.path.join(staging, ".git")):
        rc, out, err = run(["git", "-C", staging, "checkout", "--detach", "-f", sha], timeout=120)
    else:
        run(g + ["worktree", "prune"], timeout=30)
        rc, out, err = run(g + ["worktree", "add", "--detach", "--force", staging, sha], timeout=120)
    if rc != 0:
        return _refuse(state_dir, sha, "staging checkout failed: " + _tail(err, out), now, stage="tests", refused=True)
    work = os.path.join(staging, "mac-hub")
    rc, out, err = run([py, "-W", "error::ResourceWarning", "-m", "unittest", "discover", "-s", "tests"],
                       timeout=TEST_TIMEOUT, cwd=work)
    if rc != 0:
        return _refuse(state_dir, sha, "tests failed: " + _tail(err, out), now, stage="tests", refused=True)
    rc, out, err = run([py, "-c", "import mac_hub.loop, mac_hub.bridge_tools"], timeout=60, cwd=work)
    if rc != 0:
        return _refuse(state_dir, sha, "import check failed: " + _tail(err, out), now, stage="tests", refused=True)
    rc, diff, _ = run(g + ["diff", "--name-only", previous, sha, "--"] + list(CODE_PATHS), timeout=60)
    bridge_changed = rc != 0 or bool(diff.strip())   # when the diff cannot be read, restart: a stale bridge is worse
    old_state = load_state(state_dir)
    new_state = dict(old_state or _blank(), current=sha, previous=previous, at=now, confirmed=False, starts=0,
                     last_error=None)
    new_state["refused"] = {k: v for k, v in new_state["refused"].items() if k != sha}
    save_state(state_dir, new_state)
    rc, out, err = run(g + ["checkout", "--detach", sha], timeout=120)
    if rc != 0:
        if old_state is None:
            try:
                os.remove(os.path.join(state_dir, "deploy.json"))
            except OSError:
                pass
        else:
            save_state(state_dir, old_state)
        return _refuse(state_dir, sha, "switch failed: " + _tail(err, out), now, stage="tests", refused=True)
    restarted = False
    if bridge_changed:
        restarted = _end_bridge(run, kill)
    return {"ok": True, "stage": "switched", "sha": sha, "previous": previous, "bridge_restarted": restarted}


def _end_bridge(run, kill):
    rc, out, _ = run(["pgrep", "-f", BRIDGE_MATCH], timeout=15)
    if rc != 0:
        return False
    done = False
    for line in out.split():
        if line.isdigit() and int(line) != os.getpid():
            try:
                kill(int(line), signal.SIGTERM)
                done = True
            except OSError:
                pass
    return done


# --- the pointer ---

def read_pointer(text):
    """The first 40-hex token on a line of the DEPLOY file that is not a comment, else None."""
    for line in (text or "").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and SHA_RE.match(line.split()[0]):
            return line.split()[0]
    return None


def check_pointer(repo, state_dir, now, run=run_cmd, spawn=spawn_detached, py=None):
    """{"action": "none"|"deploy", ...}. Spawns a detached deploy when the pointer names a new, allowed sha."""
    py = py or sys.executable
    g = ["git", "-C", repo]
    rc, out, err = run(g + ["fetch", "origin"], timeout=60)
    if rc != 0:
        _note_error(state_dir, "pointer fetch failed: " + _tail(err, out), now)
        return {"action": "none", "error": "fetch"}
    rc, out, err = run(g + ["show", "%s:mac-hub/DEPLOY" % BRANCH], timeout=30)
    sha = read_pointer(out) if rc == 0 else None
    if sha is None:
        return {"action": "none"}
    rc, head, _ = run(g + ["rev-parse", "HEAD"], timeout=30)
    state = load_state(state_dir) or _blank()
    if sha == head.strip() or sha in state["failed"] or sha in state["refused"]:
        return {"action": "none"}
    spawn([py, "-m", "mac_hub.update", "--sha", sha, "--repo", repo, "--state-dir", state_dir], os.path.join(repo, "mac-hub"))
    return {"action": "deploy", "sha": sha}


# --- registry hooks ---

def is_live(cfg):
    """True only inside the launchd poller (loop.main sets cfg[LIVE_KEY]); tests and other callers get False."""
    return cfg.get(LIVE_KEY) is True


def on_start(cfg, run=run_cmd, py=None):
    """Remember the code fingerprint; count a start of an unconfirmed deploy; the 4th unconfirmed start rolls back.
    A no-op outside the live poller."""
    if not is_live(cfg):
        return None
    root, repo, state_dir = _paths(cfg)
    _S.update(start_fp=code_fingerprint(root), ticks=0, last_check=None)
    s = load_state(state_dir)
    if s is None or s["confirmed"]:
        if s is not None:
            s["starts"] += 1
            save_state(state_dir, s)
        return None
    s["starts"] += 1
    if s["starts"] > MAX_STARTS and s["previous"]:
        rc, out, err = run(["git", "-C", repo, "checkout", "--detach", s["previous"]], timeout=120)
        if rc != 0:
            s["last_error"] = ("rollback checkout failed: " + _tail(err, out))[:300]
            save_state(state_dir, s)
            return None
        s["failed"] = list(s["failed"]) + [s["current"]]
        s["current"], s["previous"], s["confirmed"], s["starts"] = s["previous"], None, True, 0
        s["last_error"] = "rolled back: the new code never confirmed a tick"
        save_state(state_dir, s)
        return "exit"
    save_state(state_dir, s)
    return None


def _poller_errors(store):
    return [k for k, v in store.health(0)["sources"].items()
            if (k.startswith("poller:") or k.startswith("module:")) and v.get("last_error")]


def on_tick(store, cfg, secrets, now, run=run_cmd, kill=os.kill, spawn=spawn_detached, py=None):
    """Exit on new code, confirm a deploy, check the pointer every 10 minutes. A no-op outside the live poller."""
    if not is_live(cfg):
        return None
    root, repo, state_dir = _paths(cfg)
    fp = code_fingerprint(root)
    if "start_fp" not in _S:
        _S.update(start_fp=fp, ticks=0, last_check=None)
    if fp != _S["start_fp"]:   # new code on disk: end ourselves; launchd restarts us on it
        kill(os.getpid(), signal.SIGTERM)
        return {"exit": "code changed"}
    _S["ticks"] += 1
    s = load_state(state_dir)
    if s is not None and not s["confirmed"] and _S["ticks"] >= 2 and not _poller_errors(store):
        s["confirmed"], s["starts"] = True, 0   # the tick before this one left no poller error
        save_state(state_dir, s)
    result = None
    if _S["last_check"] is None or now - _S["last_check"] >= POINTER_EVERY:
        _S["last_check"] = now
        r = check_pointer(repo, state_dir, now, run=run, spawn=spawn, py=py)
        if r.get("action") == "deploy":
            result = {"pointer": r}
    return result


def health(store, now, state_dir=None):
    s = load_state(state_dir or DEFAULT_STATE_DIR) or {}
    return {"sha": s.get("current"), "confirmed": s.get("confirmed") if s else None,
            "last_deploy_at": s.get("at"), "last_error": s.get("last_error")}


# --- CLI ---

def main(argv=None):
    ap = argparse.ArgumentParser(prog="mac_hub.update")
    ap.add_argument("--sha")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--repo")
    ap.add_argument("--state-dir")
    a = ap.parse_args(argv)
    state_dir = os.path.expanduser(a.state_dir or DEFAULT_STATE_DIR)
    if a.status or not a.sha:
        print(json.dumps(load_state(state_dir) or {"current": None}, indent=1, sort_keys=True))
        return 0
    import time
    repo = os.path.expanduser(a.repo or _repo_of(_root()))
    result = deploy(repo, a.sha, state_dir, int(time.time()))
    print(json.dumps(result, indent=1, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
