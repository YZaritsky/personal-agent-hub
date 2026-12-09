"""Approved replies: Claude registers a drafted reply, and sends it only after the owner said yes in the brief chat.

`hub_propose_reply(chat_id, text, suggestion_ref)` stores the text and returns a proposal id. `hub_send_approved(
proposal_id)` sends THAT stored text, byte for byte; there is no tool that sends free text. Code guards (Ruling 1 of
docs/CLAUDE-ONLY-BUILD-P2-P5.md): a proposal sends at most once, expires after 48 h, is refused for Zohar's private chat
and for a chat with a live meetup grant (the coordinator owns it), and is refused in the first MIN_AGE seconds (a run
cannot propose and send in one breath: fails toward asking). The send itself is an injected `send(chat_id, text)`;
by default it is wa_send.send (Track C). A send whose result is unknown is "uncertain" and is
never retried. The text lives only in state.sqlite, never in a log. Record:
docs/decisions/2026-11-10-approved-replies-claude-sends-with-code-guards.md.
"""
import re
import secrets
from datetime import datetime
from zoneinfo import ZoneInfo

from . import calendars, grants
from .tools import CHAT_ID

TZ = ZoneInfo("Asia/Jerusalem")
TTL = 48 * 3600          # a proposal expires after 48 h
MIN_AGE = 120            # seconds; cfg "reply_min_age_seconds" overrides
MAX_TEXT = 1000
MAX_REF = 100
_CONTROL = re.compile(r"[\x00-\x09\x0b-\x1f\x7f  ]")   # newline (\n) is allowed inside a reply

SCHEMA = """
CREATE TABLE IF NOT EXISTS reply_proposals(
  id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, text TEXT NOT NULL, suggestion_ref TEXT NOT NULL,
  state TEXT NOT NULL, created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL, sent_at INTEGER,
  message_id TEXT, error TEXT);
CREATE INDEX IF NOT EXISTS reply_proposals_chat ON reply_proposals(chat_id, created_at);
"""


def _new_id(store, now):
    stamp = datetime.fromtimestamp(now, TZ).strftime("%Y%m%d%H%M")
    while True:
        pid = "prop_%s_%s" % (stamp, secrets.token_hex(3))
        if store._db.execute("SELECT 1 FROM reply_proposals WHERE id=?", (pid,)).fetchone() is None:
            return pid


def _chat(chat_id):
    c = (chat_id or "").strip() if isinstance(chat_id, str) else ""
    if c.startswith("wa:"):
        c = c[3:]
    if not CHAT_ID.fullmatch(c):
        raise ValueError("chat_id must be a WhatsApp id like 120363000000000000@g.us (from the batch item)")
    return c


def canonical(chat_id):
    """One canonical form of a WhatsApp id: no "wa:" prefix, no leading "+", lower case, "@c.us" read as
    "@s.whatsapp.net". "@lid" and "@g.us" stay as they are."""
    c = (chat_id or "").strip().lower() if isinstance(chat_id, str) else ""
    if c.startswith("wa:"):
        c = c[3:]
    c = c.lstrip("+")
    if c.endswith("@c.us"):
        c = c[:-len("@c.us")] + "@s.whatsapp.net"
    return c


def _variants(canon):
    """The ids the bridge may have used for the same chat."""
    out = [canon]
    if canon.endswith("@s.whatsapp.net"):
        out.append(canon[:-len("@s.whatsapp.net")] + "@c.us")
    return out


def _known(store, canon):
    """(stored id, name) of a chat the hub has seen (a stored item with a chat name), else (None, None)."""
    for v in _variants(canon):
        name = store.chat_name("wa:" + v)
        if name:
            return v, name
    return None, None


