"""Run an external CLI (gws, himalaya) for the pollers. Pollers take `run(argv) -> (rc, stdout, stderr)` so tests can
inject canned output."""
import json
import os
import subprocess

TOOL_PATH_DIRS = ("~/.local/bin", "/opt/homebrew/bin", "/usr/local/bin")   # as hermes adapters.py; launchd PATH is bare
TIMEOUT = 60


def subprocess_run(argv, timeout=TIMEOUT):
    """(returncode, stdout, stderr). 127 when the tool is missing, 124 on timeout; never raises."""
    env = dict(os.environ)
    have = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    have += [d for d in (os.path.expanduser(x) for x in TOOL_PATH_DIRS) if d not in have]
    env["PATH"] = os.pathsep.join(have)
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False, env=env)
    except FileNotFoundError as e:
        return 127, "", str(e)
    except subprocess.TimeoutExpired:
        return 124, "", "timed out after %ss" % timeout
    return p.returncode, p.stdout, p.stderr


def parse_json(text):
    """The JSON value in `text`, skipping any banner (e.g. "Using keyring backend: file") before the first { or [."""
    starts = [i for i in (text.find("{"), text.find("[")) if i >= 0]
    if not starts:
        raise ValueError("no JSON in output")
    return json.JSONDecoder().raw_decode(text[min(starts):])[0]
