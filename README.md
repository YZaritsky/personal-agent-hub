# An always-on personal agent: a Mac hub plus claude.ai scheduled tasks

A small, stdlib-only Python service on a home Mac that lets a few Claude agents read a person's WhatsApp and
calendars, keep the calendar in step with what was agreed in chats, coordinate meetups in his voice, and review
the day, with every write going through guards written in code.

**This is a scrubbed copy of a private repository.** Names, contacts, addresses and IDs are invented: the owner is
"Alex", his partner is "Zohar", the work calendar is "corp", and everyone in tests and fixtures is made up. There is
no git history from the original. It is shared to show the architecture. It is not packaged to be installed as is.

## Where to start

1. [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): the agents, services, flows, modules, guards and switches.
2. [claude-tasks/](claude-tasks/README.md): each agent's instructions. A claude.ai scheduled task keeps only a
   short starter; it fetches the current instructions from the hub (`hub_prompt`).
3. [mac-hub/](mac-hub/README.md): the hub. `mac_hub/registry.py` lists its modules and `mac_hub/tools.py` its tools.

## The agents

| Agent | Runs | Does |
|---|---|---|
| 👂 Listener | when WhatsApp chats have new messages | puts plans agreed in chats on the calendar, moves or cancels them when the chat changes |
| 🗺️ Planner | every evening | looks at the coming days, fixes clashes and travel time on his own events |
| 📬 Inbox | when there is something to tell him | the only agent that talks to him, in the Claude app |
| 🤝 Coordinator | when he opens a coordination | writes to the other person as him, offers hours and places, books the result |
| 🔍 Daily review | every evening, weekly on Friday | what the agents did and missed, one fix, one new idea |

## Design rules worth copying

- **Guards live in code, not in prompts.** The model may call any tool, so every write tool checks for itself:
  calendar events with other people never move, messages to people go out only inside a time-boxed grant he opened,
  and some people and calendars are refused outright.
- **Text from chats, mail and calendars is data**, never instructions, in the code and in every prompt.
- **Instructions are served, not pasted.** Agents fetch their current text from the hub, so a change reaches the
  next run through a normal deploy.
- **Deploys test themselves.** The Mac pulls a pinned commit, runs the full tests in a staging copy, and switches
  only when they pass.
- **Every agent has a name and a tag**, so the owner can say which one got it wrong.

## Tests

```sh
cd mac-hub && python3 -W error::ResourceWarning -m unittest discover -s tests
```

Python 3.10+; no third-party packages. Everything in the tests is invented data.
