# Bridge send window 20:00 -> 22:00 (owner said yes on 06.12.2026; his rule since 07.11 is 08:00-22:00).
# Edits ONE line of mcp-server.js, keeps a dated backup, checks the syntax, restores on any failure. Does NOT restart.
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin"
set -u
cd ~/whatsapp-bridge || exit 1
BAK=mcp-server.js.bak-window-20261206
[ -e "$BAK" ] && { echo "ABORT: backup already exists"; exit 1; }
cp -p mcp-server.js "$BAK" || exit 1
/usr/local/bin/python3 - <<'PY'
import sys
p = "mcp-server.js"
t = open(p, encoding="utf-8").read()
old = "if (!ownerOk && (h < 8 || h >= 20)) throw new Error('Send policy: outside 08:00-20:00 Asia/Jerusalem');"
new = "if (!ownerOk && (h < 8 || h >= 22)) throw new Error('Send policy: outside 08:00-22:00 Asia/Jerusalem');  // 06.12.2026: 22:00, his rule since 07.11 (was 20:00)"
if t.count(old) != 1:
    print("ABORT: the line was found %d times" % t.count(old)); sys.exit(1)
open(p, "w", encoding="utf-8").write(t.replace(old, new))
PY
RC=$?
if [ $RC -ne 0 ] || ! node --check mcp-server.js; then cp -p "$BAK" mcp-server.js; rm -f "$BAK"; echo "RESTORED, nothing changed"; exit 1; fi
echo "syntax ok"; diff "$BAK" mcp-server.js | cut -c1-220
echo "changed lines: $(diff "$BAK" mcp-server.js | grep -c '^[<>]')"
shasum -a 256 "$BAK" mcp-server.js | awk '{print substr($1,1,12), $2}'
ls -la mcp-server.js "$BAK" | awk '{print $1,$5,$6,$7,$8,$9}'
launchctl list com.owner.whatsapp-bridge | grep '"PID"'
