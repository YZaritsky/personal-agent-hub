"""Add poll capture and a vote-only tool to the WhatsApp bridge and its Hermes guard (owner 2026-11-24).
Edits files only: every file gets a dated .bak first, each replacement must match exactly once (twice where said),
syntax is checked, and any failure restores every file. It never restarts the bridge."""
import os, shutil, subprocess, sys

HOME = os.path.expanduser("~")
BAK = ".bak-polls-20261125"
CAPTURE = HOME + "/whatsapp-bridge/event-inbox-capture.cjs"
SERVER = HOME + "/whatsapp-bridge/mcp-server.js"
GUARD = HOME + "/.hermes/scripts/wa_chat_access.py"

EDITS = {
    CAPTURE: [
        ("const attached = new WeakSet();\n", 1,
         "const attached = new WeakSet();\n"
         "// Polls (owner 2026-11-24): the options are kept in their own table so the hub can answer availability polls.\n"
         "const POLL_SCHEMA = `CREATE TABLE IF NOT EXISTS event_inbox_polls (\n"
         "  chat_id TEXT NOT NULL, message_id TEXT NOT NULL, name TEXT NOT NULL, options TEXT NOT NULL,\n"
         "  multi INTEGER NOT NULL, timestamp INTEGER NOT NULL, PRIMARY KEY(chat_id,message_id));`;\n"
         "function pollOptions(message) {\n"
         "  return (Array.isArray(message.pollOptions) ? message.pollOptions : [])\n"
         "    .map(o => String((o && o.name) || '')).filter(Boolean).slice(0, 12);\n"
         "}\n"
         "function snippet(message) {\n"
         "  const body = typeof message.body === 'string' ? message.body : '';\n"
         "  if (message.type !== 'poll_creation') return body;\n"
         "  return '[poll] ' + String(message.pollName || body) + ' | ' + pollOptions(message).join(' / ');\n"
         "}\n"),
        ("    Array.from(typeof message.body === 'string' ? message.body : '').slice(0, 300).join(''), outgoing ? 1 : 0];", 1,
         "    Array.from(snippet(message)).slice(0, 300).join(''), outgoing ? 1 : 0];"),
        ("  db.exec(SCHEMA);\n", 1,
         "  db.exec(SCHEMA);\n"
         "  db.exec(POLL_SCHEMA);\n"
         "  const insertPoll = db.prepare(`INSERT INTO event_inbox_polls (chat_id,message_id,name,options,multi,timestamp)\n"
         "    VALUES(?,?,?,?,?,?) ON CONFLICT(chat_id,message_id) DO NOTHING`);\n"
         "  const savePoll = (message, row) => {\n"
         "    try {\n"
         "      if (message.type !== 'poll_creation' || !row) return;\n"
         "      const options = pollOptions(message);\n"
         "      if (!options.length) return;\n"
         "      insertPoll.run(row[0], row[1], String(message.pollName || message.body || '').slice(0, 300),\n"
         "        JSON.stringify(options), message.allowMultipleAnswers ? 1 : 0, row[4]);\n"
         "    } catch { console.error(JSON.stringify({event: 'event_inbox_poll_capture_failed'})); }\n"
         "  };\n"),
        ("    try { insert.run(...row); }\n    catch { console.error(JSON.stringify({event: 'event_inbox_capture_failed'})); }\n", 2,
         "    try { insert.run(...row); }\n    catch { console.error(JSON.stringify({event: 'event_inbox_capture_failed'})); }\n"
         "    savePoll(message, row);\n"),
    ],
    SERVER: [
        ("TOOLS.push(...MEDIA_TOOLS);\n", 1,
         "// Polls (owner 2026-11-24): vote-only. No text is sent; only option names of that exact poll; never a poll he\n"
         "// already voted in. Behind the same task grant as a send (assertSendOwner), plus its own window and daily cap.\n"
         "TOOLS.push({ name: 'vote_poll', description: 'Vote in one WhatsApp poll as the owner, inside an active task grant for that exact chat. Only option names of that poll; refuses a poll he already voted in. Sends no text.', inputSchema: { type: 'object', properties: { chat: { type: 'string' }, message_id: { type: 'string' }, options: { type: 'array', items: { type: 'string' }, minItems: 1, maxItems: 12 } }, required: ['chat', 'message_id', 'options'], additionalProperties: false } });\n"
         "const VOTE_CAP_FILE = path.join(DATA_DIR, 'vote-caps.json');\n"
         "const VOTE_DAILY_CAP = 10;\n"
         "function pollPolicy() {\n"
         "  const h = Number(new Intl.DateTimeFormat('en-GB', { hour: 'numeric', hour12: false, timeZone: 'Asia/Jerusalem' }).format(new Date()));\n"
         "  if (h < 8 || h >= 22) throw new Error('Poll: outside 08:00-22:00 Asia/Jerusalem');\n"
         "  const day = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Jerusalem' }).format(new Date());\n"
         "  let caps = {}; try { caps = JSON.parse(fs.readFileSync(VOTE_CAP_FILE, 'utf8')); } catch {}\n"
         "  if (caps.day !== day) caps = { day, count: 0 };\n"
         "  if (caps.count + 1 > VOTE_DAILY_CAP) throw new Error(`Poll: daily cap ${VOTE_DAILY_CAP} reached`);\n"
         "  caps.count += 1; fs.writeFileSync(VOTE_CAP_FILE, JSON.stringify(caps), { mode: 0o600 });\n"
         "}\n"
         "TOOLS.push(...MEDIA_TOOLS);\n"),
        ("'apply_reaction', 'send_approved_message']);", 1, "'apply_reaction', 'send_approved_message', 'vote_poll']);"),
        ("['send_approved_message', 'apply_reaction', 'media_send', 'media_forward'].includes(tool.name)", 1,
         "['send_approved_message', 'apply_reaction', 'media_send', 'media_forward', 'vote_poll'].includes(tool.name)"),
        ("    if (name === 'send_approved_message') {\n", 1,
         "    if (name === 'vote_poll') {\n"
         "      const alias = String(args.chat || '');\n"
         "      const chat = this.assertSendOwner(alias);\n"
         "      if (!chat.taskExpires) throw new Error('Poll: a task grant for this exact chat is required');\n"
         "      const messageId = String(args.message_id || '');\n"
         "      const options = Array.isArray(args.options) ? args.options.map(String) : [];\n"
         "      if (!messageId || !options.length || options.length > 12 || new Set(options).size !== options.length) throw new Error('Poll: invalid vote request');\n"
         "      const client = await this.ensureConnected();\n"
         "      const state = await this.withClientOperation(client, () => client.pupPage.evaluate(async id => {\n"
         "        const wid = x => typeof x === 'string' ? x : x?._serialized || '';\n"
         "        const col = window.require('WAWebCollections');\n"
         "        const msg = col.Msg.get(id) || (await col.Msg.getMessagesById([id]))?.messages?.[0];\n"
         "        if (!msg) return null;\n"
         "        let mine = null;\n"
         "        try {\n"
         "          const me = [];\n"
         "          try { const u = window.require('WAWebUserPrefsMeUser'); me.push(wid(u.getMaybeMeUser?.()), wid(u.getMaybeMeLidUser?.())); } catch {}\n"
         "          const key = window.require('WAWebMsgKey').fromString(id);\n"
         "          const votes = await window.require('WAWebPollsVotesSchema').getTable().equals(['parentMsgKey'], key.toString());\n"
         "          mine = votes.some(v => {\n"
         "            const own = String(wid(v.msgKey) || v.msgKey || '').startsWith('true_') || me.filter(Boolean).includes(wid(v.sender));\n"
         "            return own && Array.from(new Uint8Array(v.selectedOptionLocalIds || [])).length > 0;\n"
         "          });\n"
         "        } catch { mine = null; }\n"
         "        return { type: msg.type, chatId: wid(msg.id?.remote), names: (msg.pollOptions || []).map(o => o.name),\n"
         "                 single: Boolean(msg.pollSelectableOptionsCount), mine };\n"
         "      }, messageId), 'Poll check');\n"
         "      if (!state || state.type !== 'poll_creation') throw new Error('Poll: the message is not a poll');\n"
         "      if (state.chatId !== chat.chatId) throw new Error('Poll: the poll is not in this chat');\n"
         "      if (state.mine !== false) throw new Error(state.mine ? 'Poll: already voted' : 'Poll: could not read the current votes');\n"
         "      if (options.some(o => !state.names.includes(o))) throw new Error('Poll: an option that is not in the poll');\n"
         "      if (state.single && options.length > 1) throw new Error('Poll: one answer only');\n"
         "      const message = await this.withClientOperation(client, () => client.getMessageById(messageId), 'Poll lookup');\n"
         "      if (!message) throw new Error('Poll: the message was not found');\n"
         "      pollPolicy();\n"
         "      await this.withClientOperation(client, () => { this.assertSendOwner(alias); return message.vote(options); }, 'Poll vote');\n"
         "      this.audit('poll_voted', alias);\n"
         "      return { voted: true, messageId, options };\n"
         "    }\n"
         "    if (name === 'send_approved_message') {\n"),
    ],
    GUARD: [
        ("    p = sp.add_parser('stop'); p.add_argument('name')\n", 1,
         "    p = sp.add_parser('stop'); p.add_argument('name')\n"
         "    v = sp.add_parser('vote'); v.add_argument('name'); v.add_argument('message_id'); v.add_argument('options')\n"),
        ("    if a.cmd == 'send':\n", 1,
         "    if a.cmd == 'vote':  # owner 2026-11-24: one vote in an availability poll; the bridge checks the poll itself\n"
         "        if st['mode'] != 'autonomous': die('LISTEN-ONLY grant: voting is not allowed')\n"
         "        if st['sent'] >= st['max']: die('message budget used')\n"
         "        if st.get('uncertain'): die('previous send was uncertain')\n"
         "        try: opts = json.loads(a.options)\n"
         "        except Exception: opts = None\n"
         "        if not isinstance(opts, list) or not opts or not all(isinstance(o, str) and o for o in opts): die('options must be a JSON list of option names')\n"
         "        if os.environ.get('HERMES_DRY_RUN') == '1':\n"
         "            print('DRY_RUN would vote:', len(opts), 'option(s) | grant=' + a.name); sys.exit(0)\n"
         "        try:\n"
         "            res = call('vote_poll', {'chat': st['alias'], 'message_id': a.message_id, 'options': opts})\n"
         "        except Exception as e:\n"
         "            if isinstance(e, RuntimeError) and ('Poll:' in str(e) or 'not approved' in str(e) or 'Read-only' in str(e) or 'owned by another' in str(e) or 'Unknown tool' in str(e)):\n"
         "                die(str(e)[:300])\n"
         "            st['uncertain'] = True; save(f, st); print('UNCERTAIN', e); sys.exit(3)\n"
         "        st['sent'] += 1; st['log'].append({'t': int(time.time()), 'vote': len(opts)}); save(f, st)\n"
         "        print('VOTED', len(opts)); return\n"
         "\n"
         "    if a.cmd == 'send':\n"),
    ],
}


