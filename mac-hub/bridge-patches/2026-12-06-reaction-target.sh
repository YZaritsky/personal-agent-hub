# Bridge: write the id of the reacted-to message at the end of each reaction row (owner approved 06.12.2026,
# "i approve all recommended"). Backup, syntax check, restore on failure; then ONE restart and watch the log.
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin"
set -u
cd ~/whatsapp-bridge || exit 1
F=event-inbox-capture.cjs; BAK=$F.bak-reaction-target-20261206
[ -e "$BAK" ] && { echo "ABORT: backup exists"; exit 1; }
cp -p "$F" "$BAK" || exit 1
/usr/local/bin/python3 - <<'PY'
import sys
p = "event-inbox-capture.cjs"
t = open(p, encoding="utf-8").read()
old = "      const body = `[reaction ${r.reaction}] to: «${orig}»`.slice(0, 300);"
new = ("      const target = (r.msgId && typeof r.msgId.id === 'string' && /^[0-9A-Za-z]{6,64}$/.test(r.msgId.id)) ? ' msg:' + r.msgId.id : '';"
       "  // 06.12.2026: which message the reaction answers (receipts in his own chat)\n"
       "      const body = `[reaction ${r.reaction}] to: «${orig}»`.slice(0, 280) + target;")
if t.count(old) != 1:
    print("ABORT: line found %d times" % t.count(old)); sys.exit(1)
open(p, "w", encoding="utf-8").write(t.replace(old, new))
PY
if [ $? -ne 0 ] || ! node --check "$F"; then cp -p "$BAK" "$F"; rm -f "$BAK"; echo "RESTORED, nothing changed, no restart"; exit 1; fi
echo "syntax ok; changed lines: $(diff "$BAK" "$F" | grep -c '^[<>]')"
IN=$(/usr/local/bin/python3 -c "import os,sqlite3;s=sqlite3.connect('file:'+os.path.expanduser('~/.mac-hub/state.sqlite')+'?mode=ro',uri=True);print(s.execute(\"SELECT COUNT(*) FROM grant_sends WHERE state IN ('intent','uncertain')\").fetchone()[0])")
[ "$IN" = "0" ] || { echo "a send is in flight: patched but NOT restarted"; exit 0; }
LOG=$(/usr/libexec/PlistBuddy -c "Print :StandardErrorPath" launchd/com.owner.whatsapp-bridge.plist)
SIZE=$(stat -f %z "$LOG"); T0=$(date +%s)
launchctl kickstart -k "gui/$(id -u)/com.owner.whatsapp-bridge"; echo "kickstart rc=$? at $(date +%H:%M:%S)"
for i in $(seq 1 36); do
  sleep 5
  EV=$(tail -c +$((SIZE+1)) "$LOG" | grep -oE '"event":"[a-z_]+"' | sed 's/"event":"//;s/"//' | awk '!s[$0]++' | tr '\n' ' ')
  case " $EV " in *" whatsapp_ready "*) S=ready; break;; *" initialize_error "*) S=error; break;; esac
done
echo "after $(( $(date +%s) - T0 )) s: ${S:-not ready yet} | events: $EV"
grep -c "msg:' + r.msgId.id" "$F"
