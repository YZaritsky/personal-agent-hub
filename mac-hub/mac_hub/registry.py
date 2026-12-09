"""The seam between the hub's core and its optional track modules (notes, topics, actions, ...).

A module is `mac_hub/<name>.py`, listed in MODULES. It may define any of:
  TOOLS: list[dict]          same shape as tools.TOOLS ({"name", "description", "inputSchema", "fn"}), plus "hub_name"
                             (the name on the Hermes connector, must start with "hub_") and optionally "annotations"
  SCHEMA: str                CREATE TABLE IF NOT EXISTS ... (run by Store.__init__)
  on_start(cfg) -> str|None  "exit" stops the loop before its first tick
  on_tick(store, cfg, secrets, now) -> dict|None       once per tick, failures isolated like a poller
  decorate_item(store, item, now) -> dict              adds fields to each get_batch item
  decorate_batch(store, cfg, out, now) -> dict         adds top-level fields to a get_batch answer
  health(store, now) -> dict                           merged into health() under the module's name

A module that is missing, fails to import or defines something malformed is skipped with ONE stderr line per process;
it never stops the hub. Every hook call is wrapped: a module's exception is logged by type only (it could quote data)
and never reaches the core. Record: docs/decisions/2026-11-10-mac-hub-registry-for-parallel-tracks.md.
"""
import importlib
import os
import sys

MODULES = ["notes", "reply", "topics", "actions", "reminders", "push", "grants", "update", "extras", "lookahead",
           "work_calendar", "wa_events", "memory", "polls", "media", "selfcheck", "circle", "birthdays", "problems",
           "prompts", "receipts", "plancheck", "suggest", "people", "automove", "owner_change"]
ONLY_ENV = "MAC_HUB_MODULES"   # tests of the core: "" loads no module, "a,b" loads only those (child processes inherit it)


def _names():
    only = os.environ.get(ONLY_ENV)
    if only is None:
        return MODULES
    return [n for n in only.split(",") if n in MODULES]

_warned = set()


def _warn(key, message):
    """One stderr line per (key) and process; a tick every minute must not repeat it."""
    if key in _warned:
        return
    _warned.add(key)
    print("mac-hub registry: %s" % message, file=sys.stderr, flush=True)


def _import(name):
    return importlib.import_module("%s.%s" % (__package__, name))


def modules():
    """[(name, module)] for each name in MODULES that imports; the others are skipped (one stderr line each)."""
    out = []
    for name in _names():
        try:
            out.append((name, _import(name)))
        except Exception as e:   # not built yet (ModuleNotFoundError) or broken: skipped, never fatal
            _warn("import:" + name, "module %s skipped (%s)" % (name, type(e).__name__))
    return out


def _hook(name, mod, attr, *args):
    """(True, result) from mod.attr(*args) when it exists and works; (False, None) otherwise (logged once)."""
    fn = getattr(mod, attr, None)
    if not callable(fn):
        return False, None
    try:
        return True, fn(*args)
    except Exception as e:
        _warn("%s:%s:%s" % (attr, name, type(e).__name__), "%s.%s failed (%s)" % (name, attr, type(e).__name__))
        return False, None


# --- tools ---

def module_tools():
    """The tools of every module, validated; a tool that is malformed or reuses a name is skipped."""
    from . import tools
    taken = {t["name"] for t in tools.TOOLS}
    hubs = set()
    out = []
    for name, mod in modules():
        for t in getattr(mod, "TOOLS", None) or []:
            ok = (isinstance(t, dict) and callable(t.get("fn")) and isinstance(t.get("name"), str)
                  and isinstance(t.get("description"), str) and isinstance(t.get("inputSchema"), dict)
                  and isinstance(t.get("hub_name"), str) and t["hub_name"].startswith("hub_"))
            if not ok or t["name"] in taken or t["hub_name"] in hubs:
                _warn("tool:%s:%s" % (name, t.get("name") if isinstance(t, dict) else "?"),
                      "tool of module %s skipped (malformed or name already taken)" % name)
                continue
            taken.add(t["name"])
            hubs.add(t["hub_name"])
            out.append(t)
    return out


def all_tools():
    """The seven core tools (unchanged), then the modules' tools."""
    from . import tools
    return list(tools.TOOLS) + module_tools()


# --- storage, lifecycle, items, health ---

def module_schemas():
    """[(module name, SCHEMA text)] for each module that has one."""
    return [(n, m.SCHEMA) for n, m in modules() if isinstance(getattr(m, "SCHEMA", None), str)]


def schemas():
    """The SCHEMA text of each module that has one."""
    return [s for _, s in module_schemas()]


def on_start(cfg):
    """"exit" when any module's on_start(cfg) says so (the loop must stop before its first tick), else None."""
    result = None
    for name, mod in modules():
        _, r = _hook(name, mod, "on_start", cfg)
        if r == "exit":
            result = "exit"
    return result


def on_tick(store, cfg, secrets, now):
    """{module name: result} for each module whose on_tick returned something; {"error": type} when it raised."""
    out = {}
    for name, mod in modules():
        fn = getattr(mod, "on_tick", None)
        if not callable(fn):
            continue
        try:
            r = fn(store, cfg, secrets, now)
        except Exception as e:
            _warn("on_tick:%s:%s" % (name, type(e).__name__), "%s.on_tick failed (%s)" % (name, type(e).__name__))
            r = {"error": type(e).__name__}
        if r is not None:
            out[name] = r
    return out


def decorate_item(store, item, now):
    """`item` with the fields each module's decorate_item adds. A module never overwrites a field the core set."""
    for name, mod in modules():
        ok, extra = _hook(name, mod, "decorate_item", store, dict(item), now)
        if ok and isinstance(extra, dict):
            for k, v in extra.items():
                item.setdefault(k, v)
    return item


def decorate_batch(store, cfg, out, now):
    """`out` (a get_batch answer) with the top-level fields each module's decorate_batch adds. A module never
    overwrites a field the core set."""
    for name, mod in modules():
        ok, extra = _hook(name, mod, "decorate_batch", store, cfg, dict(out), now)
        if ok and isinstance(extra, dict):
            for k, v in extra.items():
                out.setdefault(k, v)
    return out


def health(store, now):
    """{module name: its health(store, now) dict} for each module that has one."""
    out = {}
    for name, mod in modules():
        ok, r = _hook(name, mod, "health", store, now)
        if ok and isinstance(r, dict):
            out[name] = r
    return out
