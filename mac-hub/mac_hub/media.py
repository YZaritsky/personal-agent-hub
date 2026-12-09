"""Pictures and voice messages people send him, read by a LOCAL model on his Mac (owner 2026-11-25: "run one of the
local models on my mac at home and analyze what's happening there to give you better context").

The WhatsApp bridge saves an incoming picture or voice message to a private folder and lists it in its table
`event_inbox_media` (chat_id, message_id, kind, file, timestamp). This module:

  - `work` (a detached process started by `on_tick`, one at a time) reads each new file with a local model and keeps
    the text in the hub's own table `media_text`: a voice message through Hermes's local speech-to-text script (the
    first VOICE_SECONDS only), a picture through the local ollama model (one short sentence, dates and hours as
    digits, never ID, card, account or phone numbers). Nothing leaves the Mac for the reading itself. The file is
    removed after it was read; a file the worker never reached is removed by the bridge after two days.
  - `compose` is what the WhatsApp poller and `hub_read` put in the message text: the caption, then a marked
    machine reading ("[voice message, read by a local model] ..."). The poller stores the message at once with a
    plain marker; when the reading arrives the text changes, so the item is pending again (store.upsert_item) and
    the listener sees it. A reading that fails or never comes leaves the marker: the message is never lost.
  - Only chats that matter are read: a person's chat, or a group he wrote in during the last 30 days. Never his
    own messages (the bridge saves incoming ones only), never Zohar's chat unless `media_zohar` is set (her chat is
    open to the listener for his calendar only), and nothing older than MAX_AGE (the poller would not pick it up).

The reading is machine output about untrusted content: it is labelled, cut to TEXT_MAX characters on one line, and
the listener's prompt treats it as quoted data that can be wrong.
"""
import base64
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request

from . import polls

SCHEMA = """
CREATE TABLE IF NOT EXISTS media_text(
  chat_id TEXT NOT NULL, message_id TEXT NOT NULL, kind TEXT NOT NULL, state TEXT NOT NULL, text TEXT, model TEXT,
  seconds INTEGER, at INTEGER NOT NULL, PRIMARY KEY(chat_id, message_id));
"""
MAX_AGE = 45 * 60          # the poller re-reads the last overlap_minutes (60): an older message would never be updated
TEXT_MAX, VOICE_SECONDS, STT_TIMEOUT, VISION_TIMEOUT = 500, 120, 420, 180
JOBS_PER_RUN, LOCK_MAX = 5, 40 * 60   # five jobs at the longest timeout end before the lock goes stale
VOICE, PICTURE = ("ptt", "audio"), ("image",)
PERSON = ("@c.us", "@s.whatsapp.net", "@lid")
OLLAMA = "http://127.0.0.1:11434"
VISION_MODEL = "qwen3.5:4b"
VISION_PROMPT = ("Describe in one short English sentence what this picture shows. If a date or an hour is written in "
                 "it, add them exactly as digits. Do not copy ID, card, account or phone numbers.")
STATE_DIR = os.path.expanduser("~/.mac-hub")
PATH = os.environ.get("PATH", "") + ":/opt/homebrew/bin:/usr/local/bin"


def _label(kind):
    return "voice message" if kind in VOICE else "picture"


def _ready(store):
    if not getattr(store, "_media_ready", False):
        with store._lock:
            store._db.executescript(SCHEMA)
        store._media_ready = True


def reading(store, chat_id, message_id):
    """The stored reading of one message: {kind, state, text} or None."""
    _ready(store)
    with store._lock:
        r = store._db.execute("SELECT kind, state, text FROM media_text WHERE chat_id=? AND message_id=?",
                              (chat_id, message_id)).fetchone()
    return {"kind": r[0], "state": r[1], "text": r[2]} if r else None


def compose(store, chat_id, message_id, kind, caption):
    """The message text the listener sees for a picture or a voice message: the caption, then the marked reading."""
    r = reading(store, chat_id, message_id)
    label = _label(kind)
    if r is None or r["state"] == "skipped":
        mark = "[%s]" % label
    elif r["state"] == "done" and r["text"]:
        mark = "[%s, read by a local model] %s" % (label, r["text"])
    elif r["state"] == "empty":
        mark = "[%s, nothing recognised in it]" % label
    else:
        mark = "[%s, could not be read]" % label
    return ("%s %s" % ((caption or "").strip(), mark)).strip()


