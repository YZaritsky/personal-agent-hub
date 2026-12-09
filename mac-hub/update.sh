#!/usr/bin/env bash
# Deploy a pinned commit of the Mac hub (what Hermes runs; the owner never runs it).
#
#   bash ~/src/mac-hub-repo/mac-hub/update.sh <40-hex sha>    fetch, test in a staging worktree, switch, restart
#   bash ~/src/mac-hub-repo/mac-hub/update.sh --status        print what is deployed
#
# Prints one JSON object ({"ok", "stage", "sha", "previous", "bridge_restarted", "error"?}); exit 0 only when ok.
# It refuses a sha that is not on origin/master and never switches when the tests fail. The poller restarts
# itself on new code; the bridge is ended with `kill` (launchd restarts it) only when bridge-imported code changed.
# No launchctl, no sudo. Record: docs/decisions/2026-11-10-mac-hub-deploys-from-a-pointer.md.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
PY=/usr/local/bin/python3
[ -x "$PY" ] || PY="$(command -v python3)"
export SSL_CERT_FILE="${SSL_CERT_FILE:-/etc/ssl/cert.pem}"

if [ "$#" -ne 1 ]; then
  echo "usage: update.sh <40-hex sha> | --status" >&2
  exit 2
fi
cd "$HERE"
case "$1" in
  --status) exec "$PY" -m mac_hub.update --status ;;
  -*) echo "update.sh: unknown option $1" >&2; exit 2 ;;
  *) exec "$PY" -m mac_hub.update --sha "$1" ;;
esac
