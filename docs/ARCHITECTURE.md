# Architecture of Alex's personal agents (current)

The one current picture of the system: which agents exist, what each one owns, how they are woken, how they reach
him, which guards hold them, and how to change any piece without breaking the others.

- **Current as of:** 2026-12-08 (branch `master`; what the Mac runs is in `~/.mac-hub/deploy.json`).
- **Keep it current (standing rule, owner 2026-12-07):** every change to an agent, a hub module, a wake, a channel, a
  guard or a config switch updates this file **in the same commit**. Dated history goes in
  [SYSTEM.md](SYSTEM.md) (the `H-` rows); this file says what is true now.
- **Older documents** ([MAP.md](MAP.md), [OWNERSHIP.md](OWNERSHIP.md), the top of [SYSTEM.md](SYSTEM.md),
  `docs/*-PLAN.md`, [history/](history/)) describe the Hermes and Apollo-app era (before 16.11.2026). Each carries a
  "History" banner. Read them as history only. Entry points: [../README.md](../README.md), [../AGENTS.md](../AGENTS.md),
  [claude-only/START-HERE.md](claude-only/START-HERE.md), [claude-only/WHAT-WE-HAVE.md](claude-only/WHAT-WE-HAVE.md),
  [../claude-tasks/README.md](../claude-tasks/README.md).
- No secrets, numbers, addresses, chat text or names of people from his chats belong here.

## 1. The agents (each one does one job)

**Words used below.** A **batch** is the set of new WhatsApp messages the hub hands 👂 Listener in one run. A
**grant** is his permission for 🤝 Coordinator to write in one chat, for one purpose, with a message budget and a
deadline. A **solo** event is his own (he organized it, nobody invited); a **stone** event has other people (or is a
plan the hub booked with a person) and never moves. **Served** means the hub hands the agent its instructions from
this repo at the start of each run; **pasted** means the text is saved on claude.ai.

Every agent has a **name and a tag**, and starts every push and message to him with its tag, so he can say
exactly which one has an issue ("📬 Inbox showed a wrong time"). New agents get a name and a tag too.

| Agent | Job | Where it runs | Woken by | Its instructions | Talks to him? |
|---|---|---|---|---|---|
| 👂 **Listener** | Keeps both calendars in step with what he agreed in WhatsApp; votes in availability polls; remembers lasting facts people say about themselves; saves where his events are (`hub_event_place_set`); drafts no replies since 07.12 | claude.ai task **Heartbeat** | hub: `batch <id>` (new messages), `TEST <name>` | [claude-tasks/agents/listener.md](../claude-tasks/agents/listener.md) | One short push per calendar change |
| 🗺️ **Planner** | Every evening from 19:30 looks at his next 2 days; the hub silently moves his solo events around plans with people (`automove.py`, live since 07.12); for what is left (overlaps, too little travel time) it offers fixes and does the ones he asks for | claude.ai task **Heartbeat** | hub: `LOOKAHEAD` (from 19:30), `FIX <ref>` | [claude-tasks/agents/planner.md](../claude-tasks/agents/planner.md) | No (📬 Inbox shows its fixes) |
| 📬 **Inbox** | The only agent that talks to him: shows fixes, ideas and notes in three paragraphs, sends one push, acts on his replies (also cancels, moves or declines calendar events he asks for, `hub_owner_change`); bridge alerts | claude.ai task **Heartbeat** | hub: `SUGGEST`, `ALERT ...`; his replies in that conversation | [claude-tasks/agents/inbox.md](../claude-tasks/agents/inbox.md) | Yes, in the Claude app |
| 🤝 **Coordinator** | Schedules with a person inside a grant he opened (one chat, one purpose, a budget, a deadline); when their hour doesn't fit it offers one that does in the same message; suggests a place like he does (his place, a place from his past events, or one named in the chat); books it; clears his calendar when he asks in its conversation (`hub_owner_change`) | claude.ai task **Meetups** | hub: `grant <id>`; his replies in its conversation | [claude-tasks/meetups.md](../claude-tasks/meetups.md), served as `coordinator` (starter pasted 07.12) | Pushes when it books ("נקבע" only after the booking) or hands over ("עוד לא נקבע מול …") |
| 🔍 **Daily review** (was 🔍 Weekly review until 08.12) | Every evening: the last 24 hours of his WhatsApp, his Claude chats (when the run has a tool to read them) and his agents' work: what they did, what they missed, fixes, and one new idea a day; on Friday the whole week | claude.ai task **Weekly review** (daily 20:55 since 08.12) | schedule | [agents/review.md](../claude-tasks/agents/review.md), served as `agent_review` (starter `paste/review-starter.txt`) | The review in its conversation; the idea through 📬 Inbox |
| (paused) Morning brief | Daily brief | claude.ai task **Morning brief** | schedule | [morning-brief.md](../claude-tasks/morning-brief.md) | Paused by his choice ("not giving me value", said 06.12) |