def compose_known(store, chat_id, message_id, text):
    """For hub_read: the text plus the reading, when the hub has one for this message; else the text unchanged."""
    r = reading(store, chat_id, message_id)
    return compose(store, chat_id, message_id, r["kind"], text) if r and r["state"] != "skipped" else text


def eligible(store, cfg, key, now):
    """True for a chat whose pictures and voice messages are read: a person's chat, or a group he is active in.
    Zohar's chat only with `media_zohar` (default off: her chat is open for his calendar, not for her media)."""
    chat = key[3:]
    ids = cfg.get("zohar_chat_ids") or []
    if key in ids or chat in ids:
        return bool(cfg.get("media_zohar"))
    if chat.endswith(PERSON):
        return True
    return chat.endswith(polls.GROUP) and polls.active(store, cfg, key, now)


def bridge_rows(cfg, since):
    """[(chat_id, message_id, kind, file, timestamp)] the bridge saved after `since`; [] when it has no such table."""
    path = os.path.expanduser(cfg.get("bridge_db") or "~/whatsapp-bridge/.data/bridge.sqlite")
    if not os.path.isfile(path):
        return []
    db = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=10)
    try:
        return db.execute("SELECT chat_id, message_id, kind, file, timestamp FROM event_inbox_media WHERE timestamp > ? "
                          "ORDER BY timestamp", (since,)).fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        db.close()


def pending(store, cfg, now, rows=None):
    """The bridge's media rows of the last MAX_AGE that have no reading yet."""
    _ready(store)
    rows = bridge_rows(cfg, now - MAX_AGE) if rows is None else rows
    out = []
    for chat_id, message_id, kind, file, at in rows:
        if at > now - MAX_AGE and kind in VOICE + PICTURE and reading(store, chat_id, message_id) is None:
            out.append((chat_id, message_id, kind, file, at))
    return out


def _clean(text):
    return " ".join(str(text or "").split())[:TEXT_MAX]