def _refuse_if_off_limits(store, cfg, chat_id, now):
    """Returns the stored id of the chat. ValueError for an unknown chat, Zohar's private chat or a live grant.
    Every check fails closed."""
    canon = canonical(chat_id)
    stored, name = _known(store, canon)
    if stored is None:
        raise ValueError("unknown chat: the hub has no stored messages with a name for it; only a chat from the "
                         "batch can get a reply")
    if canon != canonical(cfg.get("family_group_id")):
        zohar = {canonical(x) for x in (cfg.get("zohar_chat_ids") or [])}
        if canon in zohar or calendars._zohar(name):
            raise ValueError("never Zohar's private chat: messages for Zohar go to the family group")
    if any(grants.chat_has_open_grant(store, v, now) for v in _variants(canon)):
        raise ValueError("this chat has an open meetup grant: the meetup coordinator owns it")
    return stored


def propose_reply(store, cfg, chat_id, text, suggestion_ref, now):
    """Register a drafted reply. {"proposal_id", "expires_at"}. The same text for the same chat while a live
    proposal exists returns that proposal."""
    chat_id = _chat(chat_id)
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT:
        raise ValueError("text must be 1-%d characters" % MAX_TEXT)
    if _CONTROL.search(text):
        raise ValueError("text must not hold control characters")
    if not isinstance(suggestion_ref, str) or not 0 < len(suggestion_ref) <= MAX_REF:
        raise ValueError("suggestion_ref must be the suggestion row id (1-%d characters)" % MAX_REF)
    chat_id = _refuse_if_off_limits(store, cfg, chat_id, now)
    with store._lock:
        row = store._db.execute(
            "SELECT id, expires_at FROM reply_proposals WHERE chat_id=? AND text=? AND state='proposed' AND expires_at>?",
            (chat_id, text, now)).fetchone()
        if row:
            return {"proposal_id": row[0], "expires_at": row[1], "reused": True}
        pid = _new_id(store, now)
        store._db.execute(
            "INSERT INTO reply_proposals(id, chat_id, text, suggestion_ref, state, created_at, expires_at) "
            "VALUES(?,?,?,?,?,?,?)", (pid, chat_id, text, suggestion_ref, "proposed", now, now + TTL))
    return {"proposal_id": pid, "expires_at": now + TTL}


def _wa_send(cfg):
    """The default `send(chat_id, text)`: Track C's wa_send.send(chat_id, text, cfg)."""
    from . import wa_send

    def send(chat_id, text):
        return wa_send.send(chat_id, text, cfg, owner_direct=True)   # he approved this exact text
    return send


def send_approved(store, cfg, proposal_id, now, send=None):
    """Send the stored text of `proposal_id` once. {"sent": True, "message_id"?} or ValueError with the reason.
    `send(chat_id, text) -> {"ok": bool, "message_id"?, "uncertain"?, "error"?}`; an exception counts as uncertain."""
    with store._lock:
        row = store._db.execute("SELECT chat_id, text, state, created_at, expires_at FROM reply_proposals WHERE id=?",
                                (proposal_id,)).fetchone()
        if row is None:
            raise ValueError("unknown proposal %r: only a reply registered with hub_propose_reply can be sent" % proposal_id)
        chat_id, text, state, created, expires = row
        if state == "sent":
            raise ValueError("already sent: a proposal sends at most once")
        if state in ("sending", "uncertain"):
            raise ValueError("earlier delivery uncertain: never resent; check the chat before proposing again")
        if state != "proposed":
            raise ValueError("this proposal can no longer be sent (%s); propose the reply again" % state)
        if now >= expires:
            raise ValueError("expired: a proposal is valid for 48 hours; propose the reply again")
        min_age = int(cfg.get("reply_min_age_seconds", MIN_AGE))
        if now - created < min_age:
            raise ValueError("too soon: a reply can be sent %d seconds after it was proposed, after he said yes"
                             % min_age)
        chat_id = _refuse_if_off_limits(store, cfg, chat_id, now)
        send = send or _wa_send(cfg)
        # The intent is stored before the send: if the process dies mid-send the state stays "sending" (never resent).
        if store._db.execute("UPDATE reply_proposals SET state='sending' WHERE id=? AND state='proposed'",
                             (proposal_id,)).rowcount != 1:
            raise ValueError("already being sent")
    try:
        res = send(chat_id, text)
    except Exception as e:
        _finish(store, proposal_id, "uncertain", now, error=type(e).__name__)
        raise ValueError("earlier delivery uncertain: the send raised %s; never resent" % type(e).__name__)
    res = res if isinstance(res, dict) else {}
    if res.get("ok"):
        _finish(store, proposal_id, "sent", now, message_id=res.get("message_id"))
        out = {"sent": True, "proposal_id": proposal_id}
        if res.get("message_id"):
            out["message_id"] = res["message_id"]
        return out
    if res.get("uncertain"):
        _finish(store, proposal_id, "uncertain", now, error="uncertain")
        raise ValueError("earlier delivery uncertain: never resent; check the chat before proposing again")
    _finish(store, proposal_id, "failed", now, error=str(res.get("error") or "send failed")[:200])
    raise ValueError("the send failed and nothing was delivered; propose the reply again to retry")


