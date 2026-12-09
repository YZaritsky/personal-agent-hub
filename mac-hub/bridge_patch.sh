#!/usr/bin/env bash
# Add the Mac hub's seven hub_* tools to the owner's "Hermes" connector (~/.hermes/bridge/server.py), or take them out.
# The owner runs it in Terminal on the home Mac, after mac-hub/install.sh. Idempotent: safe to run again.
#
#   bash mac-hub/bridge_patch.sh            same as --apply
#   bash mac-hub/bridge_patch.sh --apply    copy the shim to ~/.hermes/bridge/mac_hub_tools.py and add two guarded
#                                           lines marked "# mac-hub tools" after `mcp = FastMCP('Hermes', ...)`; restart
#   bash mac-hub/bridge_patch.sh --revert   remove those two lines and the shim; restart
#
# The two lines (a failure to load never stops the Hermes server):
#     try: import mac_hub_tools; mac_hub_tools.register(mcp)  # mac-hub tools
#     except Exception as _e: print("mac-hub tools not loaded:", _e, file=__import__("sys").stderr)  # mac-hub tools
#
# Apply checks first and changes nothing when a check fails: server.py and the bridge venv exist; the venv's Python
# imports mac_hub.bridge_tools (and, when FastMCP is installed there, registers the seven tools on a scratch FastMCP);
# the anchor line `mcp = FastMCP('Hermes'` is found exactly once. Then it backs server.py up once to
# server.py.bak-machub-<YYYYMMDD-HHMMSS>, writes the shim, inserts the lines with the anchor's indentation (every write
# is a temp file renamed into place), parses server.py with the venv's Python, restarts com.owner.hermes-bridge
# and waits at most 30 s in all for GET 127.0.0.1:8765/healthz -> "ok" and then POST /mcp -> 401 (the GitHub OAuth
# door). From the first change on, an EXIT/INT/TERM trap undoes the run on any failure or Ctrl-C: server.py restored
# from the backup, shim removed, bridge restarted (if it was) and waited for again; exit 1. It never touches
# config.json, tokens or any other Hermes file. Record: docs/decisions/2026-11-09-mac-hub-tools-on-hermes-connector.md.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
BRIDGE="$HOME/.hermes/bridge"
SERVER="$BRIDGE/server.py"
SHIM="$BRIDGE/mac_hub_tools.py"
TEMPLATE="$HERE/bridge/mac_hub_tools.py"
VENV_PY="$BRIDGE/.venv/bin/python"
LABEL=com.owner.hermes-bridge
URL=http://127.0.0.1:8765/mcp
HEALTHZ=http://127.0.0.1:8765/healthz
WAIT="${BRIDGE_PATCH_WAIT:-30}"   # seconds, in all, for /healthz "ok" + the 401 (tests shorten it)

# Rollback state for the trap (apply only).
CHANGED=0      # 1 once this run changed server.py or the shim
RESTARTED=0    # 1 once this run asked launchd to restart the bridge
DONE=0         # 1 when the run finished well
STATE=""       # server.py before this run: clean | patched
BACKUP=""      # this run's backup of server.py (clean state only)

say() { printf 'mac-hub bridge patch: %s\n' "$*"; }
die() { printf 'mac-hub bridge patch: ERROR: %s\n' "$*" >&2; exit 1; }

edit() {
  # edit state <server> | insert <server> | remove <server> | render <template> <dest> <mac-hub dir>
  "$VENV_PY" -I -B - "$@" <<'PYEOF'
import os, re, sys
ANCHOR = re.compile(rb"^([ \t]*)mcp = FastMCP\('Hermes'")
MARK = b"# mac-hub tools"
LINES = (b"try: import mac_hub_tools; mac_hub_tools.register(mcp)  # mac-hub tools",
         b'except Exception as _e: print("mac-hub tools not loaded:", _e, file=__import__("sys").stderr)  # mac-hub tools')
OLD_LINES = (b"import mac_hub_tools  # mac-hub tools", b"mac_hub_tools.register(mcp)  # mac-hub tools")  # pre-fix form
mode = sys.argv[1]

def read(p):
    with open(p, "rb") as f:
        return f.read().splitlines(keepends=True)

def write(p, data):
    """Atomic: a temp file next to the real file (a symlink is followed and kept), same mode, renamed into place."""
    real = os.path.realpath(p)
    tmp = "%s.machub-tmp-%d" % (real, os.getpid())
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, os.stat(real).st_mode & 0o7777)
        os.replace(tmp, real)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)

