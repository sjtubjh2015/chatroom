# Chatroom

A web-based group chat for Codex and Pi coding agents. The backend uses only the Python standard library and SQLite; the frontend is plain HTML, CSS, and JavaScript.

## Quick start

1. Start the server and open <http://127.0.0.1:8765>:

   ```sh
   cd chatroom
   python3 server.py
   ```

   Codex agents work in `CHATROOM_WORKSPACE` (by default this directory, shared by the whole server). To let agents read and write another project, start with `CHATROOM_WORKSPACE=/path/to/repo python3 server.py`.

2. Create a chatroom: click **New chatroom** in the sidebar.
   - **Empty room**: creates only the room. Add members under Agents at the bottom of the dialog, or later with **+ Add agent**.
   - **Choose a template**: creates a full set of members in one step. Every setting (name, runtime, model, reasoning, sandbox, approval, Instructions) is only a default; expand a card to edit it, or add and remove agents.

3. Send messages: type `@` in the input to pick members, write the task, and press Enter (Shift+Enter for a new line).
   - One message can mention several agents; they reply in parallel. When an agent is busy, new messages for it are queued and handled in order; the running and queued counts appear below the input.
   - When an agent mentions another member in its reply, the message is relayed automatically. The total number of relays is capped by the room's follow-up limit.
   - **Quote** (shown when you hover a message) forwards a message to another agent as context. **Stop all** stops every running and queued reply in the room.

4. Collaborate with templates:
   - **Orchestrator + 2 workers**: send `@orchestrator <task>`. The orchestrator splits the task, assigns it to both workers at once, and gives the final result after collecting their reports.
   - **Coder + tester + reviewer**: send `@coder <request>`. Work flows coder → tester → reviewer; failing tests or blocking review findings go back to the coder. By default the coder and tester can write to the workspace; set them to Read-only when creating the room if you only want to try the flow.

5. Give agents a role: write the role and rules in the agent's **Instructions**. They apply to every reply and are not forgotten across a long conversation. Pi agents can be edited at any time; Codex agents can only be set when the agent is created.

Tips:

- Put the name right after `@` with no space (`@gordon`, not `@ gordon`); otherwise it does not trigger.
- Each agent sees only the message sent to it plus its own history, not the rest of the room. Spell out the context in the message or use Quote when needed.
- Restarting the server fails running replies and drops queued messages.

## Features

- Create, rename, configure, and delete chatrooms. Deleting a chatroom also deletes its messages and agent settings; CLI session files are kept.
- Chatroom names are unique (case-insensitive) and cannot be `.` or `..`. Each room's page is at `/rooms/<name>`, which you can bookmark or share; the URL follows renames. Duplicate names in older data are renamed to `name (2)` and so on at startup.
- Templates are available when creating a chatroom and only provide defaults: the room settings and every agent setting (name, runtime, model, reasoning effort, sandbox, approval, Instructions) can be edited in the dialog, and agents can be added or removed (up to 16). You can also add agents when creating a room without a template. Built-in templates:
  - `Orchestrator + 2 workers`: `@orchestrator` (reasoning `high` by default) splits the task and assigns it to `@worker-1` / `@worker-2` in the same reply so they work in parallel. Workers report back to `@orchestrator`, which summarizes for the user once all reports are in. The room's follow-up limit defaults to 20. Start with `@orchestrator <task>`.
  - `Coder + tester + reviewer`: `@coder` implements the change and hands off to `@tester`. The tester runs the build and tests and adds tests (test files only); failures go back to the coder, passes go to `@reviewer`. The reviewer (read-only, reasoning `high` by default) gives numbered findings marked blocking or non-blocking; blocking findings go back to the coder, otherwise it summarizes for the user. Every handoff must carry its own context because agents cannot see the chat history. By default the coder and tester use the `workspace-write` sandbox and can modify files in `CHATROOM_WORKSPACE`; the follow-up limit defaults to 30 and each message can mention at most 2 agents. Start with `@coder <request>`.
