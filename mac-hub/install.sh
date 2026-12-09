#!/usr/bin/env bash
# Install (or re-install) the Mac hub on the owner's home Mac. Idempotent: safe to run again.
#
#   bash mac-hub/install.sh              install / update ONLY the poller (com.machub.poller); no MCP door, no Funnel
#                                        route (an earlier --door install is taken down). Claude reaches the hub
#                                        through the Hermes connector: next step `bash mac-hub/bridge_patch.sh`.
#   bash mac-hub/install.sh --door       the optional separate door as well: poller + MCP service + Funnel /mac-hub
#   bash mac-hub/install.sh --uninstall  stop both services, remove their plists and the /mac-hub Funnel path
#                                        (keeps ~/.mac-hub: state, secrets and logs)
#
# Default: creates ~/.mac-hub (0700) and ~/.mac-hub/logs, creates/migrates the state DB, renders
# launchd/com.machub.poller.plist, boots it out and in again and waits up to 120 s for its first "tick" line in
# ~/.mac-hub/logs/poller.log. Record: docs/decisions/2026-11-09-mac-hub-tools-on-hermes-connector.md.
#
# --door does (as before Task 8b): creates ~/.mac-hub (0700) and ~/.mac-hub/logs (0700); adds a fresh 32-byte url-safe
# "mcp_path_token" to ~/.mac-hub/secrets.json (0600) only when it has none (other keys, like "heartbeat", stay);
# creates/migrates the state DB once; renders launchd/com.machub.{poller,mcp}.plist into ~/Library/LaunchAgents;
# boots both out and in again; waits up to 20 s for GET 127.0.0.1:8791/health -> 200; then adds ONLY the Funnel
# path /mac-hub -> http://127.0.0.1:8791 and checks that every other Funnel/Serve route (/ and /apollo-widgets) is
# still there; prints the connector URL once. It never resets Tailscale serve/funnel config and never prints the token
# anywhere but that one URL line. Record: docs/decisions/2026-11-09-mac-hub-door.md.
set -euo pipefail
umask 077

PY=/usr/local/bin/python3          # the Air's Python 3.12.0; the plists use the same path
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
STATE="$HOME/.mac-hub"
LOGS="$STATE/logs"
SECRETS="$STATE/secrets.json"
AGENTS="$HOME/Library/LaunchAgents"
POLLER=com.machub.poller
DOOR_LABEL=com.machub.mcp
LABELS=("$POLLER")                 # what this run installs; --door adds $DOOR_LABEL
ALL_LABELS=("$POLLER" "$DOOR_LABEL")
PORT=8791
MOUNT=/mac-hub

say() { printf 'mac-hub install: %s\n' "$*"; }
die() { printf 'mac-hub install: ERROR: %s\n' "$*" >&2; exit 1; }

find_tailscale() {
  local p
  if p="$(command -v tailscale 2>/dev/null)"; then printf '%s\n' "$p"; return 0; fi
  for p in /Applications/Tailscale.app/Contents/MacOS/Tailscale /usr/local/bin/tailscale /opt/homebrew/bin/tailscale; do
    if [[ -x "$p" ]]; then printf '%s\n' "$p"; return 0; fi
  done
  return 1
}

ensure_dirs() {
  mkdir -p "$STATE" "$LOGS"
  chmod 700 "$STATE" "$LOGS"
}

ensure_token() {
  # Prints "created" or "kept"; never the token.
  "$PY" - "$SECRETS" <<'PYEOF'
import json, os, secrets, sys
path = sys.argv[1]
data = {}
if os.path.exists(path):
    with open(path) as f:
        data = json.load(f)
    if not isinstance(data, dict):
        sys.exit("secrets.json is not a JSON object; fix it by hand")
if isinstance(data.get("mcp_path_token"), str) and len(data["mcp_path_token"]) >= 32:
    os.chmod(path, 0o600)
    print("kept")
    sys.exit(0)
data["mcp_path_token"] = secrets.token_urlsafe(32)
tmp = path + ".tmp"
if os.path.exists(tmp):
    os.unlink(tmp)
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump(data, f, indent=2, sort_keys=True)
    f.write("\n")
os.replace(tmp, path)
os.chmod(path, 0o600)
print("created")
PYEOF
}