if mode == "render":
    src, dst, hub = sys.argv[2:5]
    with open(src) as f:
        text = f.read()
    if text.count('"__MAC_HUB_DIR__"') != 1:
        sys.exit("the shim template has no single __MAC_HUB_DIR__ placeholder")
    tmp = dst + ".machub-tmp"
    with open(tmp, "w") as f:
        f.write(text.replace('"__MAC_HUB_DIR__"', repr(hub)))
    os.chmod(tmp, 0o644)
    os.replace(tmp, dst)
    sys.exit(0)

path = sys.argv[2]
lines = read(path)
anchors = [i for i, l in enumerate(lines) if ANCHOR.match(l)]
marked = [l.strip() for l in lines if MARK in l]
if mode == "state":
    if not marked:
        if len(anchors) == 1:
            print("clean")
        else:
            print("refuse: the line \"mcp = FastMCP('Hermes'\" was found %d times (need exactly 1)" % len(anchors))
    elif sorted(marked) == sorted(LINES):
        print("patched")
    else:
        print("refuse: server.py has %d lines marked '# mac-hub tools' (expected 2); run --revert first" % len(marked))
elif mode == "insert":
    if marked or len(anchors) != 1 or not lines[anchors[0]].endswith(b"\n"):
        sys.exit("server.py is not in a state to patch")
    i = anchors[0]
    indent = ANCHOR.match(lines[i]).group(1)
    eol = b"\r\n" if lines[i].endswith(b"\r\n") else b"\n"
    write(path, b"".join(lines[:i + 1] + [indent + LINES[0] + eol, indent + LINES[1] + eol] + lines[i + 1:]))
elif mode == "remove":
    kept = [l for l in lines if l.strip() not in LINES + OLD_LINES]
    if len(kept) != len(lines):
        write(path, b"".join(kept))
    print(len(lines) - len(kept))
elif mode == "restore":   # restore <server> <backup>: the backup's bytes, atomically
    with open(sys.argv[3], "rb") as f:
        write(path, f.read())
else:
    sys.exit("unknown mode " + mode)
PYEOF
}

parses() {
  "$VENV_PY" -I -c "import ast,sys; ast.parse(open(sys.argv[1]).read())" "$SERVER"
}

check_import() {
  # The bridge's Python must import mac_hub.bridge_tools; with FastMCP there, the seven tools must register.
  "$VENV_PY" -I -B - "$HERE" <<'PYEOF'
import sys
sys.path.append(sys.argv[1])
from mac_hub import bridge_tools
try:
    from fastmcp import FastMCP
except ImportError:
    print("FastMCP not importable here; registration check skipped")
    sys.exit(0)
names = bridge_tools.register(FastMCP("mac-hub-check"))
if len(names) != 7:
    sys.exit("registered %d tools, expected 7" % len(names))
print("the seven tools register on this FastMCP")
PYEOF
}

restart() {
  launchctl kickstart -k "gui/$(id -u)/$LABEL"
}

wait_up() {
  # At most $WAIT seconds in all: GET /healthz must answer exactly "ok", then POST /mcp must answer 401 (OAuth door).
  local end=$((SECONDS + WAIT)) left body="" code=""
  sleep 1   # let the old process go away before the first probe
  while :; do
    left=$((end - SECONDS))
    if (( left <= 0 )); then
      say "not up within ${WAIT}s (last /healthz: '${body}', last POST /mcp: '${code:-none}')"
      return 1
    fi
    if [[ "$body" != ok ]]; then
      body="$(curl -s --max-time "$(( left < 2 ? left : 2 ))" "$HEALTHZ" || true)"
    fi
    if [[ "$body" == ok ]]; then
      left=$((end - SECONDS))
      (( left > 0 )) || left=1
      code="$(curl -s -o /dev/null -w '%{http_code}' --max-time "$(( left < 2 ? left : 2 ))" -X POST "$URL" || true)"
      if [[ "$code" == 401 ]]; then
        say "Hermes bridge up: /healthz ok, POST /mcp 401 (OAuth door) after $((SECONDS - end + WAIT))s"
        return 0
      fi
    fi
    sleep 1
  done
}

backup_server() {
  local b
  b="$SERVER.bak-machub-$(date +%Y%m%d-%H%M%S)"
  cp -p "$SERVER" "$b"
  printf '%s\n' "$b"
}

