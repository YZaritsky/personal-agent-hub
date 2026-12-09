"""Save incoming pictures and voice messages for the hub's local models (owner 2026-11-25). On top of the poll patch.
Edits one file only (event-inbox-capture.cjs): a dated .bak first, each replacement must match exactly once, syntax is
checked beside the real file, and a failure changes nothing. It never restarts the bridge."""
import os, shutil, subprocess, sys

HOME = os.path.expanduser("~")
BAK = ".bak-media-20261125"
CAPTURE = HOME + "/whatsapp-bridge/event-inbox-capture.cjs"

EDITS = [
    ("function pollOptions(message) {\n", 1,
     "// Media (owner 2026-11-25): an incoming picture or voice message is saved to a private folder so a LOCAL model on\n"
     "// this Mac can read it for the hub. Incoming only, never view-once, at most MEDIA_MAX bytes; the hub removes a file\n"
     "// after reading it and files older than two days are removed here. Failures never affect capture.\n"
     "const mediaFs = require('node:fs'), mediaPath = require('node:path'), mediaCrypto = require('node:crypto');\n"
     "const MEDIA_DIR = mediaPath.join(__dirname, '.data', 'media-inbox');\n"
     "const MEDIA_KINDS = new Set(['image', 'ptt', 'audio']);\n"
     "const MEDIA_MAX = 12 * 1024 * 1024, MEDIA_KEEP_MS = 2 * 86400 * 1000;\n"
     "const MEDIA_SCHEMA = `CREATE TABLE IF NOT EXISTS event_inbox_media (\n"
     "  chat_id TEXT NOT NULL, message_id TEXT NOT NULL, kind TEXT NOT NULL, mimetype TEXT NOT NULL, file TEXT NOT NULL,\n"
     "  size INTEGER NOT NULL, timestamp INTEGER NOT NULL, PRIMARY KEY(chat_id,message_id));`;\n"
     "function pruneMedia() {\n"
     "  try {\n"
     "    for (const name of mediaFs.readdirSync(MEDIA_DIR)) {\n"
     "      const file = mediaPath.join(MEDIA_DIR, name);\n"
     "      if (Date.now() - mediaFs.statSync(file).mtimeMs > MEDIA_KEEP_MS) mediaFs.unlinkSync(file);\n"
     "    }\n"
     "  } catch {}\n"
     "}\n"
     "function pollOptions(message) {\n"),
    ("  db.exec(POLL_SCHEMA);\n", 1,
     "  db.exec(POLL_SCHEMA);\n"
     "  db.exec(MEDIA_SCHEMA);\n"
     "  try { mediaFs.mkdirSync(MEDIA_DIR, { recursive: true, mode: 0o700 }); } catch {}\n"
     "  pruneMedia();\n"
     "  setInterval(pruneMedia, 3600 * 1000).unref();\n"
     "  const insertMedia = db.prepare(`INSERT INTO event_inbox_media (chat_id,message_id,kind,mimetype,file,size,timestamp)\n"
     "    VALUES(?,?,?,?,?,?,?) ON CONFLICT(chat_id,message_id) DO NOTHING`);\n"
     "  const saveMedia = async (message, row) => {\n"
     "    try {\n"
     "      if (!row || !message.hasMedia || !MEDIA_KINDS.has(message.type)) return;\n"
     "      if (message.isViewOnce || message._data?.isViewOnce) return;\n"
     "      if (/@newsletter$|@broadcast$/.test(row[0])) return;\n"
     "      const media = await Promise.race([message.downloadMedia(),\n"
     "        new Promise(resolve => setTimeout(() => resolve(null), 45000))]);\n"
     "      if (!media || typeof media.data !== 'string' || !media.data) return;\n"
     "      const bytes = Buffer.from(media.data, 'base64');\n"
     "      if (!bytes.length || bytes.length > MEDIA_MAX) return;\n"
     "      const ext = (String(media.mimetype || '').split('/')[1] || 'bin').split(';')[0].replace(/[^a-z0-9]/gi, '').slice(0, 8) || 'bin';\n"
     "      const file = mediaPath.join(MEDIA_DIR, mediaCrypto.createHash('sha1').update(row[1]).digest('hex') + '.' + ext);\n"
     "      mediaFs.writeFileSync(file, bytes, { mode: 0o600 });\n"
     "      insertMedia.run(row[0], row[1], message.type, String(media.mimetype || '').slice(0, 80), file, bytes.length, row[4]);\n"
     "    } catch { console.error(JSON.stringify({event: 'event_inbox_media_capture_failed'})); }\n"
     "  };\n"),
    ("    savePoll(message, row);\n  });\n  // Outgoing (owner-written) messages, read-only capture; never sends.\n", 1,
     "    savePoll(message, row);\n"
     "    saveMedia(message, row);   // not awaited: a slow download never delays capture\n"
     "  });\n  // Outgoing (owner-written) messages, read-only capture; never sends.\n"),
]


def main():
    s = open(CAPTURE, encoding="utf-8").read()
    if "event_inbox_media" in s:
        print("ALREADY PATCHED"); return 1
    if "event_inbox_polls" not in s:
        print("ABORT: the poll patch is not the active file"); return 1
    for old, count, repl in EDITS:
        if s.count(old) != count:
            print("NO MATCH (%d, wanted %d): %r" % (s.count(old), count, old[:70])); return 1
        s = s.replace(old, repl)
    t = os.path.join(os.path.dirname(CAPTURE), ".media-check-event-inbox-capture.cjs")
    try:
        open(t, "w", encoding="utf-8").write(s)
        r = subprocess.run(["/opt/homebrew/bin/node", "--check", t], capture_output=True, text=True)
        if r.returncode:
            print("SYNTAX ERROR", (r.stderr or r.stdout)[-400:]); return 1
    finally:
        if os.path.exists(t):
            os.remove(t)
    shutil.copy2(CAPTURE, CAPTURE + BAK)
    mode = os.stat(CAPTURE).st_mode
    open(CAPTURE, "w", encoding="utf-8").write(s)
    os.chmod(CAPTURE, mode)
    print("patched event-inbox-capture.cjs | backup", os.path.basename(CAPTURE) + BAK, "| lines", s.count("\n"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