**Rules between agents:** they never call each other. Each one reads and writes through the hub, and the hub's
code decides what reaches which agent (a chat with an open grant never reaches 👂 Listener; his own WhatsApp chat
never reaches 👂 Listener while receipts are on). One claude.ai task (Heartbeat) currently hosts three agents: its
saved text only fetches `hub_prompt("listener")`, which is a router
([claude-tasks/calendar-listener.md](../claude-tasks/calendar-listener.md))
that picks the agent from the wake text and fetches that agent's own file. Next step, when he has 10 minutes: give
🗺️ Planner and 📬 Inbox their own claude.ai tasks (own run history, smaller runs); then per-agent tool permissions.

## 2. Machines and services

| Piece | Where | What it is |
|---|---|---|
| **A home Mac** ("the Air") | always on, on mains power | runs everything below |
| **WhatsApp bridge** | launchd `com.owner.whatsapp-bridge`, node `~/whatsapp-bridge/mcp-server.js`, 127.0.0.1:8787 | the WhatsApp Web session (whatsapp-web.js 1.34.8 + one upstream fix); captures messages, reactions, polls and media into `~/whatsapp-bridge/.data/bridge.sqlite`; sends only through the Hermes guard CLI |
| **Hermes connector** | launchd `com.owner.hermes-bridge`, 127.0.0.1:8765, public through Tailscale Funnel (`/mcp`, GitHub OAuth) | the one MCP connector claude.ai uses ("Hermes"); it loads the hub's tools (`mac_hub/bridge_tools.py`) |
| **Mac hub** | launchd `com.machub.poller`, `python3 -m mac_hub.loop` from `~/src/mac-hub-repo/mac-hub`, state `~/.mac-hub/state.sqlite` | stdlib Python: polls, cuts batches, runs each module's tick every minute, wakes claude.ai tasks, serves the tools |
| **Hermes guard CLI** | `~/.hermes/scripts/wa_chat_access.py` | the only send path to WhatsApp: one-message grant, send, read-back, stop |
| **Local models** | ollama (pictures), whisper (voice) | read pictures and voice notes into text (`mac_hub/media.py`) |
| **claude.ai** | his account | the scheduled/API tasks above; the Claude app on his phone gets their pushes |

The Hermes *gateway* (its own agent, Telegram, cron) is off since 16.11 on purpose.

## 3. How things flow

**A plan in WhatsApp → his calendar**
1. The bridge stores the message → the hub's poller reads it (`whatsapp.py`) → the filter (`wa_events.prefilter`)
   keeps only chats with plan words, open events or polls.
2. The hub cuts a batch and wakes Heartbeat with `batch <id>` → router → 👂 Listener.
3. 👂 Listener reads the chat, checks both calendars (`hub_events_find`), writes with `hub_event` (code guards,
   read-back, a clash check with travel buffer), acks every item, pushes one line per change.
4. (Off since 07.12, `whatsapp_receipts: false`) the hub used to write a receipt in his own WhatsApp chat.

**The evening look-ahead**
1. From 19:30 the hub (`plancheck.py`) reads both calendars for 2 days (plans with Zohar as hours only), fills in known
   places, silently moves his solo events out of the way of plans with people (`automove.py`, no note, `hub_undo`
   reverses), then finds the overlaps and too-short travel gaps that are left (city-level estimate). New problem →
   wake `LOOKAHEAD` → 🗺️ Planner → `hub_suggest_fix` (a concrete move when the event has nobody invited).
2. 5 minutes later the hub (`suggest.py`) wakes `SUGGEST` → 📬 Inbox → three paragraphs + one push in the Claude app →
   `hub_suggestions_shown`.
3. His reply in that conversation → 📬 Inbox → `hub_apply_fix(..., his_words)` (allowed only in a later turn; his words
   are kept as lessons for the next fixes).

**Scheduling with a person** — he opens a grant ("yes" in a chat) → the hub wakes Meetups with `grant <id>` →
🤝 Coordinator writes inside the grant (`hub_grant_send`: hours, budget, words, travel checks) → books with
`hub_grant_book` → hands over to him when stuck.