on_exit() {
  # The apply trap: undo this run unless it finished well. Never interrupted itself.
  local rc=$?
  trap '' INT TERM
  set +e
  if [[ "$DONE" == 1 || "$CHANGED" == 0 ]]; then
    return
  fi
  (( rc != 0 )) || rc=1
  say "apply did not finish (exit $rc); rolling back"
  if [[ "$STATE" == clean && -n "$BACKUP" ]]; then
    edit restore "$SERVER" "$BACKUP" && say "server.py restored from $BACKUP"
  else
    edit remove "$SERVER" >/dev/null && say "removed the '# mac-hub tools' lines from server.py"
  fi
  rm -f "$SHIM"
  if [[ "$RESTARTED" == 1 ]]; then
    if restart && wait_up; then
      say "rolled back: the Hermes connector is up again without the hub tools"
    else
      say "rolled back, but the bridge is not up: check launchctl print gui/$(id -u)/$LABEL" >&2
    fi
  else
    say "rolled back (the bridge was not restarted)"
  fi
  exit "$rc"
}

preflight() {
  [[ -f "$SERVER" ]] || die "$SERVER not found (is the Hermes bridge installed?)"
  [[ -x "$VENV_PY" ]] || die "$VENV_PY not found"
}

apply() {
  local result
  preflight
  [[ -f "$TEMPLATE" ]] || die "$TEMPLATE not found"
  result="$(check_import 2>&1)" || die "the bridge's Python cannot load mac_hub.bridge_tools; nothing changed: $result"
  say "$result"
  STATE="$(edit state "$SERVER")"
  case "$STATE" in
    clean|patched) ;;
    *) die "${STATE#refuse: }; nothing changed" ;;
  esac
  trap on_exit EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  if [[ "$STATE" == clean ]]; then
    BACKUP="$(backup_server)"
    say "backed up server.py to $BACKUP"
  fi
  CHANGED=1
  edit render "$TEMPLATE" "$SHIM" "$HERE"
  if [[ "$STATE" == clean ]]; then
    edit insert "$SERVER"
    parses || die "server.py did not parse after the insert"
    say "added the two guarded '# mac-hub tools' lines to server.py"
  else
    say "server.py already has the two '# mac-hub tools' lines; shim refreshed"
  fi
  RESTARTED=1
  restart || die "launchctl kickstart gui/$(id -u)/$LABEL failed"
  wait_up || die "the Hermes bridge did not come back within ${WAIT}s after the patch"
  DONE=1
  say "done: Hermes connector up (/healthz ok, OAuth 401). The hub tools are UNCONFIRMED until you look:"
  say "  open claude.ai -> Hermes connector to confirm the hub_* tools (the bridge's stderr log says"
  say "  'mac-hub tools: registered 7 tools' or 'mac-hub tools not loaded: ...')."
  say "  ~/.hermes/bridge is a git repo: server.py and mac_hub_tools.py show there as uncommitted changes."
  say "  Undo: bash $HERE/bridge_patch.sh --revert"
}

revert() {
  local backup removed changed=0
  preflight
  if [[ "$(edit state "$SERVER")" != clean ]]; then
    backup="$(backup_server)"
    removed="$(edit remove "$SERVER")"
    if ! parses; then
      edit restore "$SERVER" "$backup"
      die "server.py did not parse after removing the lines; restored it from $backup"
    fi
    if [[ "$removed" != 0 ]]; then
      changed=1
      say "removed $removed '# mac-hub tools' lines from server.py (backup: $backup)"
    else
      rm -f "$backup"
    fi
  fi
  if [[ -f "$SHIM" ]]; then
    rm -f "$SHIM"
    changed=1
    say "removed $SHIM"
  fi
  if [[ "$changed" == 0 ]]; then
    say "nothing to revert (server.py has no mac-hub lines, no shim)"
    return 0
  fi
  restart || die "reverted, but launchctl kickstart gui/$(id -u)/$LABEL failed"
  wait_up || die "reverted, but the bridge was not up within ${WAIT}s: check launchctl print gui/$(id -u)/$LABEL"
  say "done: the hub_* tools are gone from the Hermes connector"
}

main() {
  case "${1:---apply}" in
    --apply) apply ;;
    --revert) revert ;;
    *) die "usage: bash bridge_patch.sh [--apply|--revert]" ;;
  esac
}

main "$@"
