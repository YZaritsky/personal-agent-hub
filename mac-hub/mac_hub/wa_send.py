"""The ONE WhatsApp send adapter of the Mac hub (Track C). `grant_send` (meetup grants) and Track B's
`hub_send_approved` both send through `send(chat_id, text, ...)`; every hub guard (window, words, grants, proposals)
lives in the caller. This module only runs the send through Hermes's own WhatsApp guard CLI, the real send path on
the owner's Mac (read from his machine 2026-11-10 14:28), exactly as the Hermes bridge's `whatsapp_send` does:
`wa_chat_access.py open <name> --mode autonomous --chat ... --hours 1 --max-msgs 1`, then `send <name> <text>`,
then `read <name> 3` (read-back), and always `stop <name>`. The node bridge (MCP, 127.0.0.1:8787) is never called
directly: the guard script stays in front of every send (repo rule: never bypass Hermes's guards).

Two kinds of caller:
  owner_direct=True   the owner approved this exact text (reply.hub_send_approved): an entry is appended to the
                      owner-approved-links file (source "owner-direct via Claude hub_send_approved", valid 3 minutes),
                      which lifts the agents' 08-22 window for that one text.
  owner_direct=False  (default, fail closed) an agent message inside a grant (grants.grant_send): NO entry, so the
                      bridge's own 08-22 window applies; `purpose` is the grant's purpose.

Config keys (cfg.get, defaults here): wa_python (newest ~/.hermes/tools/python-3.14.7*/bin/python3),
wa_access_script (~/.hermes/scripts/wa_chat_access.py), wa_owner_links (~/whatsapp-bridge/.data/owner-approved-links.json).
A missing python or script is an error and nothing is sent or written.

send(chat_id, text, cfg=None, post=None, *, owner_direct=False, purpose=None, run=None, now=None) -> dict.
It NEVER raises, never retries, and never logs the text.
  {"ok": True, "read_back_confirmed": bool}   the guard accepted the send; the read-back saw the text (or not)
  {"ok": False, "error": "<reason>"}          definitely NOT sent (bad input, missing tools, grant not opened, the
                                              guard refused): the caller may retry
  {"ok": False, "uncertain": True, "error": "<reason>"}
                                              rc 3 (locked until Hermes reconciles it), a timeout or a crash during the
                                              send: the message may have gone out; the caller must NEVER resend it
`run(argv, timeout) -> (rc, stdout, stderr)` is the injectable runner (tests never start a subprocess); it may raise.
`post` (the old HTTP transport, removed 2026-11-10) is refused if given, so no caller believes it is stubbing a send.
"""
import glob
import json
import os
import secrets
import subprocess
import time

TIMEOUT = 180
MAX_TEXT = 4000
LINK_TTL = 180
OWNER_PURPOSE = "One reply the owner approved in Claude"
OWNER_SOURCE = "owner-direct via Claude hub_send_approved"
DEFAULT_PURPOSE = "One message in a meetup grant"


def subprocess_run(argv, timeout):
    """(rc, stdout, stderr); raises subprocess.TimeoutExpired / OSError."""
    p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


def _paths(cfg):
    py = cfg.get("wa_python")
    if not py:
        found = sorted(glob.glob(os.path.expanduser("~/.hermes/tools/python-3.14.7*/bin/python3")))
        py = found[-1] if found else None
    script = cfg.get("wa_access_script") or os.path.expanduser("~/.hermes/scripts/wa_chat_access.py")
    links = os.path.expanduser(cfg.get("wa_owner_links") or "~/whatsapp-bridge/.data/owner-approved-links.json")
    return py, os.path.expanduser(script), links


def _iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def _add_owner_link(path, chat_id, text, now):
    """Append the owner-approved entry, pruning expired ones; atomic (temp + rename), mode 0600."""
    try:
        with open(path) as f:
            lst = json.load(f)
        if not isinstance(lst, list):
            lst = []
    except (OSError, ValueError):
        lst = []
    keep = [e for e in lst if isinstance(e, dict) and str(e.get("expires", "")) > _iso(now)]
    keep.append({"chat": chat_id, "text": text, "expires": _iso(now + LINK_TTL), "source": OWNER_SOURCE})
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.%s.tmp" % (path, secrets.token_hex(4))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(keep, f, ensure_ascii=False)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


REFUSED_RCS = (1, 2)   # wa_chat_access.py send: refused by its guard; 3 = locked/uncertain


