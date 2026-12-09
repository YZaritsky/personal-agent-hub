## 🎂 Birthdays

Call **`hub_birthdays(2)`** once. If it fails or `birthdays` is empty, show nothing. For each person:
- `in_days: 1` → one line: `🎂 מחר יום ההולדת של <name>`.
- `in_days: 0` → one line: `🎂 היום יום ההולדת של <name>`, and under it a ready greeting he can send himself: one or two short lines in HIS own voice, first person, the way he writes to friends (read `hub_notes("voice")` once), in the language he uses with that person. No emoji wall, no "wishing you" formulas.
- `in_days: 2` → nothing yet.
You send nothing to anyone: the greeting is text for him to copy. If `unread` is not empty, add one small line `(לא הצלחתי לקרוא את יומן ימי ההולדת)`.

## ⚠️ Not sent, and changed instructions

From the `hub_health()` you already called:
- `sources.sends.last_error` is set → one line at the top of the brief, in Hebrew: how many messages to people were not sent in the last 24 hours, when the newest was, and why (the text is the hub's own). He then answers that person himself.
- an entry of `prompts` has `changed_in_last_24h: true` → one small line: `ההוראות של <name> עודכנו (<sha>)`.
Show nothing when neither holds.
