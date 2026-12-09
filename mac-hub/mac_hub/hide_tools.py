"""Hide unused Hermes tools from the owner's claude.ai connector, without touching Hermes's code.

The hidden list is the key `hidden_hermes_tools` (a list of tool names) in ~/.mac-hub/config.json. bridge_tools.register
installs `make_middleware()` on the Hermes FastMCP server. Every other Hermes tool is registered later in server.py's
build(), so the tools cannot be removed at registration time; the middleware filters them on every request instead:

- tools/list: a hidden tool is left out of the answer;
- tools/call of a hidden tool: "Unknown tool: '<name>'" (FastMCP's own answer for a tool that does not exist), no data.

The list is read again on every request (one small file), so a change needs no bridge restart. A missing file or key
hides nothing. A malformed one (not JSON, not an object, the key not a list of strings, unreadable) hides nothing and
writes one stderr line (again only after it was fixed and broke again); nothing here raises into the server. hub_*
names are never hidden.

CLI (edits the config atomically, keeps its mode, 0600 for a new file):

    python3 -m mac_hub.hide_tools --show
    python3 -m mac_hub.hide_tools --set ask_hermes,hermes_chat     # replaces the whole list
    python3 -m mac_hub.hide_tools --set ""                         # hide nothing

Stdlib only at import time (FastMCP is imported inside make_middleware). Record:
docs/decisions/2026-11-10-hide-unused-hermes-tools.md.
"""
import argparse
import json
import os
import re
import sys
import tempfile

CONFIG_PATH = "~/.mac-hub/config.json"
KEY = "hidden_hermes_tools"
HUB_KEY = "hidden_hub_tools"   # owner 2026-11-16: hub tools no current prompt uses (their definitions cost every run)
NEVER_HIDE = frozenset({"hub_get_batch", "hub_ack_batch", "hub_health", "hub_undo", "hub_read", "hub_search",
                        "hub_list_chats"})   # the listener, the review and the owner's own undo always need these
PROTECTED_PREFIX = "hub_"
NAME = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")

_last_problem = None


def _reset_log_state():
    global _last_problem
    _last_problem = None


def _log_once(problem):
    global _last_problem
    if problem != _last_problem:
        _last_problem = problem
        try:   # logging must never raise (stderr may be closed or broken)
            print("mac-hub tools: %s not applied, nothing hidden (%s)" % (KEY, problem), file=sys.stderr, flush=True)
        except Exception:
            pass


def _read_config(path):
    """The config file as a dict ({} when it does not exist). Raises on anything malformed."""
    try:
        with open(os.path.expanduser(path)) as f:
            text = f.read()
    except FileNotFoundError:
        return {}
    cfg = json.loads(text)
    if not isinstance(cfg, dict):
        raise ValueError("config.json is not a JSON object")
    return cfg


def _names_in(cfg, key=KEY):
    names = cfg.get(key)
    if names is None:
        return []
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise ValueError("%s must be a list of tool names" % key)
    return names


def hidden_names(config_path=CONFIG_PATH):
    """The tool names to hide now (hub_* left out). Never raises: on any problem, hides nothing."""
    global _last_problem
    try:
        cfg = _read_config(config_path)
        names = frozenset(n for n in _names_in(cfg) if not n.startswith(PROTECTED_PREFIX))
        names |= frozenset(n for n in _names_in(cfg, HUB_KEY) if n.startswith(PROTECTED_PREFIX) and n not in NEVER_HIDE)
    except Exception as e:
        _log_once("%s: %s" % (type(e).__name__, str(e)[:200]))
        return frozenset()
    _last_problem = None
    return names