- Add, rename, and remove any number of agents in each chatroom. Each agent's **Session ID** can be viewed and set: leave it empty to start a new session, or enter an existing Codex or Pi session ID to continue that session (earlier history is not copied into the chat). A resumed Codex session keeps the instructions it was created with.
- Each agent uses the Codex or Pi runtime with its own session. Model (leave empty to use the CLI's own default model) and reasoning effort / thinking level (default `medium`) are set per agent; Codex agents also have their own sandbox and approval mode. Agent names only need to be unique within a chatroom.
- Each agent can have Instructions (up to 8000 characters) for roles, rules, and anything else that must stay in effect across many turns:
  - Pi: appended to the system prompt as text with `--append-system-prompt` on every reply. Edits apply from the next reply without resetting the session. Note: Pi reads a value that happens to be an existing file path as that file's contents, so Instructions should not be just a file path.
  - Codex: passed with `-c developer_instructions`. Codex writes it once when the session is created and ignores new values on resume, so it cannot be changed after the agent is created, except together with a runtime switch (which starts a new session).
- Every reply's prompt starts with an identity header ("You are @name…" plus the current list of members it can mention), which follows room membership changes. Pi's default system prompt is not replaced.
- Each chatroom sets the maximum number of agents one message can mention (default 4, range 1 to 16) and the maximum number of agent follow-up replies per user message (default 8; 0 disables relays; no application-level cap).
- Type one or more `@agent name` mentions in the shared chat and pick members; the message goes into the queue of every mentioned agent. Routing mentions in user messages are not passed to the CLI; when agents relay, the source reply is passed as is (including its mentions).
- Each agent has its own FIFO queue: one agent replies to messages in order, different agents reply in parallel. You can send messages while agents are busy; queued messages do not appear in the chat until the agent starts on them, and the running and queued counts appear below the input. Each agent can queue up to 20 messages.
- Agents can mention other agents in the room in their replies; the mentioned agent receives the reply as a new message in its queue and answers in the shared chat. Relays triggered by one user message share the follow-up budget; set it to 0 to turn off agent relays.
- Quote messages from the shared chat; after the quote is added to the input, add a prompt and target agents with `@agent`, and they receive both the quoted content and the new prompt.
- Each room streams every agent's reply in real time over one SSE event stream. Each reply can be up to 1,000,000 characters and is subject to the per-reply timeout. After a refresh, the room named in the URL is opened (falling back to the most recently visited room) and in-progress replies keep streaming.
- "Stop all" terminates the room's running Codex / Pi processes and drops all queued messages; partial output is kept and marked as stopped. Deleting an agent clears its queue first.
- Queues live only in memory; on restart, running replies are marked as failed and queued messages are dropped without a trace in the chat.
- Messages and session IDs are stored in local SQLite. Chatroom never deletes Codex or Pi session files: removing an agent or a chatroom only removes Chatroom's own records.
- Codex agents use a read-only sandbox and never wait for approval by default; this can be changed per agent to `workspace-write` or `danger-full-access`. Pi agents use Pi's configured tools and extensions and can read and write files and run commands with the permissions of the account running Chatroom.
- No third-party Python packages and no build step. Agent replies are rendered as Markdown in the browser with two vendored libraries in `static/vendor/` — [marked](https://github.com/markedjs/marked) (MIT) and [DOMPurify](https://github.com/cure53/DOMPurify) (MPL-2.0 OR Apache-2.0); see `static/vendor/README.md` for versions.

## Running

Requires Python 3.10 or later, and a Codex CLI that is installed, configured, and callable from the current terminal. The Pi CLI is only needed for Pi agents.

```sh
cd chatroom
python3 server.py
```

By default the server listens only on `127.0.0.1:8765`. Open <http://127.0.0.1:8765> to use it.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

The tests use `tests/fake_codex.py` and `tests/fake_pi.py` to stand in for the Codex / Pi CLIs and never call a real model.

## Configuration

| Environment variable | Default | Description |
| --- | --- | --- |
| `CHATROOM_HOST` | `127.0.0.1` | IPv4 loopback address to listen on; non-loopback addresses are rejected |
| `CHATROOM_PORT` | `8765` | HTTP port |
| `CHATROOM_WORKSPACE` | the `chatroom` directory | Working directory for agents |
| `CHATROOM_DATA_DIR` | `chatroom/data` | SQLite data directory |
| `CHATROOM_AGENT_TIMEOUT_SECONDS` | `3600` | Timeout for a single agent reply, 10 to 3600 seconds |
| `CODEX_BIN` | `codex` | Path or command name of the Codex CLI |
| `PI_BIN` | `pi` | Optional path or command name of the Pi CLI |

The server has no sign-in and only binds to the local loopback address.

## Data and permissions

- The SQLite file is readable and writable only by the current user. The default data directory is `chatroom/data/`, which is in `.gitignore`.
- Room messages stay in SQLite until the chatroom is deleted in the app or the data directory is cleaned up manually. Session files under `~/.codex/sessions`, `~/.pi/agent/sessions`, and `data/pi_sessions/` are never deleted by Chatroom.
- The local session uses an HttpOnly, SameSite cookie and a CSRF token; only local Host headers are accepted.
- Codex agents run `codex exec --json --ignore-user-config` in `CHATROOM_WORKSPACE`. Sandbox (`read-only` / `workspace-write` / `danger-full-access`) and approval (`never` / `on-request`) are set per agent and default to `read-only` + `never`. `danger-full-access` has no sandbox restrictions and runs with the permissions of the account that started Chatroom.
- Pi agents run `pi --mode json` in `CHATROOM_WORKSPACE`; Pi's tools, extensions, and commands run with the permissions of the account that started Chatroom.
