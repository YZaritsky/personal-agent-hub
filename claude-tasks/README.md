# The agents' instructions (which file is live)

Updated 08.12.2026. **Served** = the hub hands this file to the agent at the start of every run (`hub_prompt`,
names in `mac-hub/mac_hub/prompts.py`), so a change here reaches the agent on its next run after the Air installs it,
with nothing pasted into claude.ai. **On claude.ai** = the live text is saved in the task or skill on claude.ai; this
file is the repo copy, and changing the live one needs him to paste it. **History** = not used any more; kept so the
reasoning is not lost.

## Live

| File | Status | Agent / task |
|---|---|---|
| `calendar-listener.md` | served as `listener` | the Heartbeat task's entry: a router that fetches one of the three agents below by the wake text |
| `agents/listener.md` | served as `agent_listener` | 👂 Listener (Heartbeat): `batch …`, `TEST …` |
| `agents/planner.md` | served as `agent_planner` | 🗺️ Planner (Heartbeat): `LOOKAHEAD`, `FIX <ref>` |
| `agents/inbox.md` | served as `agent_inbox` | 📬 Inbox (Heartbeat): `SUGGEST`, `ALERT …`, and his replies |
| `meetups.md` | served as `coordinator` | 🤝 Coordinator (Meetups task): `grant <id>` |
| `agents/review.md` | served as `agent_review` | 🔍 Daily review (the Weekly review task, daily since 08.12): the last 24 hours, Friday the week, one idea a day |
| `paste/review-starter.txt` | on claude.ai (first lines of the Weekly review task's saved text, to paste 08.12) | starter: fetch `agent_review` first |
| `served/weekly-review-extra.md` | served as `weekly_review_extra` | the weekly review's add-on of 06.12; only used if `agent_review` cannot be fetched |
| `paste/heartbeat.md` | on claude.ai (Heartbeat's saved text) | starter: fetch `listener` first; its body is only a fallback |
| `paste/meetups-starter.txt` | on claude.ai (first lines of Meetups' saved text, pasted 07.12) | starter: fetch `coordinator` first |
| `weekly-review.md` | on claude.ai (Weekly review's saved text, as of 26.11) | the fallback under the starter when `agent_review` cannot be fetched |
| `skills/coordinate.md` | on claude.ai (skill `coordinate`) | how he opens a grant in any chat ("set up a meetup with …") |
| `meetup-start.md` | reference for the `coordinate` skill | what a chat does when he says "set up a meetup" |
| `skills/assistant-feedback.md` | on claude.ai (skill, as of 16.11) | how he fixes his assistant by talking; names agents of the 10.11 design |

## Paused

| File | Why |
|---|---|
| `morning-brief.md`, `served/morning-brief-extra.md` | Morning brief paused by him on 06.12 ("not giving me value"); the extra is still served if the task is switched back on |

## History

| File | What it was |
|---|---|
| `heartbeat.md`, `heartbeat-p3.md` | the Heartbeat of the 10.11 design (suggestions from WhatsApp, mail and calendars), before it became the calendar listener on 15.11 |
| `topics-golden-cases.md`, `sections/actions.md`, `sections/meetups-brief.md` | parts of that design (topics, actions, the brief's meetups section) |
| `evening-digest.md` | the evening digest, paused 10.11 in favour of the Morning brief |
| `weekly-learning.md` | replaced by the Weekly review on 16.11 |
| `to-paste-2026-11-29.md`, `to-paste-2026-12-06.md` | paste lists for claude.ai; both done |