def make_middleware(config_path=CONFIG_PATH):
    """A FastMCP middleware (fastmcp 2.9+ / 4.x hooks on_list_tools, on_call_tool) that hides the configured tools."""
    from fastmcp.exceptions import NotFoundError
    from fastmcp.server.middleware import Middleware

    class HideHermesTools(Middleware):
        async def on_list_tools(self, context, call_next):
            tools = await call_next(context)
            try:
                hidden = hidden_names(config_path)
                if hidden:
                    return [t for t in tools if getattr(t, "name", None) not in hidden]
            except Exception:   # a filter problem never breaks the list
                pass
            return tools

        async def on_call_tool(self, context, call_next):
            try:   # fail open: only a name confirmed hidden is refused; any error here passes the call through
                name = getattr(getattr(context, "message", None), "name", None)
                hidden = isinstance(name, str) and name in hidden_names(config_path)
            except Exception:
                hidden = False
            if hidden:
                raise NotFoundError("Unknown tool: %r" % name)
            return await call_next(context)

    return HideHermesTools()


def install(mcp, config_path=CONFIG_PATH):
    """Add the middleware to `mcp` (FastMCP.add_middleware). Raises when that is not possible."""
    add = getattr(mcp, "add_middleware", None)
    if not callable(add):
        raise RuntimeError("this FastMCP has no add_middleware")
    add(make_middleware(config_path))


def _write_atomic(path, cfg):
    """Temp file in the same folder, fsync, the old file's mode (0600 when new), renamed into place. A symlink is
    followed and stays a symlink."""
    real = os.path.realpath(os.path.expanduser(path))
    folder = os.path.dirname(real)
    if not os.path.isdir(folder):
        os.makedirs(folder, mode=0o700)
    mode = os.stat(real).st_mode & 0o7777 if os.path.exists(real) else 0o600
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".config.json.machub-tmp-")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, real)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _parse_names(value):
    names = []
    for n in (part.strip() for part in value.split(",")):
        if not n:
            continue
        if not NAME.match(n):
            raise ValueError("not a tool name: %r" % n)
        if n.startswith(PROTECTED_PREFIX):
            raise ValueError("%s: the hub_* tools are never hidden" % n)
        if n not in names:
            names.append(n)
    return names


def main(argv=None):
    p = argparse.ArgumentParser(prog="python3 -m mac_hub.hide_tools",
                                description="Show or set the Hermes tools hidden from the claude.ai connector "
                                            "(%s in %s). Read live by the bridge: no restart." % (KEY, CONFIG_PATH))
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--show", action="store_true", help="print the hidden list as JSON")
    g.add_argument("--set", metavar="NAME1,NAME2,...", help="replace the hidden list ('' hides nothing)")
    g.add_argument("--set-hub", metavar="hub_a,hub_b,...", help="replace the hidden hub_* list (%s; never %s)"
                   % (HUB_KEY, ", ".join(sorted(NEVER_HIDE))))
    p.add_argument("--config", default=CONFIG_PATH, help=argparse.SUPPRESS)
    a = p.parse_args(argv)
    try:
        cfg = _read_config(a.config)
        current = _names_in(cfg)
    except Exception as e:
        print("hide_tools: %s is malformed, nothing changed (%s: %s)" % (a.config, type(e).__name__, e),
              file=sys.stderr)
        return 1
    if a.show:
        print(json.dumps({"hermes": current, "hub": _names_in(cfg, HUB_KEY)}) if _names_in(cfg, HUB_KEY) else json.dumps(current))
        return 0
    if a.set_hub is not None:
        names = []
        for n in (part.strip() for part in a.set_hub.split(",")):
            if not n:
                continue
            if not NAME.match(n) or not n.startswith(PROTECTED_PREFIX) or n in NEVER_HIDE:
                print("hide_tools: %r is not a hub tool that may be hidden; nothing changed" % n, file=sys.stderr)
                return 2
            if n not in names:
                names.append(n)
        cfg[HUB_KEY] = names
        _write_atomic(a.config, cfg)
        print(json.dumps(names))
        return 0
    try:
        names = _parse_names(a.set)
    except ValueError as e:
        print("hide_tools: %s; nothing changed" % e, file=sys.stderr)
        return 2
    cfg[KEY] = names
    _write_atomic(a.config, cfg)
    print(json.dumps(names))
    print("hidden %d Hermes tools; the connector's next tools/list uses it (no bridge restart; refresh the connector "
          "in claude.ai or start a new chat)" % len(names))
    return 0


if __name__ == "__main__":
    sys.exit(main())