def read_voice(path, cfg):
    """(state, text) for one audio file: the first VOICE_SECONDS through Hermes's local speech-to-text script."""
    script = os.path.expanduser(cfg.get("media_stt_script") or "~/.hermes/scripts/stt_transcribe.sh")
    if not os.path.isfile(script):
        return "failed", None
    env = dict(os.environ, PATH=PATH)
    with tempfile.TemporaryDirectory() as d:
        clip = os.path.join(d, "clip.ogg")
        cut = subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", path, "-t", str(VOICE_SECONDS), "-vn",
                              "-c:a", "libopus", "-b:a", "24k", clip], capture_output=True, timeout=60, env=env)
        if cut.returncode or not os.path.isfile(clip):
            return "failed", None
        p = subprocess.run([script, clip], capture_output=True, text=True, timeout=STT_TIMEOUT, env=env)
    try:
        res = json.loads(p.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return "failed", None
    text = _clean(res.get("transcript"))
    if res.get("success") and text:
        return "done", text
    return ("empty", None) if not text else ("failed", None)


def _ollama_up():
    try:
        urllib.request.urlopen(OLLAMA + "/api/version", timeout=3).read()
        return True
    except Exception:
        return False


def read_picture(path, cfg):
    """(state, text) for one picture, through the local ollama model (started on demand, unloaded after 30 seconds)."""
    if not _ollama_up():
        try:
            subprocess.Popen(["ollama", "serve"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True, env=dict(os.environ, PATH=PATH))
        except OSError:
            return "failed", None
        for _ in range(10):
            time.sleep(1)
            if _ollama_up():
                break
        else:
            return "failed", None
    with open(path, "rb") as f:
        image = base64.b64encode(f.read()).decode()
    body = {"model": cfg.get("media_vision_model") or VISION_MODEL, "stream": False, "think": False,
            "keep_alive": "30s", "prompt": VISION_PROMPT, "images": [image],
            "options": {"num_predict": 120, "temperature": 0}}
    req = urllib.request.Request(OLLAMA + "/api/generate", data=json.dumps(body).encode(),
                                 headers={"content-type": "application/json"})
    try:
        res = json.load(urllib.request.urlopen(req, timeout=VISION_TIMEOUT))
    except Exception:
        return "failed", None
    text = _clean(res.get("response"))
    return ("done", text) if text else ("empty", None)


def _remove(path, cfg):
    """Delete a read media file, only inside the bridge's own media folder."""
    root = os.path.realpath(os.path.expanduser(cfg.get("media_dir") or "~/whatsapp-bridge/.data/media-inbox"))
    real = os.path.realpath(path or "")
    if real.startswith(root + os.sep) and os.path.isfile(real):
        try:
            os.remove(real)
        except OSError:
            pass


def work(store, cfg, now, voice=None, picture=None, rows=None, limit=JOBS_PER_RUN):
    """Read up to `limit` pending files, oldest first. Returns {"done", "empty", "failed", "skipped"} counts.
    `voice(path, cfg)` and `picture(path, cfg)` -> (state, text) are injectable."""
    voice, picture = voice or read_voice, picture or read_picture
    counts = {"done": 0, "empty": 0, "failed": 0, "skipped": 0}
    for chat_id, message_id, kind, file, at in pending(store, cfg, now, rows)[:limit]:
        t0 = time.time()
        if not eligible(store, cfg, "wa:" + chat_id, now):
            state, text = "skipped", None
        elif not file or not os.path.isfile(file):
            state, text = "failed", None
        else:
            try:
                state, text = (voice if kind in VOICE else picture)(file, cfg)
            except Exception:   # a crashed or timed-out model is a failed reading, never a stuck queue
                state, text = "failed", None
        model = None if state == "skipped" else ("stt" if kind in VOICE else cfg.get("media_vision_model") or VISION_MODEL)
        with store._lock:
            store._db.execute("INSERT OR REPLACE INTO media_text(chat_id, message_id, kind, state, text, model, seconds, "
                              "at) VALUES(?,?,?,?,?,?,?,?)",
                              (chat_id, message_id, kind, state, _clean(text) if text else None, model,
                               int(time.time() - t0), int(time.time())))
            store._db.commit()
        _remove(file, cfg)
        counts[state] = counts.get(state, 0) + 1
    return counts


# --- the detached worker ---

def _lock_path():
    return os.path.join(STATE_DIR, "media.lock")


def worker_running(now):
    """True while a worker process holds the lock (a lock older than LOCK_MAX or of a dead process is stale)."""
    try:
        with open(_lock_path()) as f:
            pid, at = [int(x) for x in f.read().split()[:2]]
    except (OSError, ValueError):
        return False
    if now - at > LOCK_MAX:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def on_tick(store, cfg, secrets, now, spawn=None):
    """Start one detached worker when files wait and none is running. The hub's tick never runs a model itself."""
    if not cfg.get("calendar_only") or cfg.get("media_off"):
        return None
    waiting = len(pending(store, cfg, now))
    if not waiting:
        return None
    if worker_running(now):
        return {"waiting": waiting, "worker": "running"}
    spawn = spawn or _spawn
    spawn()
    return {"waiting": waiting, "worker": "started"}


def _spawn():
    logs = os.path.join(STATE_DIR, "logs")
    os.makedirs(logs, exist_ok=True)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(logs, "media.log"), "ab") as log:
        subprocess.Popen([sys.executable, "-m", "mac_hub.media", "work"], cwd=root, stdin=subprocess.DEVNULL,
                         stdout=log, stderr=subprocess.STDOUT, start_new_session=True)


def health(store, now):
    _ready(store)
    with store._lock:
        rows = store._db.execute("SELECT state, COUNT(*), MAX(at) FROM media_text WHERE at>=? GROUP BY state",
                                 (now - 86400,)).fetchall()
    return {"last_day": {s: n for s, n, _ in rows}, "last_read_at": max([a for _, _, a in rows] or [None]),
            "worker_running": worker_running(now)}


def main(argv=None):
    """python3 -m mac_hub.media work: read the waiting files once, under the lock, and exit."""
    from . import config
    from .store import Store
    argv = sys.argv[1:] if argv is None else argv
    if argv != ["work"]:
        print("usage: python3 -m mac_hub.media work", file=sys.stderr)
        return 2
    now = int(time.time())
    if worker_running(now):
        return 0
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(_lock_path(), "w") as f:
        f.write("%d %d\n" % (os.getpid(), now))
    try:
        store, cfg = Store(os.path.join(STATE_DIR, "state.sqlite")), config.load()
        counts = work(store, cfg, now)
        print(json.dumps({"at": now, "read": counts}))   # counts only: never a transcript or a description
    finally:
        try:
            os.remove(_lock_path())
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
