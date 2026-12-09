"""Follow-up to the media capture patch (security review 2026-11-25): the declared size is checked BEFORE a download
(an audio file of unknown size is skipped), at most two downloads run at once, the file name is derived from chat
and message together, an existing file is never overwritten, and a file with no new table row is removed.
Edits event-inbox-capture.cjs only, with a dated .bak; never restarts the bridge."""
import os, shutil, subprocess, sys

CAPTURE = os.path.expanduser("~/whatsapp-bridge/event-inbox-capture.cjs")
BAK = ".bak-media2-20261125"
EDITS = [
    ("const MEDIA_MAX = 12 * 1024 * 1024, MEDIA_KEEP_MS = 2 * 86400 * 1000;\n", 1,
     "const MEDIA_MAX = 12 * 1024 * 1024, MEDIA_KEEP_MS = 2 * 86400 * 1000, MEDIA_PARALLEL = 2;\n"
     "let mediaBusy = 0;\n"),
    ("      const media = await Promise.race([message.downloadMedia(),\n"
     "        new Promise(resolve => setTimeout(() => resolve(null), 45000))]);\n", 1,
     "      const declared = Number(message._data?.size);   // checked before any download\n"
     "      if (Number.isFinite(declared) && declared > MEDIA_MAX) return;\n"
     "      if (message.type === 'audio' && !(Number.isFinite(declared) && declared > 0)) return;\n"
     "      if (mediaBusy >= MEDIA_PARALLEL) return;   // extra downloads are skipped, never queued\n"
     "      mediaBusy++;\n"
     "      let media = null;\n"
     "      try {\n"
     "        media = await Promise.race([message.downloadMedia(),\n"
     "          new Promise(resolve => setTimeout(() => resolve(null), 45000))]);\n"
     "      } finally { mediaBusy--; }\n"),
    ("      const file = mediaPath.join(MEDIA_DIR, mediaCrypto.createHash('sha1').update(row[1]).digest('hex') + '.' + ext);\n"
     "      mediaFs.writeFileSync(file, bytes, { mode: 0o600 });\n"
     "      insertMedia.run(row[0], row[1], message.type, String(media.mimetype || '').slice(0, 80), file, bytes.length, row[4]);\n", 1,
     "      const name = mediaCrypto.createHash('sha256').update(row[0] + '\\0' + row[1]).digest('hex').slice(0, 40);\n"
     "      const file = mediaPath.join(MEDIA_DIR, name + '.' + ext);\n"
     "      mediaFs.writeFileSync(file, bytes, { mode: 0o600, flag: 'wx' });   // never overwrites an existing file\n"
     "      const added = insertMedia.run(row[0], row[1], message.type, String(media.mimetype || '').slice(0, 80), file, bytes.length, row[4]).changes;\n"
     "      if (!added) { try { mediaFs.unlinkSync(file); } catch {} }\n"),
]


def main():
    s = open(CAPTURE, encoding="utf-8").read()
    if "MEDIA_PARALLEL" in s:
        print("ALREADY PATCHED"); return 1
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
    print("patched | backup", os.path.basename(CAPTURE) + BAK)
    return 0


if __name__ == "__main__":
    sys.exit(main())
