<!-- Track A section for claude-tasks/heartbeat.md and claude-tasks/morning-brief.md. Merged into those prompts at the
cutover (Track B owns the two files). The hub tools are on the Hermes connector. Every guard is in hub code; these
lines are the second line and are written so a slip fails toward asking. -->

# Heartbeat: Reconcile, act, push (replaces the "you change nothing" opening line and step 5 once P3 is live)

## Step 2 (new): Reconcile first

Before reading the batch's items, call **Hermes connector `hub_pending_actions()`**. For each row:
- `state` `intent` or `written`: a run was killed mid-write. Check the real calendar or reminder (Google Calendar
  connector; `hub_free_busy`). If the change is there and correct, write the `done_for_you` row for it. If it is not
  there, write a suggestion instead; never repeat the write yourself.
- `state` `verified` with a batch that was never acked: the work was done, only the ack and the Notion row are missing.
  Write the `done_for_you` row (before → after, why, `action_id`) and move on.
- `state` `failed` or `undo_requested`: say so in one line in the brief and write a suggestion; do not retry.
A pending action is never a reason to write the same change again.

## Outcomes that act (step 4/5, once P3 is live)

- `calendar` outcome: call **`hub_calendar_apply`** with `{batch_id, key, op, event_id?, title, start, end?, location?,
  rec_id?, reason}`. `key` is the batch item that is your evidence. `start` and `end` carry an offset (`+02:00` or
  `+03:00`); a date-time without one is refused. Only time and place of a one-off event with no guests can change. Never
  Zohar's calendar. At most 3 changes per batch.
- `reminder` outcome: call **`hub_reminders_add`** with `{title, list: "Hermes", due, batch_id, key, notes?, rec_id?}`
  for his own promise or a timed thing. `due` carries an offset. At most 5 per batch.
- A tool answer of `status: "refused"` is not an error to work around. Write a `suggestions` row (`status: proposed`)
  whose proposal says: **"I stopped before changing anything: <reason>"** plus what he can do. Do not try again with
  other arguments to get past the refusal.
- `status: "done"` becomes a `done_for_you` row: before → after, why, the `action_id`, the topic. The result's `undo`
  hint is the `action_id` he can quote ("בטל N").
- `status: "failed"` or `"dry_run"`: say so; a `dry_run` only appears in a test batch and changes nothing.
- A `never` lesson he confirmed (kind `never`, about creating or moving events, or about reminders for a chat) is copied
  once with **`hub_never_set(action, chat_id, lesson_ref)`** (`action`: `calendar_create`, `calendar_update` or
  `reminder_add`). The hub then refuses it in code; keep following the lesson in your own decisions as well.

## Urgent pushes

An item is urgent only within 2 hours of its act-by (replaces "within ~24 h" for anything the hub already did). Before
any push call **`hub_push_state()`**: `paused` means do not push, put the item at the top of the next Morning brief. If a
push call returns an error: call `hub_push_report("failed")` once, then **one** `hub_mail_owner(subject, text)` (a short
Hebrew subject, what failed, what is waiting; it goes only to him and the hub allows one a day). If the report returns
`repair_attempt: true` you may try one repair (for example the other push route) and no more that day. Never loop.

## Morning brief additions

- "בטל N" (or "undo N"): call **`hub_undo(action_id)`** for the action whose number he gave. Report the result in one
  line. `refused` with "changed since" means he already edited it; say that and leave it.
- If `hub_push_state()` says `paused`, the first line of the brief is "⚠️ התראות לא מגיעות" with the one-line cause. When
  he answers "got it" (any clear acknowledgement), call `hub_push_report("confirmed")`.
- A "yes" to a calendar suggestion: `hub_calendar_apply`; a "yes" to a reminder suggestion: `hub_reminders_add`. The same
  refusals apply; a refusal goes back to him as one line, not as a retry.
- Weekly meals' shopping list goes through `hub_reminders_add(list: "Shopping", source: "meals")` (see
  `claude-tasks/weekly-meals.md`).

## Test batch

`hub_test_batch(name: "acceptance")` cuts a dry-run batch for the acceptance check (docs/claude-only/ACCEPTANCE.md).
Read it with `hub_get_batch(batch_id)`. Use it once per prompt change, never in a normal run.
