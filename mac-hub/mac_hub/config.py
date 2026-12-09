"""Config and secrets files for the Mac hub (stdlib only)."""
import copy
import json
import os

DEFAULTS = {
    "state_db": "~/.mac-hub/state.sqlite",
    "bridge_db": "~/whatsapp-bridge/.data/bridge.sqlite",
    "batch_minutes": 15,
    "overlap_minutes": 60,
    "redeliver_minutes": 30,
    "max_msgs_per_chat": 40,
    # A batch holds at most this many keys and this many characters of message/mail/event text (the rest waits for
    # the next batch); each message text is cut to 2000 characters. After max_offers offers (claims and accepted
    # wake fires both count) without an ack the batch is marked failed (see health()["failed_batches"], with
    # reason and retries); it is never fired again, and only claimed again through failed_retries.
    "max_keys_per_batch": 25,
    "max_batch_chars": 60000,
    "max_offers": 3,
    # H2 (2026-11-11): a failed batch is claimed again by the next wake's get_batch once its failure is
    # redeliver_minutes old, at most this many times (one offer each), and never wakes the Heartbeat by itself.
    "failed_retries": 2,
    # A source's first good poll stores what it sees as already handled (no batch from the history at install).
    "baseline_on_first_poll": True,
    "max_fires_per_hour": 20,
    # The poller never fires one task twice within this many seconds, whatever the backlog (2026-11-10: a backlog of
    # batches woke the Heartbeat once a minute). A refusal records nothing and does not count toward the hourly cap.
    "min_fire_gap_seconds": 900,
    "port": 8791,
    # Per calendar: its id and the extra environment its fetch needs (the Corp calendar needs its own gws config dir).
    "calendars": {
        "personal": {"calendar_id": "primary", "env": {}},
        "corp": {"calendar_id": "owner@corp.example", "env": {"GOOGLE_WORKSPACE_CLI_CONFIG_DIR": "~/.config/gws-corp"}},
    },
    "calendar_days": 14,
    # Set on the Mac (never in the repo): chat ids that are Zohar's private chats, the owner's mail address, and the
    # family group's id ("Family group"), for the track modules' guards.
    "zohar_chat_ids": [],
    # Owner 2026-11-18: true opens Zohar's private chat to the WhatsApp -> calendar listener, for HIS calendar only
    # (wa_events.py). Everything else about Zohar stays closed.
    "zohar_in_listener": False,
    "owner_mail": None,
    "family_group_id": None,
}


def opt(cfg, key):
    """cfg[key], or its default when a (test or partial) config leaves it out."""
    return cfg.get(key, DEFAULTS[key])


def load(path="~/.mac-hub/config.json"):
    """The defaults, with the top-level keys of the file at `path` laid over them (a missing file is fine)."""
    cfg = copy.deepcopy(DEFAULTS)
    p = os.path.expanduser(path)
    if os.path.exists(p):
        with open(p) as f:
            cfg.update(json.load(f))
    return cfg


def secrets(path="~/.mac-hub/secrets.json"):
    """The secrets file as a dict. {} when it doesn't exist; PermissionError unless its mode is exactly 0600."""
    p = os.path.expanduser(path)
    if not os.path.exists(p):
        return {}
    mode = os.stat(p).st_mode & 0o777
    if mode != 0o600:
        raise PermissionError(f"{p} must be mode 0600, not {mode:04o}")
    with open(p) as f:
        return json.load(f)