def _finish(store, proposal_id, state, now, message_id=None, error=None):
    with store._lock:
        store._db.execute("UPDATE reply_proposals SET state=?, sent_at=?, message_id=?, error=? WHERE id=?",
                          (state, now if state == "sent" else None, message_id, error, proposal_id))


def health(store, now):
    with store._lock:
        rows = dict(store._db.execute("SELECT state, COUNT(*) FROM reply_proposals WHERE created_at>? GROUP BY state",
                                      (now - 7 * 86400,)))
    return {"last_7_days": rows}


# --- tools ---

def tool_propose(hub, args):
    return propose_reply(hub.store, hub.cfg, args["chat_id"], args["text"], args["suggestion_ref"], hub.now())


def tool_send(hub, args):
    if hub.cfg.get("receipts") is True:   # 2026-12-06 (security review): a message to another person needs an approval
        # the hub can verify itself: his own 👍 on the draft in his WhatsApp chat. A "yes" in the Claude app cannot be
        # verified by the hub (it never sees his messages there), so it never sends.
        raise ValueError("a message to another person is sent only after his 👍 on the draft in his own WhatsApp chat; "
                         "ask him to react there")
    return send_approved(hub.store, hub.cfg, args["proposal_id"], hub.now())


TOOLS = [
    {"name": "propose_reply", "hub_name": "hub_propose_reply",
     "description": "Mac hub: register ONE drafted WhatsApp reply (chat_id = the batch item's whatsapp_id, text in "
                    "his own voice, suggestion_ref = one short sentence: why this reply, under 100 characters). "
                    "Returns proposal_id. Nothing is sent: the hub shows it to him in his own WhatsApp chat and sends "
                    "it only when he reacts with a thumbs-up. Refused for Zohar's private chat and for a chat with an "
                    "open meetup grant; a group reply is never sent.",
     "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
     "inputSchema": {"type": "object", "required": ["chat_id", "text", "suggestion_ref"],
                     "additionalProperties": False,
                     "properties": {"chat_id": {"type": "string"}, "text": {"type": "string"},
                                    "suggestion_ref": {"type": "string"}}},
     "fn": tool_propose},
    {"name": "send_approved", "hub_name": "hub_send_approved",
     "description": "Mac hub: send a reply the owner approved, by proposal_id. It sends the text the hub stored at "
                    "propose time, unchanged, at most once, within 48 hours, and not in the first two minutes. "
                    "There is no tool that sends other text. Call it only after he said yes in this chat; an "
                    "edited reply needs a new hub_propose_reply first.",
     "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False,
                     "openWorldHint": True},
     "inputSchema": {"type": "object", "required": ["proposal_id"], "additionalProperties": False,
                     "properties": {"proposal_id": {"type": "string"}}},
     "fn": tool_send},
]