read_token() {
  "$PY" -c 'import json,sys; print(json.load(open(sys.argv[1]))["mcp_path_token"])' "$SECRETS"
}

render_plist() {
  # render_plist <template> <destination> <mac-hub dir> <home>: fills __MAC_HUB_DIR__ and __HOME__ (XML-escaped).
  "$PY" - "$1" "$2" "$3" "$4" <<'PYEOF'
import os, sys
from xml.sax.saxutils import escape
src, dst, hub, home = sys.argv[1:5]
text = open(src).read().replace("__MAC_HUB_DIR__", escape(hub)).replace("__HOME__", escape(home))
if "__MAC_HUB_DIR__" in text or "__HOME__" in text:
    sys.exit("placeholder left in " + dst)
tmp = dst + ".tmp"
with open(tmp, "w") as f:
    f.write(text)
os.chmod(tmp, 0o644)
os.replace(tmp, dst)
PYEOF
  plutil -lint "$2" >/dev/null || die "rendered plist $2 is not valid"
}

init_state() {
  # Create and migrate the state DB once, before two processes race to migrate it.
  (cd "$HERE" && "$PY" -c 'from mac_hub import config; from mac_hub.store import Store; Store(config.load()["state_db"]).close()')
}

bootout_all() {
  # bootout_all [label...]: default = the labels this run installs.
  local uid label
  uid="$(id -u)"
  if [[ $# -eq 0 ]]; then set -- "${LABELS[@]}"; fi
  for label in "$@"; do
    launchctl bootout "gui/$uid/$label" 2>/dev/null || true
  done
}

bootstrap_all() {
  local uid label i
  uid="$(id -u)"
  for label in "${LABELS[@]}"; do
    for i in 1 2 3 4 5; do
      if launchctl bootstrap "gui/$uid" "$AGENTS/$label.plist" 2>/dev/null; then break; fi
      [[ "$i" == 5 ]] && die "launchctl bootstrap $label failed 5 times (see: launchctl print gui/$uid/$label)"
      sleep 1   # bootout finishes asynchronously
    done
    say "started $label"
  done
}

wait_health() {
  local i code
  for i in $(seq 1 20); do
    code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 1 "http://127.0.0.1:$PORT/health" || true)"
    if [[ "$code" == 200 ]]; then say "health 200 after ${i}s"; return 0; fi
    sleep 1
  done
  die "127.0.0.1:$PORT/health did not answer 200 within 20 s; Funnel NOT changed. Logs: $LOGS/mcp.err.log"
}

routes() {
  # Every Serve/Funnel handler as "<host:port> <path>", sorted; the /mac-hub path left out.
  "$1" serve status --json 2>/dev/null | "$PY" -c '
import json, sys
raw = sys.stdin.read().strip()
cfg = json.loads(raw) if raw else {}
out = set()
for host, web in (cfg.get("Web") or {}).items():
    for path in (web.get("Handlers") or {}):
        if path.rstrip("/") != sys.argv[1]:
            out.add("%s %s" % (host, path))
print("\n".join(sorted(out)))' "$MOUNT"
}

check_routes_kept() {
  # check_routes_kept <before> <after>
  if [[ "$1" != "$2" ]]; then
    printf 'before:\n%s\nafter:\n%s\n' "$1" "$2" >&2
    die "the other Funnel/Serve routes changed; restore them by hand (tailscale serve status)"
  fi
}

wait_poller() {
  # Wait for a new "tick" line in poller.log (the loop prints one per minute, the first right at start).
  local log="$LOGS/poller.log" before="$1" i
  for i in $(seq 1 120); do
    if [[ -f "$log" ]] && tail -c +"$((before + 1))" "$log" | grep -q '^tick '; then
      say "poller ticking after ${i}s"
      return 0
    fi
    sleep 1
  done
  die "no 'tick' line in $log within 120 s. Logs: $LOGS/poller.err.log"
}

log_size() {
  if [[ -f "$1" ]]; then wc -c < "$1" | tr -d ' '; else echo 0; fi
}

remove_funnel_path() {
  # Remove only the /mac-hub Funnel path (if tailscale is there), checking every other route is unchanged.
  local ts before after
  if ts="$(find_tailscale)"; then
    before="$(routes "$ts")"
    "$ts" funnel --set-path="$MOUNT" off >/dev/null 2>&1 || say "no Funnel path $MOUNT to remove"
    after="$(routes "$ts")"
    check_routes_kept "$before" "$after"
    say "Funnel path $MOUNT removed; other routes unchanged"
  else
    say "tailscale CLI not found; Funnel path $MOUNT not touched"
  fi
}

install_poller_only() {
  local label size
  [[ -x "$PY" ]] || die "$PY not found (the plist runs it)"
  ensure_dirs
  init_state
  mkdir -p "$AGENTS"
  if [[ -f "$AGENTS/$DOOR_LABEL.plist" ]]; then   # an earlier --door install: take the door down
    bootout_all "$DOOR_LABEL"
    rm -f "$AGENTS/$DOOR_LABEL.plist"
    say "stopped $DOOR_LABEL and removed its plist (the door is off by default; --door turns it on)"
    remove_funnel_path
  fi
  for label in "${LABELS[@]}"; do
    render_plist "$HERE/launchd/$label.plist" "$AGENTS/$label.plist" "$HERE" "$HOME"
  done
  size="$(log_size "$LOGS/poller.log")"
  bootout_all
  bootstrap_all
  wait_poller "$size"
  printf '
Next step: add the hub tools to the Hermes connector:
  bash %s/bridge_patch.sh

' "$HERE"
}

install() {
  local ts before after state dns token label
  [[ -x "$PY" ]] || die "$PY not found (the plists run it)"
  ts="$(find_tailscale)" || die "tailscale CLI not found"
  LABELS=("${ALL_LABELS[@]}")
  ensure_dirs
  state="$(ensure_token)"
  say "secrets.json path token: $state"
  init_state
  mkdir -p "$AGENTS"
  for label in "${LABELS[@]}"; do
    render_plist "$HERE/launchd/$label.plist" "$AGENTS/$label.plist" "$HERE" "$HOME"
  done
  bootout_all
  bootstrap_all
  wait_health
  before="$(routes "$ts")"
  "$ts" funnel --bg --set-path="$MOUNT" "http://127.0.0.1:$PORT" >/dev/null
  after="$(routes "$ts")"
  check_routes_kept "$before" "$after"
  say "Funnel path $MOUNT -> 127.0.0.1:$PORT added; other routes unchanged:"
  printf '%s\n' "$after" | sed 's/^/  /'
  dns="$("$ts" status --json | "$PY" -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')"
  token="$(read_token)"
  printf '\nConnector URL (claude.ai custom connector, No sign-in):\nhttps://%s%s/%s/mcp\n\n' "$dns" "$MOUNT" "$token"
  printf 'The hub tools can also live on the Hermes connector instead: bash %s/bridge_patch.sh\n\n' "$HERE"
}

uninstall() {
  local label
  bootout_all "${ALL_LABELS[@]}"
  for label in "${ALL_LABELS[@]}"; do
    rm -f "$AGENTS/$label.plist"
  done
  say "stopped both services and removed their plists (state kept in $STATE)"
  remove_funnel_path
  say "the hub_* tools on the Hermes connector stay until: bash $HERE/bridge_patch.sh --revert"
}

main() {
  case "${1:-}" in
    "") install_poller_only ;;
    --door) install ;;
    --uninstall) uninstall ;;
    *) die "usage: bash install.sh [--door|--uninstall]" ;;
  esac
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