def send(chat_id, text, cfg=None, post=None, *, owner_direct=False, purpose=None, run=None, now=None):
    if post is not None:
        return {"ok": False, "error": "the HTTP transport was removed; sends go through the Hermes guard CLI"}
    if not isinstance(chat_id, str) or not chat_id.strip() or not isinstance(text, str) or not text.strip():
        return {"ok": False, "error": "chat_id and text are required"}
    if len(text) > MAX_TEXT:
        return {"ok": False, "error": "text too long"}
    if chat_id.lstrip().startswith("-") or text.lstrip().startswith("-") or str(purpose or "").lstrip().startswith("-"):
        return {"ok": False, "error": "chat_id, text and purpose may not start with '-' (CLI option): nothing sent"}
    if cfg is None:
        from . import config
        cfg = config.load()
    py, script, links = _paths(cfg)
    if not py or not os.path.isfile(py):
        return {"ok": False, "error": "wa_python not found: nothing sent"}
    if not os.path.isfile(script):
        return {"ok": False, "error": "wa_access_script not found: nothing sent"}
    run = run or subprocess_run
    now = time.time() if now is None else now
    if owner_direct is True:
        purpose = OWNER_PURPOSE
        try:
            _add_owner_link(links, chat_id, text, now)
        except Exception as e:
            return {"ok": False, "error": "could not write the owner-approved link: " + type(e).__name__}
    else:
        purpose = " ".join(str(purpose or DEFAULT_PURPOSE).split())[:300]
    name = "claude-" + secrets.token_hex(4)
    base = [py, script]
    try:
        rc, o, e = run(base + ["open", name, "--mode", "autonomous", "--chat", chat_id, "--display", chat_id,
                               "--purpose", purpose, "--hours", "1", "--max-msgs", "1"], TIMEOUT)
    except Exception as ex:
        return {"ok": False, "error": "could not open a one-message grant: " + type(ex).__name__}
    if rc:
        return {"ok": False, "error": "could not open a one-message grant: " + _last_line(o, e).replace(text, "...")}
    try:
        try:
            rc, o, e = run(base + ["send", name, text], TIMEOUT)
        except Exception as ex:   # timeout or crash mid-send: the outcome is unknown
            return {"ok": False, "uncertain": True,
                    "error": "delivery uncertain (%s): do not retry" % type(ex).__name__}
        if rc == 3:
            return {"ok": False, "uncertain": True,
                    "error": "delivery uncertain: the send is locked until Hermes reconciles it. Do not retry."}
        if rc in REFUSED_RCS:   # the guard's documented refusals: definitely not sent
            return {"ok": False, "error": "Hermes WhatsApp guard refused: " + str(o or e)[-300:].replace(text, "...")}
        if rc:   # any other exit (crash, signal, unknown code): the outcome is unknown, never retried
            return {"ok": False, "uncertain": True,
                    "error": "delivery uncertain (exit %s): do not retry" % rc}
        try:
            rc2, back, _ = run(base + ["read", name, "3"], TIMEOUT)
            seen = rc2 == 0 and text[:40] in (back or "")
        except Exception:
            seen = False
        return {"ok": True, "read_back_confirmed": bool(seen)}
    finally:
        try:
            run(base + ["stop", name], TIMEOUT)
        except Exception:
            pass


def _last_line(o, e):
    """The guard's own reason: the last non-empty line of its output (a traceback ends with the exception and its
    message, e.g. "RuntimeError: Conversation already owned by another task"), not the middle of the traceback."""
    lines = [ln.strip() for ln in (str(o or "") + "\n" + str(e or "")).splitlines() if ln.strip()]
    return (lines[-1] if lines else "")[-200:]


VOTE_PURPOSE = "One vote in an availability poll"


def vote(chat_id, message_id, options, cfg=None, *, run=None):
    """Vote in one poll through the same Hermes guard CLI as `send`: `open <name> --mode autonomous --chat ...
    --hours 1 --max-msgs 1`, then `vote <name> <message_id> <json list of option names>`, and always `stop <name>`.
    The bridge checks the poll itself (a poll of that chat, the names are its options, he has not voted). Same
    result shape as `send`; it never raises, never retries, and no free text reaches WhatsApp."""
    if not isinstance(chat_id, str) or not chat_id.strip() or not isinstance(message_id, str) or not message_id.strip():
        return {"ok": False, "error": "chat_id and message_id are required"}
    if not isinstance(options, list) or not options or not all(isinstance(o, str) and o for o in options):
        return {"ok": False, "error": "options is a list of option names"}
    if chat_id.lstrip().startswith("-") or message_id.lstrip().startswith("-"):
        return {"ok": False, "error": "chat_id and message_id may not start with '-' (CLI option): nothing sent"}
    if cfg is None:
        from . import config
        cfg = config.load()
    py, script, _ = _paths(cfg)
    if not py or not os.path.isfile(py):
        return {"ok": False, "error": "wa_python not found: nothing sent"}
    if not os.path.isfile(script):
        return {"ok": False, "error": "wa_access_script not found: nothing sent"}
    run = run or subprocess_run
    name = "claude-" + secrets.token_hex(4)
    base = [py, script]
    try:
        rc, o, e = run(base + ["open", name, "--mode", "autonomous", "--chat", chat_id, "--display", chat_id,
                               "--purpose", VOTE_PURPOSE, "--hours", "1", "--max-msgs", "1"], TIMEOUT)
    except Exception as ex:
        return {"ok": False, "error": "could not open a one-vote grant: " + type(ex).__name__}
    if rc:
        return {"ok": False, "error": "could not open a one-vote grant: " + str(o or e)[-300:]}
    try:
        try:
            rc, o, e = run(base + ["vote", name, message_id, json.dumps(options, ensure_ascii=False)], TIMEOUT)
        except Exception as ex:   # timeout or crash mid-vote: the outcome is unknown
            return {"ok": False, "uncertain": True, "error": "vote uncertain (%s): do not retry" % type(ex).__name__}
        if rc == 3:
            return {"ok": False, "uncertain": True, "error": "vote uncertain: do not retry"}
        if rc in REFUSED_RCS:
            return {"ok": False, "error": "Hermes WhatsApp guard refused: " + str(o or e)[-300:]}
        if rc:
            return {"ok": False, "uncertain": True, "error": "vote uncertain (exit %s): do not retry" % rc}
        return {"ok": True}
    finally:
        try:
            run(base + ["stop", name], TIMEOUT)
        except Exception:
            pass