def main():
    new = {}
    for path, edits in EDITS.items():
        s = open(path, encoding="utf-8").read()
        if "vote_poll" in s or "event_inbox_polls" in s or "a.cmd == 'vote'" in s:
            print("ALREADY PATCHED:", os.path.basename(path)); return 1
        for old, count, repl in edits:
            if s.count(old) != count:
                print("NO MATCH (%d, wanted %d) in %s: %r" % (s.count(old), count, os.path.basename(path), old[:70])); return 1
            s = s.replace(old, repl)
        new[path] = s
    for path, s in new.items():   # checked beside the real file, so node reads it under the same package.json
        t = os.path.join(os.path.dirname(path), ".polls-check-" + os.path.basename(path))
        try:
            open(t, "w", encoding="utf-8").write(s)
            cmd = (["python3", "-c", "import ast,sys; ast.parse(open(sys.argv[1], encoding='utf-8').read())", t]
                   if path.endswith(".py") else ["/opt/homebrew/bin/node", "--check", t])
            r = subprocess.run(cmd, capture_output=True, text=True)
            if r.returncode:
                print("SYNTAX ERROR in", os.path.basename(path), (r.stderr or r.stdout)[-400:]); return 1
        finally:
            if os.path.exists(t):
                os.remove(t)
    for path, s in new.items():
        shutil.copy2(path, path + BAK)
        mode = os.stat(path).st_mode
        open(path, "w", encoding="utf-8").write(s)
        os.chmod(path, mode)
        print("patched", os.path.basename(path), "| backup", os.path.basename(path) + BAK, "| lines", s.count("\n"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