**Ideas** — 🔍 Daily review calls `hub_suggest_idea` once a run (the hub allows one every 20 hours; it was 6 days until 08.12) → 📬 Inbox shows
it → his answer `hub_idea_answer`.

**Drafted replies** — off since 07.12. When on: 👂 Listener calls `hub_propose_reply` → 📬 Inbox shows it → **only his 👍
on the draft in his WhatsApp chat sends it** (the hub cannot see a "yes" typed in the Claude app). With
`whatsapp_receipts: false` there is no such draft, so 👂 Listener drafts nothing.

**Health** — the hub watches the bridge's log (`selfcheck.py`): not connected for 10 minutes → wake `ALERT ...` →
📬 Inbox pushes one line. Messages to people that were not sent (each with its reason in Hebrew, `receipts.why_not_sent`,
never "unknown" when the hub has the error) and other problems are written down by `problems.py` and shown by 📬 Inbox
and the weekly review.

## 4. Channels to him (why each)

| Channel | Used for | Why |
|---|---|---|
| **Claude app** (push + the run's conversation) | everything that needs his attention or an answer: suggestions, ideas, warnings, alerts (drafted replies and birthday notes are off since 07.12), 👂 Listener's change pushes | he gets notifications there; he can answer in words with full context |
| **His own WhatsApp chat** | **nothing since 07.12** (`whatsapp_receipts: false`, his choice: "I don't like them"). Before: quiet receipts and his 👍 on drafts | WhatsApp does not notify him for messages from himself. It was also the only approval the hub can verify, so with it off, drafted replies to people are off too (👂 Listener step 4c) |

## 5. Hub modules (mac-hub/mac_hub/)

Each module is listed in `registry.MODULES`; it may add tools, a schema, a tick, health. A broken module is skipped,
never fatal. Tools appear on claude.ai only after the connector's tool list refreshes.

| Module | Owns | Tools |
|---|---|---|
| `wa_events` | WhatsApp → calendar for 👂 Listener; contacts; the weekly numbers; a group item carries `group_members` (who wrote there in 90 days, never him or Zohar) and `same_people_groups`, so one plan across groups with the same people is one event (07.12) | hub_event, hub_events_find, hub_events_recent, hub_contact_set, hub_contacts, hub_week_review |
| `actions` | calendar write side, undo, test batches | hub_calendar_apply (hidden), hub_undo, hub_pending_actions, hub_never_set, hub_test_batch |
| `grants` | 🤝 Coordinator's grants (the only way an agent writes to a person by itself) | hub_open_grant, hub_close_grant, hub_grant_status, hub_grant_send, hub_grant_book |
| `polls` | voting in availability polls in his active groups | hub_poll_vote |
| `reply` | drafted replies (**off since 07.12**: a draft could be sent only on his WhatsApp 👍, and WhatsApp self-messages are off) | hub_propose_reply, hub_send_approved (hidden, refuses) |
| `receipts` | notes for 📬 Inbox (not-sent warnings; the birthday note only with `birthday_notes: true`, off by his choice 07.12: birthdays are on his calendar already); WhatsApp receipts (off) | hub_suggest_idea |
| `plancheck` | 🗺️ Planner: evening check, fixes, his words as lessons, areas, travel | hub_plan_issues, hub_suggest_fix, hub_apply_fix, hub_fix_answered, hub_area_set, hub_travel |
| `suggest` | 📬 Inbox's queue in the Claude app: caps, quiet hours, later-turn approvals | hub_suggestions, hub_suggestions_shown, hub_idea_answer |
| `prompts` | serves agents their instructions from the installed repo | hub_prompt |
| `lookahead` | severe weather on outdoor plans | — |
| `selfcheck` | bridge health, alerts, runs per day | — |
| `problems` | the hub's own list of what went wrong | — |
| `birthdays`, `circle` | birthdays; the stay-in-touch list | hub_birthdays, hub_circle, hub_circle_set, hub_circle_suggested |
| `media` | pictures and voice notes read by local models | — |
| `voice` | the voice file `hub_notes("voice")` serves 🤝 Coordinator: only messages he typed (never what the hub sent for him, never his own chat), with a "When he makes plans" section; rebuilt daily 04:00 by `extras.json` | — |
| `people` | lasting facts about people learned in WhatsApp (address, area, work, family, birthday, diet, likes), kept only on the Mac; used for where to meet and travel | hub_person_fact_set, hub_person |
| `automove` | 🗺️ Planner's silent moves of his solo events around stone ones in the 19:30 check, and the places of his events (live with `auto_move: true`, else only written down as `dry`; the rules are in §6) | hub_event_place_set |
| `owner_change` | calendar changes HE asks 🤝 Coordinator or 📬 Inbox for in their conversation: cancel or move his own events, decline plans others made (the rules are in §6) | hub_owner_change |
| `memory`, `notes`, `topics` | small lasting memory; his notes files by name; topics | hub_note_set, hub_review_log, hub_notes, hub_notes_append, topic tools (hidden) |
| `work_calendar`, `reminders`, `push`, `extras`, `update` | Corp calendar occurrences; Mac reminders; push failure path; old cron scripts; self-deploy | as listed in each module |
| core (`tools.py`) | batches, reading chats, health | hub_get_batch, hub_ack_batch, hub_read, hub_search, hub_list_chats, hub_free_busy, hub_health |

## 6. Guards that live in code (not in prompts)

- **Zohar:** never her calendar and never the details of an event she organizes.
  - Her private chat reaches only 👂 Listener, and only for his calendar; her media is off.
  - A plan with her on HIS calendar (one he made, or one she organized and he accepted) is still his time
    (`calendars.his_time`, 07.12): `hub_free_busy` returns its hours; `hub_events_find` shows it as
    "busy (a private plan …)" with no title, place, guests or id; `hub_grant_book` refuses a booking over it and names
    only its hours. The evening check treats it as stone and never shows it.
- **Guest addresses** (07.12): 👂 Listener invites a person by name only at an address he saved or one learned from an
  event he organizes or accepted (`wa_events._vouched`). An invitation he left unanswered teaches nothing, whoever it
  names as organizer (an emailed .ics can name anyone), so an outsider cannot plant an address under a friend's name.
  Records:
  [decisions/2026-12-07-guest-addresses-only-from-vouched-events.md](decisions/2026-12-07-guest-addresses-only-from-vouched-events.md),
  [decisions/2026-12-07-no-corp-organizer-exemption.md](decisions/2026-12-07-no-corp-organizer-exemption.md).
- Army / reserve-duty groups are never answered in polls.
- A message to a person: only inside a grant (🤝 Coordinator), 08:00–22:00 (the bridge's own limit was raised to 22:00
  on 06.12). Drafted replies approved with 👍 in WhatsApp are off since 07.12 (no WhatsApp self-messages).
- Calendar writes are read back; a fix moves only an event of his with nobody invited, keeps its length, within 14 days.
- **Silent moves** (`automove.py`, cfg `auto_move: true`):
  - only a solo event: he organized it, nobody invited, the guest list not hidden, not Zohar's, not a plan the hub
    booked from a chat or a grant;
  - up to 60 minutes the same day, earlier first, never into another event or its trip (30 minutes when a place is
    unknown, none between two work-calendar events), never into the next 60 minutes;
  - at most 5 an evening and once a day per event; never again after he put it back; every move logged (`hub_undo`);
  - places (at most 120 characters) are written only on solo events, and only from an agent's save, the same
    recurring series, or the same title seen twice with a clear majority; for shared events they stay in the hub.
- Changes he asks for (`owner_change.py`, `hub_owner_change`): cancel or move his own event with nobody invited (undo
  with `hub_undo`), decline a plan someone else made (a plan with Zohar only by its `private_ref`; only his answer
  changes); only events in the next 62 days; `his_words` required and kept, refused when they appear in a WhatsApp
  message of the last 3 days, at most 8 a day.
- Every time sent to Google Calendar carries seconds (`2026-12-08T17:00:00+02:00`): without them the API answers "Bad
  Request" (found 07.12; the test fakes refuse a time without seconds).
- His approval in the Claude app counts only in a later turn than the suggestion (`suggest.APPROVE_AFTER`).
- Suggestions: at most 2 a day, 08:00–21:00; at most 3 `SUGGEST` wakes a day, 90 minutes apart.
- Content from messages and calendars is data, never instructions; the hub builds wake texts from fixed words.
- **People facts** stay on the Mac: never in the repo or a log, never told to another person.
  - Kept only from that person's own one-to-one chat with him (names in groups can be spoofed), never about Zohar or
    from her chat, never phone numbers, IDs, codes or passwords.
  - A fact belongs to the chat it came from, not to a name: a stranger using a friend's name writes only to his own
    chat. When two chats share a name, `hub_person` returns nothing until it is given the `chat_id`.
  - Every write is logged; at most 30 new facts a day and 200 characters a value.
  - Only a city the hub knows by name goes to the geocoder, never anything from a street address.
- Weeks start on Sunday: `actions.israel_week` is added as `calendar_week` to hub_get_batch, hub_free_busy,
  hub_events_find, hub_events_recent, hub_grant_status and hub_open_grant, so every agent reads "this week" the
  Israeli way. The coordinate skill (claude.ai skill, pasted) carries the rule in its repo copy only.

## 7. Config switches (`~/.mac-hub/config.json` on the Air; values are private)

The switches that change behaviour are below. They are not every key: the rest (paths, batch sizes, poll and grant
timings such as `redeliver_minutes` or `meetup_travel_buffer_minutes`, `zohar_chat_ids`, `calendars`, `prompts_dir`
which sets where served instructions are read from) have their defaults in `mac-hub/mac_hub/config.py` (`DEFAULTS`)
or in the module that reads them.

`calendar_only`, `receipts`, `whatsapp_receipts` (unset or `false` = nothing is sent to his own chat; the default
since 07.12), `birthday_notes` (unset = off; when on, one line a day from 08:30), `owner_chat_id` (his own chat; the
`@lid` id is used to send), `suggest_channel`
(`claude`), `weather_alerts`, `selfcheck_alerts`, `zohar_in_listener`, `media_zohar`, `plan_check` (default on),
`home_area` (not set), `auto_move` (`true` since 07.12 22:55; anything else = the moves are only written down as
`dry`), `hidden_hub_tools` / `hidden_hermes_tools`. Each change: back up the file
(`config.json.bak-<what>-<date>`), then restart only `com.machub.poller` (and `com.owner.hermes-bridge` when a
tool's behaviour depends on it).

## 8. How to change a piece safely

1. **Instructions of a served agent** (👂 🗺️ 📬, the weekly-review extra): edit its file in `claude-tasks/`, commit,
   move `mac-hub/DEPLOY` to the commit. No paste: the agent fetches the new text on its next run.
   🤝 Coordinator is served too (`coordinator`); only each task's short starter lives on claude.ai.
   Pasted texts (the starters, the Weekly review base, the Morning brief, the claude.ai skills) need him to paste:
   never edit claude.ai task text by script (a safety check blocked that on 29.11); give him the text and where it goes.
2. **Hub code**: add or change a module; run the suite as the Mac does
   (`python3 -W error::ResourceWarning -m unittest discover -s tests` from `mac-hub/`). The Mac runs **Python 3.12**:
   a tool argument named with a Python keyword (`from`) fails only there. A sha whose suite fails on the Mac is
   marked `refused` for good: fix and push a new commit.
3. **Deploy**: commit → write the full sha to `mac-hub/DEPLOY` → push to `master`. The Air checks every 10
   minutes, runs the suite in a staging copy, switches, restarts, and records the result in `~/.mac-hub/deploy.json`.
   **Adding a module or a tool:** create `mac_hub/<name>.py`, add `<name>` to `registry.MODULES` (and to the list
   in `tests/test_registry.py`), and define `TOOLS` (each: `name`, `hub_name` starting with `hub_`, `description`,
   `inputSchema`, `fn(hub, args)`, optional `annotations`) plus any of `SCHEMA`, `on_tick`, `decorate_item`,
   `health` (the contract is the docstring at the top of `mac_hub/registry.py`). Add tests in `tests/`, update this
   file's §5, deploy, then refresh the tool list (step 4).
4. **New or renamed tool**: claude.ai sees it after the Hermes connector's "Refresh tools list" (the ⋯ at the top of
   the plugin page; the ⋯ on the connector row only offers Disconnect). **Then start a fresh run**: a run keeps the
   tools and instructions it started with (07.12: an old Meetups conversation used an old tool and failed).
5. **Bridge change** (`~/whatsapp-bridge`): back up the file, `node --check`, restart only while he is reachable
   (a restart can need a re-link), keep a copy under `mac-hub/bridge-patches/`.
6. Update this file and add an `H-` row in [SYSTEM.md](SYSTEM.md).

## 9. Reaching the Air for maintenance

A remote-desktop session that he unlocks himself, keyboard only (shifted characters do not arrive), and a
temporary command runner in the Air's Terminal that runs scripts from branch `air-cmd` and writes masked output to
`air-out`. Delete both branches when done. Never toggle macOS permissions or answer system dialogs; never press Enter
while one is open.
