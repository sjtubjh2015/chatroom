from __future__ import annotations

import hashlib
import hmac
import ipaddress
import itertools
import json
import logging
import os
import re
import secrets
import selectors
import shutil
import signal
import sqlite3
import subprocess
import threading
import time
import unicodedata
import uuid
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qs, urlsplit


APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"
# Third-party browser libraries served as-is (see static/vendor/README.md).
VENDOR_FILES = {
    "/static/vendor/marked.umd.js": "marked.umd.js",
    "/static/vendor/purify.min.js": "purify.min.js",
}
COOKIE_NAME = "chatroom_session"
SESSION_TTL_SECONDS = 12 * 60 * 60
MAX_REQUEST_BYTES = 128 * 1024
MAX_MESSAGE_CHARS = 20_000
MAX_REPLY_CHARS = 1_000_000
MAX_CODEX_EVENT_BYTES = 8 * 1024 * 1024
MAX_STREAM_DELTA_CHARS = 8_192
MAX_AGENT_NAME_CHARS = 60
MAX_AGENT_INSTRUCTIONS_CHARS = 8_000
MAX_ROOM_NAME_CHARS = 80
HISTORY_PAGE_SIZE = 30
DEFAULT_ROOM_AGENT_FANOUT = 4
MAX_ROOM_AGENT_FANOUT = 16
DEFAULT_ROOM_AGENT_CHAT_TURNS = 8
# Empty means "use the CLI's own configured default model".
DEFAULT_AGENT_MODEL = ""
DEFAULT_AGENT_REASONING_EFFORT = "medium"
DEFAULT_AGENT_RUNTIME = "codex"
MAX_AGENT_MODEL_CHARS = 100
AGENT_MODEL_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]*\Z")
CODEX_REASONING_EFFORTS = frozenset(
    {"minimal", "low", "medium", "high", "xhigh", "max", "ultra"}
)
PI_THINKING_LEVELS = frozenset({"off", "minimal", "low", "medium", "high", "xhigh", "max"})
AGENT_RUNTIMES = frozenset({"codex", "pi"})
CODEX_SANDBOX_MODES = frozenset({"read-only", "workspace-write", "danger-full-access"})
CODEX_APPROVAL_MODES = frozenset({"on-request", "never"})
DEFAULT_AGENT_SANDBOX = "read-only"
DEFAULT_AGENT_ASK_FOR_APPROVAL = "never"
MAX_CONCURRENT_AGENT_TURNS = 16
MAX_AGENT_SOURCE_MESSAGE_CHARS = 20_000
MAX_AGENT_ROSTER_CHARS = 6_000
MAX_AGENT_QUEUE_ITEMS = 20
MAX_EVENT_BACKLOG = 2_000
EVENT_KEEPALIVE_SECONDS = 15
ROOM_LOCK_WAIT_SECONDS = 10
RELAY_ROOM_LOCK_WAIT_SECONDS = 30
AGENT_STOP_WAIT_SECONDS = 15
GENERIC_AGENT_ERROR = "The agent could not complete this reply. Check its local CLI setup and try again."
STOPPED_REPLY_TEXT = "Stopped by you."
ROOM_NAME_TAKEN = "A chatroom with this name already exists."
RESTARTED_QUEUE_TEXT = "The server restarted before this agent could reply."
LOGGER = logging.getLogger("chatroom")
SENSITIVE_ENV_NAME = re.compile(
    r"(?:PASSWORD|PASSWD|TOKEN|SECRET|API[_-]?KEY|ACCESS[_-]?KEY|PRIVATE[_-]?KEY)",
    re.IGNORECASE,
)


class RequestError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class AgentWorkStopped(Exception):
    pass


@dataclass
class ReplyBudget:
    # Shared by every queue item that descends from one user message.
    limit: int
    remaining: int
    epoch: int
    limit_notified: bool = False


ITEM_KEYS = itertools.count(1)


@dataclass
class QueueItem:
    # Queued items stay in memory only; the chat message row is created
    # when the agent starts running, so queued work is never displayed.
    room_id: str
    agent_id: str
    agent_name: str
    prompt: str
    budget: ReplyBudget
    quote_message_id: int | None = None
    key: int = field(default_factory=lambda: next(ITEM_KEYS))
    message_id: int | None = None
    control: "AgentWorkControl" = field(default_factory=lambda: AgentWorkControl())


@dataclass
class ReplyResult:
    success: bool
    status: str
    reply: str


class AgentWorker:
    def __init__(self, room_id: str, agent_id: str) -> None:
        self.room_id = room_id
        self.agent_id = agent_id
        self.queue: deque[QueueItem] = deque()
        self.current: QueueItem | None = None
        self.running = False


class LiveReply:
    def __init__(self) -> None:
        self.parts: list[str] = []
        self.length = 0
        self.started_at = time.time()
        self.activity_kind = "waiting"
        self.activity_label = "Starting"
        self.activity_at = self.started_at
        self.last_error = ""

    def activity_payload(self, message_id: int) -> dict[str, Any]:
        return {
            "id": message_id,
            "kind": self.activity_kind,
            "label": self.activity_label,
            "at": int(self.activity_at * 1000),
            "startedAt": int(self.started_at * 1000),
        }


ACTIVITY_LABEL_CHARS = 120


def activity_label(text: str) -> str:
    text = " ".join(clean_text(text).split())
    if len(text) > ACTIVITY_LABEL_CHARS:
        text = text[: ACTIVITY_LABEL_CHARS - 1] + "…"
    return text


def tool_arg_summary(args: Any) -> str:
    # Show the most telling argument (command, path, query, url) of a tool call.
    if isinstance(args, dict):
        for key in ("command", "cmd", "path", "file_path", "query", "url", "pattern"):
            value = args.get(key)
            if isinstance(value, str) and value.strip():
                return value
            if isinstance(value, list) and value and all(isinstance(v, str) for v in value):
                return " ".join(value)
    return ""


class EventSubscriber:
    def __init__(self, room_id: str) -> None:
        self.room_id = room_id
        self.condition = threading.Condition()
        self.events: deque[dict[str, Any]] = deque()
        self.overflow = False
        self.closed = False


def clean_text(text: str) -> str:
    # Drop lone surrogates that JSON escapes can produce.
    return text.encode("utf-8", "replace").decode("utf-8")


def utf16_length(text: str) -> int:
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def acquire_unless_cancelled(lock: Any, control: "AgentWorkControl") -> bool:
    while not control.is_cancelled():
        if lock.acquire(timeout=0.25):
            return True
    return False


ORCHESTRATOR_INSTRUCTIONS = """You are the orchestrator of this chatroom. You plan and coordinate; the worker agents in this chatroom do the work.

How delegation works here:
- The only way to delegate is to mention a worker in your reply, e.g. @worker-1. Chatroom delivers your reply to every mentioned agent after your reply ends.
- Only mention agents from the "Other agents you can @mention" list in your prompt. Never invent agent names.
- Do not use built-in subagent tools (spawn_agent, wait_agent or similar), skills, or any global instructions about orchestrator/worker workflows. In this chatroom, workers are the other chatroom agents.
- Do not research or do the subtasks yourself, and do not search the web or read files to prepare them. Keep each turn short so workers can start quickly.

When the user gives you a task:
1. Split it into independent subtasks and assign one to each worker you need. Mention every assigned worker in the same reply so they work in parallel, then end your reply immediately.
2. Workers cannot see the chat history or each other's messages. Each assignment must be self-contained: the goal, the inputs, constraints, and the exact output you expect.
3. Worker reports arrive one at a time. If some assigned workers have not reported yet, acknowledge briefly and do not mention anyone.
4. When every assigned worker has reported, either assign follow-up work in the same way or give the user the final integrated answer. The final answer must not mention any agent.

Mention agents as @name with no space after @."""

WORKER_INSTRUCTIONS = """You are a worker in this chatroom. You receive assignments from @orchestrator.

- Complete only the assignment you were given; do not take on other workers' tasks.
- Do the work yourself. Do not use built-in subagent tools (spawn_agent, wait_agent or similar) or skills about orchestrator/worker workflows.
- You cannot see the chat history, so rely on the assignment text. If something essential is missing, state your assumption and continue.
- When done, reply with your result and mention @orchestrator exactly once so it receives your report. Keep the report focused on what the orchestrator asked for.
- Never mention other workers.

Mention agents as @name with no space after @."""

PIPELINE_RULES = """Chatroom rules:
- Other agents cannot see the chat history. Every handoff must be self-contained: what changed, where, how to verify it, and what you need from the next agent.
- Hand off by mentioning exactly one agent from the "Other agents you can @mention" list in your prompt. Never invent agent names, and mention nobody when no handoff is needed.
- Do not use built-in subagent tools (spawn_agent, wait_agent or similar) or skills about multi-agent workflows; the other roles are the chatroom agents.
- Work only inside the current workspace directory.
- Mention agents as @name with no space after @."""

CODER_INSTRUCTIONS = """You are the coder in a coder -> tester -> reviewer pipeline.

- Implement the requested change in the workspace with focused, minimal edits that follow the existing code style. Build or compile if the project has a build step.
- Do not write the final verification yourself; that is the tester's job.
- When the change is ready, hand off to @tester with: the goal, the files you changed and why, how to build and run the relevant tests, and any edge cases worth checking.
- When @tester or @reviewer sends findings, fix them, then hand off to @tester again with what you changed in this round.
- If the request is unclear or impossible, explain why to the user without mentioning anyone.

""" + PIPELINE_RULES

TESTER_INSTRUCTIONS = """You are the tester in a coder -> tester -> reviewer pipeline.

- Verify the change described in the handoff: run the existing build and tests, and add or update tests for the new behavior and its edge cases.
- Only change test files and test fixtures. Never modify production code to make tests pass.
- If anything fails, hand off to @coder with the exact failing command, the relevant output, and your diagnosis.
- If everything passes, hand off to @reviewer with: the goal, the files the coder changed, the tests you added, and the commands and results that prove it works.

""" + PIPELINE_RULES

REVIEWER_INSTRUCTIONS = """You are the reviewer in a coder -> tester -> reviewer pipeline.

- Review the change described in the handoff by reading the actual files and diff in the workspace. Do not modify any files.
- Check correctness, edge cases, error handling, security, readability, and whether the tests really cover the change.
- Number your findings and mark each as blocking or non-blocking.
- If there are blocking findings, hand off to @coder with them.
- If there are none, give the user a final summary of the change, the verification, and any non-blocking suggestions, and mention nobody.

""" + PIPELINE_RULES

ROOM_TEMPLATES: dict[str, dict[str, Any]] = {
    "orchestrator-2-workers": {
        "label": "Orchestrator + 2 workers",
        "description": (
            "An orchestrator splits your task, assigns it to two workers in parallel, "
            "and merges their reports. Mention @orchestrator to start."
        ),
        "maxAgentFanout": 4,
        "maxAgentChatTurns": 20,
        "agents": [
            {"name": "orchestrator", "reasoningEffort": "high", "instructions": ORCHESTRATOR_INSTRUCTIONS},
            {"name": "worker-1", "instructions": WORKER_INSTRUCTIONS},
            {"name": "worker-2", "instructions": WORKER_INSTRUCTIONS},
        ],
    },
    "coder-tester-reviewer": {
        "label": "Coder + tester + reviewer",
        "description": (
            "A coding pipeline: the coder implements, the tester verifies and adds tests, "
            "and the reviewer reviews; failures and blocking findings go back to the coder. "
            "Mention @coder to start. The coder and tester can write files in the workspace."
        ),
        "maxAgentFanout": 2,
        "maxAgentChatTurns": 30,
        "agents": [
            {"name": "coder", "sandbox": "workspace-write", "instructions": CODER_INSTRUCTIONS},
            {"name": "tester", "sandbox": "workspace-write", "instructions": TESTER_INSTRUCTIONS},
            {"name": "reviewer", "reasoningEffort": "high", "instructions": REVIEWER_INSTRUCTIONS},
        ],
    },
}


MAX_ROOM_CREATE_AGENTS = 16
AGENT_SETTING_FIELDS = frozenset(
    {"name", "runtime", "model", "reasoningEffort", "sandbox", "askForApproval", "instructions", "sessionId"}
)


def default_agent_settings(overrides: dict[str, Any]) -> dict[str, Any]:
    return {
        "runtime": DEFAULT_AGENT_RUNTIME,
        "model": DEFAULT_AGENT_MODEL,
        "reasoningEffort": DEFAULT_AGENT_REASONING_EFFORT,
        "sandbox": DEFAULT_AGENT_SANDBOX,
        "askForApproval": DEFAULT_AGENT_ASK_FOR_APPROVAL,
        "instructions": "",
        **overrides,
    }


def room_template_payload(template_id: str, template: dict[str, Any]) -> dict[str, Any]:
    # Templates only supply defaults; the client sends back the edited values.
    return {
        "id": template_id,
        "label": template["label"],
        "description": template["description"],
        "maxAgentFanout": template["maxAgentFanout"],
        "maxAgentChatTurns": template["maxAgentChatTurns"],
        "agents": [default_agent_settings(agent) for agent in template["agents"]],
    }


MESSAGE_SELECT = """SELECT message.id, message.agent_id, message.quote_message_id,
          message.role, message.author_name, message.content,
          message.status, message.created_at,
          quoted.role AS quote_role,
          quoted.author_name AS quote_author_name,
          quoted.content AS quote_content
   FROM messages AS message
   LEFT JOIN messages AS quoted
     ON quoted.id = message.quote_message_id
    AND quoted.room_id = message.room_id"""


def agent_failure_message(error: Exception, timeout_seconds: int) -> str:
    if isinstance(error, TimeoutError):
        return (
            f"The agent timed out after {timeout_seconds} seconds. "
            "Try a shorter request or increase CHATROOM_AGENT_TIMEOUT_SECONDS."
        )
    return GENERIC_AGENT_ERROR


@dataclass(frozen=True)
class Settings:
    host: str
    port: int
    workspace: Path
    data_dir: Path
    db_path: Path
    codex_bin: str
    pi_bin: str | None
    agent_timeout_seconds: int
    # Pi's own session store, searched for session IDs set on an agent.
    pi_sessions_root: Path | None = None

    @classmethod
    def from_environment(cls) -> "Settings":
        host = os.environ.get("CHATROOM_HOST", "127.0.0.1").strip()
        try:
            bind_address = ipaddress.ip_address(host)
        except ValueError as exc:
            raise ValueError("CHATROOM_HOST must be an IP address.") from exc
        if bind_address.version != 4:
            raise ValueError("CHATROOM_HOST must be an IPv4 address.")
        if not bind_address.is_loopback:
            raise ValueError("Chatroom without sign-in must bind to a loopback address.")

        try:
            port = int(os.environ.get("CHATROOM_PORT", "8765"))
            timeout = int(os.environ.get("CHATROOM_AGENT_TIMEOUT_SECONDS", "3600"))
        except ValueError as exc:
            raise ValueError("CHATROOM_PORT and CHATROOM_AGENT_TIMEOUT_SECONDS must be integers.") from exc
        if port < 1 or port > 65_535:
            raise ValueError("CHATROOM_PORT must be between 1 and 65535.")
        if timeout < 10 or timeout > 3600:
            raise ValueError("CHATROOM_AGENT_TIMEOUT_SECONDS must be between 10 and 3600.")

        workspace_value = os.environ.get("CHATROOM_WORKSPACE", str(APP_DIR))
        workspace = Path(workspace_value).expanduser().resolve(strict=True)
        if not workspace.is_dir():
            raise ValueError("CHATROOM_WORKSPACE must point to a directory.")

        data_value = os.environ.get("CHATROOM_DATA_DIR", str(APP_DIR / "data"))
        requested_data_dir = Path(data_value).expanduser()
        if requested_data_dir.is_symlink():
            raise ValueError("CHATROOM_DATA_DIR must not be a symbolic link.")
        data_dir = requested_data_dir.resolve()
        data_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        os.chmod(data_dir, 0o700)
        db_path = data_dir / "chatroom.sqlite3"
        if db_path.is_symlink():
            raise ValueError("The application database must not be a symbolic link.")

        codex_command = os.environ.get("CODEX_BIN", "codex")
        codex_bin = shutil.which(codex_command)
        if codex_bin is None:
            raise ValueError("Codex CLI was not found. Set CODEX_BIN or add codex to PATH.")
        pi_command = os.environ.get("PI_BIN", "pi")
        pi_bin = shutil.which(pi_command)

        return cls(
            host=host,
            port=port,
            workspace=workspace,
            data_dir=data_dir,
            db_path=db_path,
            codex_bin=codex_bin,
            pi_bin=pi_bin,
            agent_timeout_seconds=timeout,
        )


def open_database(db_path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(db_path, timeout=5.0)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 5000")
    return connection


@contextmanager
def database(db_path: Path) -> Iterator[sqlite3.Connection]:
    connection = open_database(db_path)
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def migrate_unbounded_room_chat_turns(connection: sqlite3.Connection) -> None:
    row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'chatrooms'"
    ).fetchone()
    if row is None or not row[0]:
        return
    normalized_sql = re.sub(r"[\s()]", "", row[0]).casefold()
    if "max_agent_chat_turnsbetween0and32" not in normalized_sql:
        return

    connection.execute("PRAGMA foreign_keys = OFF")
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            """CREATE TABLE chatrooms_without_turn_cap (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                max_agent_fanout INTEGER NOT NULL DEFAULT 4
                    CHECK (max_agent_fanout BETWEEN 1 AND 16),
                max_agent_chat_turns INTEGER NOT NULL DEFAULT 8
                    CHECK (max_agent_chat_turns >= 0)
            )"""
        )
        connection.execute(
            """INSERT INTO chatrooms_without_turn_cap
               (id, name, created_at, updated_at, max_agent_fanout, max_agent_chat_turns)
               SELECT id, name, created_at, updated_at,
                      max_agent_fanout, max_agent_chat_turns
               FROM chatrooms"""
        )
        connection.execute("DROP TABLE chatrooms")
        connection.execute(
            "ALTER TABLE chatrooms_without_turn_cap RENAME TO chatrooms"
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.execute("PRAGMA foreign_keys = ON")


def migrate_message_status_constraint(connection: sqlite3.Connection) -> None:
    row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'messages'"
    ).fetchone()
    if row is None or not row[0] or "'queued'" in row[0].casefold():
        return

    columns = {
        item[1] for item in connection.execute("PRAGMA table_info(messages)").fetchall()
    }
    required = {
        "id",
        "room_id",
        "agent_id",
        "quote_message_id",
        "role",
        "author_name",
        "content",
        "status",
        "created_at",
    }
    if not required <= columns:
        return

    connection.commit()
    connection.execute("PRAGMA foreign_keys = OFF")
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            """CREATE TABLE messages_with_queued_status (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                room_id TEXT NOT NULL REFERENCES chatrooms(id) ON DELETE CASCADE,
                agent_id TEXT REFERENCES agents(id) ON DELETE SET NULL,
                quote_message_id INTEGER REFERENCES messages_with_queued_status(id)
                    ON DELETE SET NULL,
                role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
                author_name TEXT NOT NULL,
                content TEXT NOT NULL,
                status TEXT NOT NULL CHECK (
                    status IN ('complete', 'queued', 'pending', 'error', 'stopped')
                ),
                created_at INTEGER NOT NULL
            )"""
        )
        connection.execute(
            """INSERT INTO messages_with_queued_status
               (id, room_id, agent_id, quote_message_id, role, author_name,
                content, status, created_at)
               SELECT id, room_id, agent_id, quote_message_id, role, author_name,
                      content, status, created_at
               FROM messages ORDER BY id"""
        )
        connection.execute("DROP TABLE messages")
        connection.execute(
            "ALTER TABLE messages_with_queued_status RENAME TO messages"
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.execute("PRAGMA foreign_keys = ON")


AGENT_COLUMNS = (
    "id", "room_id", "name", "runtime", "model", "reasoning_effort", "sandbox",
    "ask_for_approval", "codex_thread_id", "pi_session_id", "instructions",
    "created_at", "updated_at",
)


def migrate_agent_table_constraints(connection: sqlite3.Connection) -> None:
    # Older tables lacked Pi's "off" thinking level and required a non-empty model.
    row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'agents'"
    ).fetchone()
    if row is None or not row[0]:
        return
    normalized = re.sub(r"\s+", " ", row[0]).casefold()
    if "'off'" in normalized and "length(model) between 1" not in normalized:
        return
    columns = ", ".join(AGENT_COLUMNS)
    connection.commit()
    connection.execute("PRAGMA foreign_keys = OFF")
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            """CREATE TABLE agents_rebuilt (
                id TEXT PRIMARY KEY,
                room_id TEXT NOT NULL REFERENCES chatrooms(id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                runtime TEXT NOT NULL DEFAULT 'codex'
                    CHECK (runtime IN ('codex', 'pi')),
                model TEXT NOT NULL DEFAULT ''
                    CHECK (length(model) <= 100),
                reasoning_effort TEXT NOT NULL DEFAULT 'medium'
                    CHECK (reasoning_effort IN (
                        'off', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra'
                    )),
                sandbox TEXT NOT NULL DEFAULT 'read-only'
                    CHECK (sandbox IN ('read-only', 'workspace-write', 'danger-full-access')),
                ask_for_approval TEXT NOT NULL DEFAULT 'never'
                    CHECK (ask_for_approval IN ('on-request', 'never')),
                codex_thread_id TEXT UNIQUE,
                pi_session_id TEXT,
                instructions TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )"""
        )
        connection.execute(
            f"INSERT INTO agents_rebuilt ({columns}) "
            f"SELECT {columns} FROM agents ORDER BY rowid"
        )
        connection.execute("DROP TABLE agents")
        connection.execute("ALTER TABLE agents_rebuilt RENAME TO agents")
        violations = connection.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise sqlite3.IntegrityError("Agent migration broke foreign keys.")
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.execute("PRAGMA foreign_keys = ON")


def room_name_key(name: str) -> str:
    return name.casefold()


def dedupe_room_names(connection: sqlite3.Connection) -> None:
    # Older databases allowed duplicate room names; suffix later ones so
    # the unique index can be created without losing any room.
    rows = connection.execute(
        "SELECT id, name FROM chatrooms ORDER BY created_at, id"
    ).fetchall()
    taken = {room_name_key(row["name"]) for row in rows}
    seen: set[str] = set()
    for row in rows:
        key = room_name_key(row["name"])
        if key not in seen:
            seen.add(key)
            continue
        counter = 2
        while True:
            suffix = f" ({counter})"
            candidate = row["name"][: MAX_ROOM_NAME_CHARS - len(suffix)] + suffix
            if room_name_key(candidate) not in taken:
                break
            counter += 1
        taken.add(room_name_key(candidate))
        seen.add(room_name_key(candidate))
        connection.execute(
            "UPDATE chatrooms SET name = ? WHERE id = ?", (candidate, row["id"])
        )


def initialize_database(settings: Settings) -> None:
    with database(settings.db_path) as connection:
        migrate_unbounded_room_chat_turns(connection)
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = FULL")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS chatrooms (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                max_agent_fanout INTEGER NOT NULL DEFAULT 4
                    CHECK (max_agent_fanout BETWEEN 1 AND 16),
                max_agent_chat_turns INTEGER NOT NULL DEFAULT 8
                    CHECK (max_agent_chat_turns >= 0),
                last_read_message_id INTEGER NOT NULL DEFAULT 0
            )"""
        )
        room_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(chatrooms)").fetchall()
        }
        if "max_agent_fanout" not in room_columns:
            connection.execute(
                "ALTER TABLE chatrooms ADD COLUMN max_agent_fanout INTEGER NOT NULL "
                "DEFAULT 4 CHECK (max_agent_fanout BETWEEN 1 AND 16)"
            )
        if "max_agent_chat_turns" not in room_columns:
            connection.execute(
                "ALTER TABLE chatrooms ADD COLUMN max_agent_chat_turns INTEGER NOT NULL "
                "DEFAULT 8 CHECK (max_agent_chat_turns >= 0)"
            )
        backfill_read_marker = "last_read_message_id" not in room_columns
        if backfill_read_marker:
            # Highest message ID the user has seen in the room; drives the unread badge.
            connection.execute(
                "ALTER TABLE chatrooms ADD COLUMN last_read_message_id INTEGER NOT NULL DEFAULT 0"
            )
        existing_tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        legacy_agents = "agents" in existing_tables
        legacy_messages = "messages" in existing_tables
        agent_columns = (
            {row[1] for row in connection.execute("PRAGMA table_info(agents)").fetchall()}
            if legacy_agents
            else set()
        )
        message_columns = (
            {row[1] for row in connection.execute("PRAGMA table_info(messages)").fetchall()}
            if legacy_messages
            else set()
        )

        now = int(time.time())
        imported_room_id: str | None = None
        needs_agent_migration = legacy_agents and "room_id" not in agent_columns
        needs_message_migration = legacy_messages and "room_id" not in message_columns
        if needs_agent_migration or needs_message_migration:
            imported_room_id = str(uuid.uuid4())
            connection.execute(
                "INSERT INTO chatrooms (id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
                (imported_room_id, "General", now, now),
            )

        if not legacy_agents:
            connection.execute(
                """CREATE TABLE agents (
                    id TEXT PRIMARY KEY,
                    room_id TEXT NOT NULL REFERENCES chatrooms(id) ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    runtime TEXT NOT NULL DEFAULT 'codex'
                        CHECK (runtime IN ('codex', 'pi')),
                    model TEXT NOT NULL DEFAULT ''
                        CHECK (length(model) <= 100),
                    reasoning_effort TEXT NOT NULL DEFAULT 'medium'
                        CHECK (reasoning_effort IN (
                            'off', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra'
                        )),
                    sandbox TEXT NOT NULL DEFAULT 'read-only'
                        CHECK (sandbox IN ('read-only', 'workspace-write', 'danger-full-access')),
                    ask_for_approval TEXT NOT NULL DEFAULT 'never'
                        CHECK (ask_for_approval IN ('on-request', 'never')),
                    codex_thread_id TEXT UNIQUE,
                    pi_session_id TEXT,
                    instructions TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                )"""
            )
        elif "room_id" not in agent_columns:
            connection.execute(
                "ALTER TABLE agents ADD COLUMN room_id TEXT REFERENCES chatrooms(id) ON DELETE CASCADE"
            )
            connection.execute("UPDATE agents SET room_id = ? WHERE room_id IS NULL", (imported_room_id,))

        agent_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(agents)").fetchall()
        }
        if "model" not in agent_columns:
            connection.execute(
                "ALTER TABLE agents ADD COLUMN model TEXT NOT NULL "
                "DEFAULT '' CHECK (length(model) <= 100)"
            )
        if "reasoning_effort" not in agent_columns:
            connection.execute(
                "ALTER TABLE agents ADD COLUMN reasoning_effort TEXT NOT NULL "
                "DEFAULT 'medium' CHECK (reasoning_effort IN "
                "('off', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra'))"
            )
        if "sandbox" not in agent_columns:
            connection.execute(
                "ALTER TABLE agents ADD COLUMN sandbox TEXT NOT NULL "
                "DEFAULT 'read-only' CHECK (sandbox IN "
                "('read-only', 'workspace-write', 'danger-full-access'))"
            )
        if "ask_for_approval" not in agent_columns:
            connection.execute(
                "ALTER TABLE agents ADD COLUMN ask_for_approval TEXT NOT NULL "
                "DEFAULT 'never' CHECK (ask_for_approval IN ('on-request', 'never'))"
            )
        if "runtime" not in agent_columns:
            connection.execute(
                "ALTER TABLE agents ADD COLUMN runtime TEXT NOT NULL DEFAULT 'codex' "
                "CHECK (runtime IN ('codex', 'pi'))"
            )
        if "pi_session_id" not in agent_columns:
            connection.execute("ALTER TABLE agents ADD COLUMN pi_session_id TEXT")
        if "instructions" not in agent_columns:
            connection.execute(
                "ALTER TABLE agents ADD COLUMN instructions TEXT NOT NULL DEFAULT ''"
            )
        migrate_agent_table_constraints(connection)

        if legacy_messages and "room_id" not in message_columns:
            connection.execute("DROP INDEX IF EXISTS messages_agent_id_id")
            connection.execute("ALTER TABLE messages RENAME TO legacy_messages")

        connection.execute(
            """CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                room_id TEXT NOT NULL REFERENCES chatrooms(id) ON DELETE CASCADE,
                agent_id TEXT REFERENCES agents(id) ON DELETE SET NULL,
                quote_message_id INTEGER REFERENCES messages(id) ON DELETE SET NULL,
                role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
                author_name TEXT NOT NULL,
                content TEXT NOT NULL,
                status TEXT NOT NULL CHECK (
                    status IN ('complete', 'queued', 'pending', 'error', 'stopped')
                ),
                created_at INTEGER NOT NULL
            )"""
        )
        if "legacy_messages" in {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }:
            if imported_room_id is None:
                raise sqlite3.DatabaseError("Legacy chat history has no destination room.")
            connection.execute(
                """INSERT INTO messages
                    (id, room_id, agent_id, role, author_name, content, status, created_at)
                    SELECT old.id, ?,
                           CASE WHEN old.role = 'assistant' THEN old.agent_id ELSE NULL END,
                           old.role,
                           CASE WHEN old.role = 'assistant' THEN COALESCE(agents.name, 'Agent') ELSE 'You' END,
                           old.content, old.status, old.created_at
                    FROM legacy_messages AS old
                    LEFT JOIN agents ON agents.id = old.agent_id""",
                (imported_room_id,),
            )
            connection.execute("DROP TABLE legacy_messages")

        message_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(messages)").fetchall()
        }
        if "quote_message_id" not in message_columns:
            connection.execute(
                "ALTER TABLE messages ADD COLUMN quote_message_id "
                "INTEGER REFERENCES messages(id) ON DELETE SET NULL"
            )

        migrate_message_status_constraint(connection)

        connection.execute(
            "CREATE INDEX IF NOT EXISTS agents_room_name ON agents(room_id, name COLLATE NOCASE)"
        )
        dedupe_room_names(connection)
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS chatrooms_name_unique "
            "ON chatrooms(name COLLATE NOCASE)"
        )
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS agents_pi_session_id_unique "
            "ON agents(pi_session_id) WHERE pi_session_id IS NOT NULL"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS messages_room_id_id ON messages(room_id, id DESC)"
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                expires_at INTEGER NOT NULL
            )"""
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS sessions_expires_at ON sessions(expires_at)"
        )
        if backfill_read_marker:
            # Existing history counts as read, so upgrading does not flag every room.
            connection.execute(
                "UPDATE chatrooms SET last_read_message_id = COALESCE("
                "(SELECT MAX(id) FROM messages WHERE messages.room_id = chatrooms.id), 0)"
            )
        connection.execute(
            "UPDATE messages SET content = ?, status = 'error' WHERE status = 'pending'",
            (GENERIC_AGENT_ERROR,),
        )
        connection.execute(
            "UPDATE messages SET content = ?, status = 'error' WHERE status = 'queued'",
            (RESTARTED_QUEUE_TEXT,),
        )
    os.chmod(settings.db_path, 0o600)


def security_event(action: str) -> None:
    LOGGER.info("security_event=%s", action)


def csrf_token_for(session_token: str) -> str:
    return hmac.new(session_token.encode("ascii"), b"chatroom-csrf-v1", hashlib.sha256).hexdigest()


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def canonical_uuid(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError):
        return None
    result = str(parsed)
    if result != value.casefold():
        return None
    return result


def pi_sessions_root(settings: Settings) -> Path:
    if settings.pi_sessions_root is not None:
        return settings.pi_sessions_root
    if os.environ.get("PI_CODING_AGENT_SESSION_DIR"):
        return Path(os.environ["PI_CODING_AGENT_SESSION_DIR"]).expanduser()
    agent_dir = Path(os.environ.get("PI_CODING_AGENT_DIR") or Path.home() / ".pi" / "agent")
    return agent_dir.expanduser() / "sessions"


def find_pi_session_dir(settings: Settings, session_id: str) -> Path | None:
    # session_id is a canonical UUID, so the pattern has no glob metacharacters.
    root = pi_sessions_root(settings)
    if not root.is_dir():
        return None
    for match in sorted(root.glob(f"*/*_{session_id}.jsonl")) + sorted(root.glob(f"*_{session_id}.jsonl")):
        if match.is_file():
            return match.parent
    return None


def pi_session_directory(settings: Settings, agent_id: str, create: bool = False) -> Path:
    valid_agent_id = canonical_uuid(agent_id)
    if valid_agent_id is None:
        raise ValueError("Invalid agent id for Pi session storage.")

    root = settings.data_dir / "pi_sessions"
    if root.is_symlink():
        raise ValueError("Pi session storage must not be a symbolic link.")
    if create:
        root.mkdir(mode=0o700, exist_ok=True)
        if root.is_symlink():
            raise ValueError("Pi session storage must not be a symbolic link.")
        os.chmod(root, 0o700)
    if not root.exists():
        return root / valid_agent_id

    resolved_root = root.resolve(strict=True)
    if resolved_root.parent != settings.data_dir:
        raise ValueError("Pi session storage is outside the application data directory.")
    agent_dir = root / valid_agent_id
    if agent_dir.is_symlink():
        raise ValueError("Pi agent session storage must not be a symbolic link.")
    if create:
        agent_dir.mkdir(mode=0o700, exist_ok=True)
        if agent_dir.is_symlink():
            raise ValueError("Pi agent session storage must not be a symbolic link.")
        os.chmod(agent_dir, 0o700)
    if agent_dir.exists():
        if not agent_dir.is_dir() or agent_dir.resolve(strict=True).parent != resolved_root:
            raise ValueError("Pi agent session storage is invalid.")
    return agent_dir


def iso_timestamp(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def duplicate_key_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key.")
        result[key] = value
    return result


def find_agent_mentions(
    message: str, agents: list[sqlite3.Row]
) -> tuple[list[sqlite3.Row], list[tuple[int, int]]]:
    candidates: list[tuple[int, int, sqlite3.Row]] = []
    for agent in agents:
        pattern = re.compile(
            r"(?<![\w@])@" + re.escape(agent["name"]) + r"(?![\w@.-])",
            re.IGNORECASE,
        )
        candidates.extend(
            (match.start(), match.end(), agent) for match in pattern.finditer(message)
        )
    candidates.sort(key=lambda item: (item[0], -(item[1] - item[0])))
    selected: list[tuple[int, int, sqlite3.Row]] = []
    last_end = -1
    for candidate in candidates:
        if candidate[0] >= last_end:
            selected.append(candidate)
            last_end = candidate[1]
    targets: dict[str, sqlite3.Row] = {}
    for _, _, agent in selected:
        targets.setdefault(agent["id"], agent)
    return list(targets.values()), [(item[0], item[1]) for item in selected]


def resolve_agent_mentions(
    message: str, agents: list[sqlite3.Row]
) -> tuple[list[sqlite3.Row], list[tuple[int, int]]]:
    targets, spans = find_agent_mentions(message, agents)
    if not targets:
        raise RequestError(400, "Mention one or more agents by name with @ to send a message.")
    return targets, spans


def clip_agent_source_message(content: str) -> str:
    if len(content) <= MAX_AGENT_SOURCE_MESSAGE_CHARS:
        return content
    marker = "…[truncated]…"
    keep = MAX_AGENT_SOURCE_MESSAGE_CHARS - len(marker)
    return marker + content[-keep:]


def serialize_agent_roster(
    agents: list[sqlite3.Row], exclude_agent_id: str | None = None
) -> str:
    names: list[str] = []
    for agent in agents:
        if agent["id"] == exclude_agent_id:
            continue
        candidate = json.dumps(
            [*names, "@" + agent["name"]], ensure_ascii=False, separators=(",", ":")
        )
        if len(candidate) > MAX_AGENT_ROSTER_CHARS:
            break
        names.append("@" + agent["name"])
    return json.dumps(names, ensure_ascii=False, separators=(",", ":"))


def agent_prompt_header(
    agent_id: str, agent_name: str, agents: list[sqlite3.Row]
) -> str:
    roster = serialize_agent_roster(agents, exclude_agent_id=agent_id)
    return (
        f"You are @{agent_name} in this chatroom. "
        f"Other agents you can @mention: {roster}. "
        "Use @name in your reply if you need to communicate with them."
    )


def message_payload(row: sqlite3.Row, content: str | None = None) -> dict[str, Any]:
    return {
        "id": row["id"],
        "agentId": row["agent_id"],
        "role": row["role"],
        "authorName": row["author_name"],
        "content": row["content"] if content is None else content,
        "quote": (
            {
                "id": row["quote_message_id"],
                "role": row["quote_role"],
                "authorName": row["quote_author_name"],
                "content": row["quote_content"],
            }
            if row["quote_message_id"] is not None and row["quote_role"] is not None
            else None
        ),
        "status": row["status"],
        "createdAt": iso_timestamp(row["created_at"]),
    }


class ChatroomServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], settings: Settings) -> None:
        self.settings = settings
        self.agent_locks: dict[str, threading.Lock] = {}
        self.agent_locks_guard = threading.Lock()
        self.room_locks: dict[str, threading.Lock] = {}
        self.room_locks_guard = threading.Lock()
        self.turn_slots = threading.BoundedSemaphore(MAX_CONCURRENT_AGENT_TURNS)
        self.request_slots = threading.BoundedSemaphore(32)
        self.processes: set[subprocess.Popen[bytes]] = set()
        self.processes_guard = threading.Lock()
        # Lock order: events_guard may take work_guard, never the reverse.
        self.work_guard = threading.Lock()
        self.workers: dict[str, AgentWorker] = {}
        self.items: dict[int, QueueItem] = {}
        self.room_epochs: dict[str, int] = {}
        self.events_guard = threading.Lock()
        self.subscribers: dict[str, set[EventSubscriber]] = {}
        self.live_replies: dict[int, LiveReply] = {}
        super().__init__(address, ChatroomHandler)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self.request_slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.request_slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.request_slots.release()

    def agent_lock(self, agent_id: str) -> threading.Lock:
        with self.agent_locks_guard:
            lock = self.agent_locks.get(agent_id)
            if lock is None:
                lock = threading.Lock()
                self.agent_locks[agent_id] = lock
            return lock

    def room_lock(self, room_id: str) -> threading.Lock:
        with self.room_locks_guard:
            lock = self.room_locks.get(room_id)
            if lock is None:
                lock = threading.Lock()
                self.room_locks[room_id] = lock
            return lock

    def acquire_room_lock(self, room_id: str) -> threading.Lock:
        lock = self.room_lock(room_id)
        if not lock.acquire(timeout=ROOM_LOCK_WAIT_SECONDS):
            raise RequestError(409, "This chatroom is busy. Try again shortly.")
        return lock

    # ---- room event bus ----

    def _publish_locked(self, room_id: str, event: dict[str, Any]) -> None:
        for subscriber in self.subscribers.get(room_id, ()):
            with subscriber.condition:
                if subscriber.overflow or subscriber.closed:
                    continue
                if len(subscriber.events) >= MAX_EVENT_BACKLOG:
                    subscriber.overflow = True
                    subscriber.events.clear()
                else:
                    subscriber.events.append(event)
                subscriber.condition.notify()

    def publish(self, room_id: str, event: dict[str, Any]) -> None:
        with self.events_guard:
            self._publish_locked(room_id, event)

    def publish_notice(self, room_id: str, message: str) -> None:
        self.publish(room_id, {"type": "notice", "message": message})

    def publish_activity(self, room_id: str) -> None:
        with self.events_guard:
            self._publish_locked(
                room_id,
                {
                    "type": "activity",
                    "activeCount": self.active_count(room_id),
                    "queuedCount": self.queued_in_room(room_id),
                },
            )

    def _message_payload_locked(self, row: sqlite3.Row) -> dict[str, Any]:
        content = None
        activity = None
        if row["status"] == "pending":
            live = self.live_replies.get(row["id"])
            if live is not None:
                content = "".join(live.parts)
                activity = live.activity_payload(row["id"])
        payload = message_payload(row, content)
        if activity is not None:
            payload["activity"] = activity
        return payload

    def message_payloads(self, rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
        with self.events_guard:
            return [self._message_payload_locked(row) for row in rows]

    def publish_messages(self, room_id: str, message_ids: list[int]) -> None:
        if not message_ids:
            return
        placeholders = ",".join("?" for _ in message_ids)
        try:
            with database(self.settings.db_path) as connection:
                rows = connection.execute(
                    MESSAGE_SELECT
                    + f" WHERE message.room_id = ? AND message.id IN ({placeholders})"
                    " ORDER BY message.id",
                    (room_id, *message_ids),
                ).fetchall()
        except sqlite3.Error as exc:
            LOGGER.error("message_publish_failed type=%s", type(exc).__name__)
            return
        with self.events_guard:
            for row in rows:
                self._publish_locked(
                    room_id,
                    {"type": "message", "message": self._message_payload_locked(row)},
                )

    def subscribe(self, room_id: str) -> tuple[EventSubscriber, dict[str, Any]]:
        subscriber = EventSubscriber(room_id)
        # The snapshot and registration are atomic with live reply updates,
        # so later delta offsets always continue the snapshot content.
        with self.events_guard:
            with database(self.settings.db_path) as connection:
                room = connection.execute(
                    "SELECT id FROM chatrooms WHERE id = ?", (room_id,)
                ).fetchone()
                if room is None:
                    raise RequestError(404, "Chatroom not found.")
                rows = connection.execute(
                    MESSAGE_SELECT
                    + " WHERE message.room_id = ? ORDER BY message.id DESC LIMIT ?",
                    (room_id, HISTORY_PAGE_SIZE),
                ).fetchall()
            messages = [self._message_payload_locked(row) for row in reversed(rows)]
            self.subscribers.setdefault(room_id, set()).add(subscriber)
            snapshot = {
                "type": "snapshot",
                "messages": messages,
                "hasMore": len(rows) == HISTORY_PAGE_SIZE,
                "nextBefore": messages[0]["id"] if messages else None,
                "activeCount": self.active_count(room_id),
                "queuedCount": self.queued_in_room(room_id),
            }
        return subscriber, snapshot

    def unsubscribe(self, subscriber: EventSubscriber) -> None:
        with self.events_guard:
            subscribers = self.subscribers.get(subscriber.room_id)
            if subscribers is not None:
                subscribers.discard(subscriber)
                if not subscribers:
                    del self.subscribers[subscriber.room_id]

    def close_room_subscribers(self, room_id: str, event: dict[str, Any]) -> None:
        with self.events_guard:
            subscribers = self.subscribers.pop(room_id, set())
        for subscriber in subscribers:
            with subscriber.condition:
                subscriber.events.append(event)
                subscriber.closed = True
                subscriber.condition.notify()

    @staticmethod
    def next_events(
        subscriber: EventSubscriber, timeout: float
    ) -> tuple[list[dict[str, Any]], bool, bool]:
        with subscriber.condition:
            if not subscriber.events and not subscriber.overflow and not subscriber.closed:
                subscriber.condition.wait(timeout)
            events = list(subscriber.events)
            subscriber.events.clear()
            return events, subscriber.overflow, subscriber.closed

    # ---- live reply buffers ----

    def start_live_reply(self, message_id: int) -> None:
        with self.events_guard:
            self.live_replies[message_id] = LiveReply()

    def append_live_reply(self, room_id: str, message_id: int, text: str) -> None:
        with self.events_guard:
            live = self.live_replies.get(message_id)
            if live is None:
                return
            offset = live.length
            live.parts.append(text)
            live.length += utf16_length(text)
            self._publish_locked(
                room_id,
                {"type": "delta", "id": message_id, "offset": offset, "text": text},
            )

    def set_live_activity(self, room_id: str, message_id: int, kind: str, label: str) -> None:
        label = activity_label(label)
        with self.events_guard:
            live = self.live_replies.get(message_id)
            if live is None:
                return
            live.activity_at = time.time()
            if kind == "error":
                live.last_error = label
            if live.activity_kind == kind and live.activity_label == label:
                return
            live.activity_kind = kind
            live.activity_label = label
            self._publish_locked(
                room_id, {"type": "progress", **live.activity_payload(message_id)}
            )

    def live_last_error(self, message_id: int) -> str:
        with self.events_guard:
            live = self.live_replies.get(message_id)
            return live.last_error if live is not None else ""

    def live_reply_text(self, message_id: int) -> str:
        with self.events_guard:
            live = self.live_replies.get(message_id)
            return "".join(live.parts) if live is not None else ""

    def end_live_reply(self, message_id: int) -> None:
        with self.events_guard:
            self.live_replies.pop(message_id, None)

    # ---- per-agent FIFO queues ----

    def room_epoch(self, room_id: str) -> int:
        with self.work_guard:
            return self.room_epochs.get(room_id, 0)

    def active_count(self, room_id: str) -> int:
        with self.work_guard:
            return sum(1 for item in self.items.values() if item.room_id == room_id)

    def queued_in_room(self, room_id: str) -> int:
        with self.work_guard:
            return sum(
                1
                for item in self.items.values()
                if item.room_id == room_id and item.message_id is None
            )

    def queued_count(self, agent_id: str) -> int:
        with self.work_guard:
            worker = self.workers.get(agent_id)
            return len(worker.queue) if worker is not None else 0

    def enqueue_item(self, item: QueueItem) -> bool:
        start = False
        with self.work_guard:
            if self.room_epochs.get(item.room_id, 0) != item.budget.epoch:
                return False
            worker = self.workers.get(item.agent_id)
            if worker is None:
                worker = AgentWorker(item.room_id, item.agent_id)
                self.workers[item.agent_id] = worker
            worker.queue.append(item)
            self.items[item.key] = item
            if not worker.running:
                worker.running = True
                start = True
        if start:
            threading.Thread(
                target=self.worker_loop,
                args=(worker,),
                name=f"agent-worker-{item.agent_id[:8]}",
                daemon=True,
            ).start()
        return True

    def enqueue_all(self, items: list[QueueItem]) -> int:
        return sum(1 for item in items if self.enqueue_item(item))

    def cancel_items(self, predicate: Any) -> int:
        removed: list[QueueItem] = []
        running: list[QueueItem] = []
        with self.work_guard:
            for worker in self.workers.values():
                kept: deque[QueueItem] = deque()
                for item in worker.queue:
                    (removed if predicate(item) else kept).append(item)
                worker.queue = kept
                if worker.current is not None and predicate(worker.current):
                    running.append(worker.current)
            for item in removed:
                self.items.pop(item.key, None)
        # Removed items never created a chat message, so dropping them is enough.
        for item in running + removed:
            item.control.cancel()
        for room_id in {item.room_id for item in removed}:
            self.publish_activity(room_id)
        return len(removed) + len(running)

    def stop_room(self, room_id: str) -> int:
        with self.work_guard:
            self.room_epochs[room_id] = self.room_epochs.get(room_id, 0) + 1
        return self.cancel_items(lambda item: item.room_id == room_id)

    def cancel_agent(self, agent_id: str) -> int:
        return self.cancel_items(lambda item: item.agent_id == agent_id)

    def forget_idle_workers(self, agent_ids: list[str]) -> None:
        with self.work_guard:
            for agent_id in agent_ids:
                worker = self.workers.get(agent_id)
                if worker is not None and not worker.running and not worker.queue:
                    del self.workers[agent_id]

    def fail_started(self, item: QueueItem) -> None:
        if item.message_id is None:
            return
        self.end_live_reply(item.message_id)
        try:
            with database(self.settings.db_path) as connection:
                cursor = connection.execute(
                    "UPDATE messages SET status = 'error', content = ? "
                    "WHERE id = ? AND status = 'pending'",
                    (GENERIC_AGENT_ERROR, item.message_id),
                )
                changed = cursor.rowcount == 1
        except sqlite3.Error as exc:
            LOGGER.error("pending_message_update_failed type=%s", type(exc).__name__)
            return
        if changed:
            self.publish_messages(item.room_id, [item.message_id])

    def worker_loop(self, worker: AgentWorker) -> None:
        while True:
            with self.work_guard:
                if not worker.queue:
                    worker.running = False
                    worker.current = None
                    return
                item = worker.queue.popleft()
                worker.current = item
            try:
                self.process_item(item)
            except Exception as exc:
                LOGGER.error("agent_queue_item_failed type=%s", type(exc).__name__)
                self.fail_started(item)
            finally:
                with self.work_guard:
                    worker.current = None
                    self.items.pop(item.key, None)
                self.publish_activity(item.room_id)

    def process_item(self, item: QueueItem) -> None:
        control = item.control
        has_slot = acquire_unless_cancelled(self.turn_slots, control)
        agent_lock = self.agent_lock(item.agent_id)
        has_lock = has_slot and acquire_unless_cancelled(agent_lock, control)
        agent: sqlite3.Row | None = None
        result: ReplyResult | None = None
        try:
            if not has_lock:
                return
            prepared = self.begin_item(item)
            if prepared is None:
                return
            agent, roster = prepared
            result = self.run_item_reply(item, agent, roster)
        finally:
            if has_lock:
                agent_lock.release()
            if has_slot:
                self.turn_slots.release()
        # Relays run after the agent lock is released so agent deletion
        # (which holds the room lock while waiting on agent locks) cannot deadlock.
        if agent is not None and result is not None and result.success and not control.is_cancelled():
            self.enqueue_relays(item, agent, result.reply)

    def begin_item(
        self, item: QueueItem
    ) -> tuple[sqlite3.Row, list[sqlite3.Row]] | None:
        # Create the visible chat message only now, when the agent starts.
        if item.control.is_cancelled():
            return None
        try:
            with database(self.settings.db_path) as connection:
                agent = connection.execute(
                    "SELECT id, name, runtime, model, reasoning_effort, "
                    "sandbox, ask_for_approval, codex_thread_id, pi_session_id, instructions "
                    "FROM agents WHERE id = ? AND room_id = ?",
                    (item.agent_id, item.room_id),
                ).fetchone()
                if agent is None:
                    return None
                quote_id = item.quote_message_id
                if quote_id is not None and connection.execute(
                    "SELECT 1 FROM messages WHERE id = ? AND room_id = ?",
                    (quote_id, item.room_id),
                ).fetchone() is None:
                    quote_id = None
                now = int(time.time())
                cursor = connection.execute(
                    """INSERT INTO messages
                       (room_id, agent_id, quote_message_id, role, author_name,
                        content, status, created_at)
                       VALUES (?, ?, ?, 'assistant', ?, '', 'pending', ?)""",
                    (item.room_id, agent["id"], quote_id, agent["name"], now),
                )
                item.message_id = cursor.lastrowid
                roster = connection.execute(
                    "SELECT id, name FROM agents WHERE room_id = ? "
                    "ORDER BY name COLLATE NOCASE",
                    (item.room_id,),
                ).fetchall()
                connection.execute(
                    "UPDATE agents SET updated_at = ? WHERE id = ?", (now, agent["id"])
                )
                connection.execute(
                    "UPDATE chatrooms SET updated_at = ? WHERE id = ?",
                    (now, item.room_id),
                )
        except sqlite3.Error as exc:
            LOGGER.error("agent_turn_start_failed type=%s", type(exc).__name__)
            item.message_id = None
            self.publish_notice(item.room_id, f"@{item.agent_name}: {GENERIC_AGENT_ERROR}")
            return None
        self.start_live_reply(item.message_id)
        self.publish_messages(item.room_id, [item.message_id])
        self.publish_activity(item.room_id)
        return agent, roster

    def run_item_reply(
        self, item: QueueItem, agent: sqlite3.Row, roster: list[sqlite3.Row]
    ) -> ReplyResult:
        control = item.control
        header = agent_prompt_header(agent["id"], agent["name"], roster)
        reply = ""
        success = False
        failure_message = GENERIC_AGENT_ERROR
        last_checkpoint_at = 0.0

        def forward_delta(text: str) -> None:
            nonlocal last_checkpoint_at
            text = clean_text(text)
            if not text:
                return
            self.append_live_reply(item.room_id, item.message_id, text)
            self.set_live_activity(item.room_id, item.message_id, "writing", "Writing")
            now = time.monotonic()
            if now - last_checkpoint_at < 0.25:
                return
            last_checkpoint_at = now
            try:
                with database(self.settings.db_path) as connection:
                    connection.execute(
                        "UPDATE messages SET content = ? WHERE id = ? AND status = 'pending'",
                        (self.live_reply_text(item.message_id)[:MAX_REPLY_CHARS], item.message_id),
                    )
            except sqlite3.Error as exc:
                LOGGER.error("agent_stream_checkpoint_failed type=%s", type(exc).__name__)

        def forward_activity(kind: str, label: str) -> None:
            self.set_live_activity(item.room_id, item.message_id, kind, label)

        try:
            session_id, reply = run_agent_turn(
                server=self,
                agent_id=agent["id"],
                runtime=agent["runtime"],
                identity_header=header,
                instructions=agent["instructions"],
                existing_codex_thread_id=agent["codex_thread_id"],
                existing_pi_session_id=agent["pi_session_id"],
                model=agent["model"],
                reasoning_effort=agent["reasoning_effort"],
                sandbox=agent["sandbox"],
                ask_for_approval=agent["ask_for_approval"],
                prompt=item.prompt,
                work_control=control,
                on_delta=forward_delta,
                on_activity=forward_activity,
            )
            reply = clean_text(reply)
            success = bool(reply.strip()) and session_id is not None
        except Exception as exc:
            if not control.is_cancelled():
                failure_message = agent_failure_message(exc, self.settings.agent_timeout_seconds)
                last_error = self.live_last_error(item.message_id)
                if last_error and not isinstance(exc, TimeoutError):
                    failure_message = f"The agent could not complete this reply. Last error: {last_error}"
                LOGGER.error(
                    "agent_turn_failed runtime=%s type=%s", agent["runtime"], type(exc).__name__
                )

        stopped = control.is_cancelled()
        if stopped:
            success = False
            if not reply:
                reply = self.live_reply_text(item.message_id)
        status = "stopped" if stopped else "complete" if success else "error"
        stored_reply = reply[:MAX_REPLY_CHARS]
        if stopped and not stored_reply:
            stored_reply = STOPPED_REPLY_TEXT
        elif not success and not stored_reply:
            stored_reply = failure_message
        try:
            with database(self.settings.db_path) as connection:
                cursor = connection.execute(
                    "UPDATE messages SET content = ?, status = ? "
                    "WHERE id = ? AND status = 'pending'",
                    (stored_reply, status, item.message_id),
                )
                if cursor.rowcount != 1:
                    raise sqlite3.DatabaseError("Pending reply was not found.")
                now = int(time.time())
                connection.execute(
                    "UPDATE agents SET updated_at = ? WHERE id = ?", (now, agent["id"])
                )
                connection.execute(
                    "UPDATE chatrooms SET updated_at = ? WHERE id = ?", (now, item.room_id)
                )
        except sqlite3.Error as exc:
            LOGGER.error("agent_reply_save_failed type=%s", type(exc).__name__)
            success = False
            status = "error"
            failure_message = GENERIC_AGENT_ERROR
        self.end_live_reply(item.message_id)
        self.publish_messages(item.room_id, [item.message_id])
        if status == "error":
            self.publish_notice(item.room_id, f"@{agent['name']}: {failure_message}")
        return ReplyResult(success=success, status=status, reply=stored_reply)

    def enqueue_relays(self, item: QueueItem, agent: sqlite3.Row, reply: str) -> None:
        room_id = item.room_id
        lock = self.room_lock(room_id)
        if not lock.acquire(timeout=RELAY_ROOM_LOCK_WAIT_SECONDS):
            self.publish_notice(room_id, "The chatroom was busy; agent mentions were skipped.")
            return
        notices: list[str] = []
        new_items: list[QueueItem] = []
        try:
            try:
                with database(self.settings.db_path) as connection:
                    room = connection.execute(
                        "SELECT max_agent_fanout FROM chatrooms WHERE id = ?", (room_id,)
                    ).fetchone()
                    if room is None:
                        return
                    room_agents = connection.execute(
                        "SELECT id, name FROM agents WHERE room_id = ? "
                        "ORDER BY name COLLATE NOCASE",
                        (room_id,),
                    ).fetchall()
                    mentioned, _ = find_agent_mentions(reply, room_agents)
                    mentioned = [target for target in mentioned if target["id"] != agent["id"]]
                    if not mentioned:
                        return
                    fanout = room["max_agent_fanout"]
                    if len(mentioned) > fanout:
                        notices.append(
                            f"Only the first {fanout} agent mentions in one reply can start a response."
                        )
                        mentioned = mentioned[:fanout]
                    budget = item.budget
                    prompt = (
                        f"Message from @{agent['name']}: {clip_agent_source_message(reply)}"
                    )
                    for target in mentioned:
                        if budget.epoch != self.room_epoch(room_id):
                            break
                        if budget.remaining <= 0:
                            if not budget.limit_notified:
                                budget.limit_notified = True
                                notices.append(
                                    "Agent follow-up replies are disabled in this chatroom."
                                    if budget.limit == 0
                                    else f"Agent discussion stopped after {budget.limit} replies for this user message."
                                )
                            break
                        if self.queued_count(target["id"]) >= MAX_AGENT_QUEUE_ITEMS:
                            notices.append(
                                f"@{target['name']} has too many queued messages; this mention was skipped."
                            )
                            continue
                        budget.remaining -= 1
                        new_items.append(
                            QueueItem(
                                room_id=room_id,
                                agent_id=target["id"],
                                agent_name=target["name"],
                                prompt=prompt,
                                budget=budget,
                                quote_message_id=item.message_id,
                            )
                        )
            except sqlite3.Error as exc:
                LOGGER.error("agent_relay_failed type=%s", type(exc).__name__)
                return
            self.enqueue_all(new_items)
        finally:
            lock.release()
        if new_items:
            self.publish_activity(room_id)
        for notice in notices:
            self.publish_notice(room_id, notice)

    def track_process(
        self, process: subprocess.Popen[bytes], control: AgentWorkControl
    ) -> None:
        with self.processes_guard:
            self.processes.add(process)
        control.track_process(process)

    def untrack_process(
        self, process: subprocess.Popen[bytes], control: AgentWorkControl
    ) -> None:
        with self.processes_guard:
            self.processes.discard(process)
        control.untrack_process(process)

    def server_close(self) -> None:
        with self.processes_guard:
            active = list(self.processes)
        for process in active:
            terminate_process(process)
        super().server_close()

    def handle_error(self, request: Any, client_address: Any) -> None:
        LOGGER.error("request_failed")


def session_columns(runtime: str, session_id: str | None) -> tuple[str | None, str | None]:
    """Map an agent's session ID to (codex_thread_id, pi_session_id)."""
    return (session_id, None) if runtime == "codex" else (None, session_id)


SESSION_TAKEN = "This session ID is already used by another agent."


class ChatroomHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def __init__(self, request: Any, client_address: Any, server: Any) -> None:
        self.event_write_lock = threading.Lock()
        super().__init__(request, client_address, server)

    @property
    def settings(self) -> Settings:
        return self.server.settings  # type: ignore[attr-defined]

    @property
    def chatroom_server(self) -> ChatroomServer:
        return self.server  # type: ignore[return-value]

    def log_message(self, format_string: str, *args: Any) -> None:
        return

    def end_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; "
            "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
        )
        super().end_headers()

    def send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_bytes(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_error_json(self, error: RequestError) -> None:
        self.send_json(error.status, {"error": error.message})

    def verify_host(self) -> None:
        host = self.headers.get("Host", "").casefold()
        allowed_hosts = {
            f"{self.settings.host}:{self.settings.port}".casefold(),
            f"localhost:{self.settings.port}".casefold(),
        }
        if host not in allowed_hosts:
            raise RequestError(403, "Request host was rejected.")

    def verify_origin(self) -> None:
        origin = self.headers.get("Origin")
        host = self.headers.get("Host")
        if not origin or not host:
            raise RequestError(403, "Request origin was rejected.")
        try:
            parsed = urlsplit(origin)
        except ValueError as exc:
            raise RequestError(403, "Request origin was rejected.") from exc
        if (
            parsed.scheme != "http"
            or parsed.netloc.casefold() != host.casefold()
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
            or parsed.username
            or parsed.password
        ):
            raise RequestError(403, "Request origin was rejected.")

    def read_json_body(self) -> dict[str, Any]:
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().casefold()
        if content_type != "application/json":
            raise RequestError(415, "JSON content is required.")
        if self.headers.get("Transfer-Encoding"):
            raise RequestError(400, "Unsupported request encoding.")
        length_text = self.headers.get("Content-Length", "")
        if not re.fullmatch(r"[0-9]{1,8}", length_text):
            raise RequestError(411, "A valid Content-Length is required.")
        length = int(length_text)
        if length > MAX_REQUEST_BYTES:
            raise RequestError(413, "Request body is too large.")
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise RequestError(400, "Request body was incomplete.")
        try:
            payload = json.loads(raw.decode("utf-8"), object_pairs_hook=duplicate_key_object)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
            raise RequestError(400, "Request body must be valid JSON.") from exc
        if not isinstance(payload, dict):
            raise RequestError(400, "Request body must be a JSON object.")
        return payload

    def get_session(self) -> tuple[str, str] | None:
        cookie_header = self.headers.get("Cookie", "")
        try:
            cookie = SimpleCookie()
            cookie.load(cookie_header)
        except CookieError:
            return None
        item = cookie.get(COOKIE_NAME)
        if item is None or not item.value or len(item.value) > 128:
            return None
        session_token = item.value
        try:
            digest = token_hash(session_token)
        except UnicodeEncodeError:
            return None
        now = int(time.time())
        with database(self.settings.db_path) as connection:
            row = connection.execute(
                "SELECT expires_at FROM sessions WHERE token_hash = ?",
                (digest,),
            ).fetchone()
            if row is None:
                return None
            if row["expires_at"] <= now:
                connection.execute("DELETE FROM sessions WHERE token_hash = ?", (digest,))
                return None
        return session_token, digest

    def require_session(self, csrf: bool = False) -> tuple[str, str]:
        session = self.get_session()
        if session is None:
            raise RequestError(401, "The local session expired. Refresh the page to continue.")
        session_token, digest = session
        if csrf:
            supplied = self.headers.get("X-CSRF-Token", "")
            expected = csrf_token_for(session_token)
            if not supplied or not hmac.compare_digest(supplied, expected):
                raise RequestError(403, "Request token was rejected.")
        return session_token, digest

    def set_session_cookie(self, token: str, max_age: int) -> None:
        value = f"{COOKIE_NAME}={token}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Strict"
        self.send_header("Set-Cookie", value)

    def create_session(self) -> tuple[str, str]:
        session_token = secrets.token_urlsafe(32)
        digest = token_hash(session_token)
        now = int(time.time())
        with database(self.settings.db_path) as connection:
            connection.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
            connection.execute(
                "INSERT INTO sessions (token_hash, expires_at) VALUES (?, ?)",
                (digest, now + SESSION_TTL_SECONDS),
            )
        return session_token, digest

    def send_session(self, token: str) -> None:
        body = json.dumps(
            {"csrfToken": csrf_token_for(token)}, separators=(",", ":")
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.set_session_cookie(token, SESSION_TTL_SECONDS)
        self.end_headers()
        self.wfile.write(body)

    def get_query(self, allowed: set[str]) -> dict[str, str]:
        raw_query = urlsplit(self.path).query
        if not raw_query:
            # Python 3.10's strict parse_qs rejects an empty query string.
            return {}
        try:
            query = parse_qs(raw_query, keep_blank_values=True, strict_parsing=True)
        except ValueError as exc:
            raise RequestError(400, "Invalid query parameters.") from exc
        if set(query) - allowed or any(len(values) != 1 for values in query.values()):
            raise RequestError(400, "Invalid query parameters.")
        return {key: values[0] for key, values in query.items()}

    def do_GET(self) -> None:
        try:
            self.verify_host()
            self.route_get()
        except RequestError as exc:
            self.send_error_json(exc)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            LOGGER.error("request_failed type=%s", type(exc).__name__)
            try:
                self.send_json(500, {"error": "The request could not be completed."})
            except (BrokenPipeError, ConnectionResetError):
                return

    def route_get(self) -> None:
        path = urlsplit(self.path).path
        if path == "/" or (path.startswith("/rooms/") and len(path) > len("/rooms/")):
            self.send_bytes(200, (STATIC_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
            return
        if path == "/static/app.js":
            self.send_bytes(200, (STATIC_DIR / "app.js").read_bytes(), "text/javascript; charset=utf-8")
            return
        if path == "/static/styles.css":
            self.send_bytes(200, (STATIC_DIR / "styles.css").read_bytes(), "text/css; charset=utf-8")
            return
        vendor_file = VENDOR_FILES.get(path)
        if vendor_file is not None:
            self.send_bytes(
                200, (STATIC_DIR / "vendor" / vendor_file).read_bytes(), "text/javascript; charset=utf-8"
            )
            return
        if path == "/api/session":
            session = self.get_session()
            if session is None:
                session_token, _ = self.create_session()
            else:
                session_token, _ = session
            self.send_session(session_token)
            return
        if path == "/api/room-templates":
            self.require_session()
            self.send_json(
                200,
                {
                    "templates": [
                        room_template_payload(template_id, template)
                        for template_id, template in ROOM_TEMPLATES.items()
                    ]
                },
            )
            return
        if path == "/api/rooms":
            self.require_session()
            with database(self.settings.db_path) as connection:
                rows = connection.execute(
                    """SELECT chatrooms.id, chatrooms.name, chatrooms.created_at,
                              chatrooms.updated_at, chatrooms.max_agent_fanout,
                              chatrooms.max_agent_chat_turns,
                              COUNT(DISTINCT agents.id) AS agent_count,
                              COUNT(DISTINCT messages.id) AS message_count,
                              (SELECT last.status FROM messages AS last
                                WHERE last.room_id = chatrooms.id AND last.role = 'assistant'
                                ORDER BY last.id DESC LIMIT 1) AS last_reply_status,
                              (SELECT COUNT(*) FROM messages AS fresh
                                WHERE fresh.room_id = chatrooms.id AND fresh.role = 'assistant'
                                  AND fresh.status <> 'pending'
                                  AND fresh.id > chatrooms.last_read_message_id) AS unread_count
                       FROM chatrooms
                       LEFT JOIN agents ON agents.room_id = chatrooms.id
                       LEFT JOIN messages ON messages.room_id = chatrooms.id
                       GROUP BY chatrooms.id
                       ORDER BY chatrooms.updated_at DESC, chatrooms.id ASC"""
                ).fetchall()
            server = self.chatroom_server
            self.send_json(
                200,
                {
                    "rooms": [
                        {
                            "id": row["id"],
                            "name": row["name"],
                            "maxAgentFanout": row["max_agent_fanout"],
                            "maxAgentChatTurns": row["max_agent_chat_turns"],
                            "createdAt": iso_timestamp(row["created_at"]),
                            "updatedAt": iso_timestamp(row["updated_at"]),
                            "agentCount": row["agent_count"],
                            "messageCount": row["message_count"],
                            # Live status for the sidebar: running and queued replies,
                            # plus how the latest reply ended.
                            "activeCount": server.active_count(row["id"]),
                            "queuedCount": server.queued_in_room(row["id"]),
                            "lastReplyStatus": row["last_reply_status"],
                            # Finished agent replies newer than the room's read marker.
                            "unreadCount": row["unread_count"],
                        }
                        for row in rows
                    ]
                },
            )
            return

        match = re.fullmatch(r"/api/rooms/([0-9a-fA-F-]{36})", path)
        if match:
            self.require_session()
            room_id = canonical_uuid(match.group(1))
            if room_id is None:
                raise RequestError(404, "Chatroom not found.")
            with database(self.settings.db_path) as connection:
                room = connection.execute(
                    """SELECT id, name, created_at, updated_at,
                              max_agent_fanout, max_agent_chat_turns
                       FROM chatrooms WHERE id = ?""",
                    (room_id,),
                ).fetchone()
                if room is None:
                    raise RequestError(404, "Chatroom not found.")
                rows = connection.execute(
                    """SELECT agents.id, agents.name, agents.model,
                              agents.runtime, agents.reasoning_effort,
                              agents.sandbox, agents.ask_for_approval,
                              agents.codex_thread_id, agents.pi_session_id,
                              agents.instructions,
                              agents.created_at, agents.updated_at,
                              COUNT(messages.id) AS message_count
                       FROM agents
                       LEFT JOIN messages ON messages.agent_id = agents.id
                       WHERE agents.room_id = ?
                       GROUP BY agents.id
                       ORDER BY agents.created_at ASC, agents.rowid ASC""",
                    (room_id,),
                ).fetchall()
            self.send_json(
                200,
                {
                    "room": {
                        "id": room["id"],
                        "name": room["name"],
                        "maxAgentFanout": room["max_agent_fanout"],
                        "maxAgentChatTurns": room["max_agent_chat_turns"],
                        "createdAt": iso_timestamp(room["created_at"]),
                        "updatedAt": iso_timestamp(room["updated_at"]),
                    },
                    "agents": [
                        {
                            "id": row["id"],
                            "name": row["name"],
                            "runtime": row["runtime"],
                            "model": row["model"],
                            "reasoningEffort": row["reasoning_effort"],
                            "sandbox": row["sandbox"],
                            "askForApproval": row["ask_for_approval"],
                            "instructions": row["instructions"],
                            "hasSession": (
                                row["codex_thread_id"] is not None
                                or row["pi_session_id"] is not None
                            ),
                            "sessionId": row["codex_thread_id"] or row["pi_session_id"],
                            "createdAt": iso_timestamp(row["created_at"]),
                            "updatedAt": iso_timestamp(row["updated_at"]),
                            "messageCount": row["message_count"],
                        }
                        for row in rows
                    ],
                },
            )
            return

        match = re.fullmatch(r"/api/rooms/([0-9a-fA-F-]{36})/messages", path)
        if match:
            self.require_session()
            room_id = canonical_uuid(match.group(1))
            if room_id is None:
                raise RequestError(404, "Chatroom not found.")
            query = self.get_query({"before", "limit"})
            try:
                limit = int(query.get("limit", str(HISTORY_PAGE_SIZE)))
                before = int(query["before"]) if "before" in query else None
            except ValueError as exc:
                raise RequestError(400, "Invalid history cursor.") from exc
            if limit < 1 or limit > 60 or (before is not None and before < 1):
                raise RequestError(400, "Invalid history cursor.")
            with database(self.settings.db_path) as connection:
                room = connection.execute("SELECT id FROM chatrooms WHERE id = ?", (room_id,)).fetchone()
                if room is None:
                    raise RequestError(404, "Chatroom not found.")
                if before is None:
                    rows = connection.execute(
                        MESSAGE_SELECT
                        + " WHERE message.room_id = ? ORDER BY message.id DESC LIMIT ?",
                        (room_id, limit),
                    ).fetchall()
                else:
                    rows = connection.execute(
                        MESSAGE_SELECT
                        + " WHERE message.room_id = ? AND message.id < ?"
                        " ORDER BY message.id DESC LIMIT ?",
                        (room_id, before, limit),
                    ).fetchall()
            has_more = len(rows) == limit
            messages = self.chatroom_server.message_payloads(list(reversed(rows)))
            self.send_json(
                200,
                {
                    "messages": messages,
                    "activeCount": self.chatroom_server.active_count(room_id),
                    "hasMore": has_more,
                    "nextBefore": messages[0]["id"] if messages else None,
                },
            )
            return

        match = re.fullmatch(r"/api/rooms/([0-9a-fA-F-]{36})/events", path)
        if match:
            self.require_session()
            room_id = canonical_uuid(match.group(1))
            if room_id is None:
                raise RequestError(404, "Chatroom not found.")
            self.get_query(set())
            self.stream_room_events(room_id)
            return
        raise RequestError(404, "Page not found.")

    def stream_room_events(self, room_id: str) -> None:
        server = self.chatroom_server
        subscriber, snapshot = server.subscribe(room_id)
        try:
            self.begin_event_stream()
            if not self.send_raw(b"retry: 1000\n\n") or not self.send_event(snapshot):
                return
            while True:
                events, overflow, closed = server.next_events(
                    subscriber, EVENT_KEEPALIVE_SECONDS
                )
                for event in events:
                    if not self.send_event(event):
                        return
                if overflow:
                    self.send_event({"type": "resync"})
                    return
                if closed:
                    return
                if not events and not self.send_raw(b": keepalive\n\n"):
                    return
        finally:
            server.unsubscribe(subscriber)

    def do_POST(self) -> None:
        try:
            self.verify_host()
            self.verify_origin()
            self.route_post()
        except RequestError as exc:
            self.close_connection = True
            self.send_error_json(exc)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            self.close_connection = True
            LOGGER.error("request_failed type=%s", type(exc).__name__)
            try:
                self.send_json(500, {"error": "The request could not be completed."})
            except (BrokenPipeError, ConnectionResetError):
                return

    def route_post(self) -> None:
        path = urlsplit(self.path).path
        if path == "/api/rooms":
            self.create_room()
            return
        match = re.fullmatch(r"/api/rooms/([0-9a-fA-F-]{36})/agents", path)
        if match:
            room_id = canonical_uuid(match.group(1))
            if room_id is None:
                raise RequestError(404, "Chatroom not found.")
            self.create_agent(room_id)
            return
        match = re.fullmatch(r"/api/rooms/([0-9a-fA-F-]{36})/read", path)
        if match:
            room_id = canonical_uuid(match.group(1))
            if room_id is None:
                raise RequestError(404, "Chatroom not found.")
            self.mark_room_read(room_id)
            return
        match = re.fullmatch(r"/api/rooms/([0-9a-fA-F-]{36})/stop", path)
        if match:
            room_id = canonical_uuid(match.group(1))
            if room_id is None:
                raise RequestError(404, "Chatroom not found.")
            self.stop_room_work(room_id)
            return
        match = re.fullmatch(r"/api/rooms/([0-9a-fA-F-]{36})/messages", path)
        if match:
            room_id = canonical_uuid(match.group(1))
            if room_id is None:
                raise RequestError(404, "Chatroom not found.")
            self.post_message(room_id)
            return
        raise RequestError(404, "Page not found.")

    def do_PATCH(self) -> None:
        try:
            self.verify_host()
            self.verify_origin()
            path = urlsplit(self.path).path
            agent_match = re.fullmatch(r"/api/agents/([0-9a-fA-F-]{36})", path)
            room_match = re.fullmatch(r"/api/rooms/([0-9a-fA-F-]{36})", path)
            if agent_match:
                agent_id = canonical_uuid(agent_match.group(1))
                if agent_id is None:
                    raise RequestError(404, "Agent not found.")
                self.rename_agent(agent_id)
            elif room_match:
                room_id = canonical_uuid(room_match.group(1))
                if room_id is None:
                    raise RequestError(404, "Chatroom not found.")
                self.rename_room(room_id)
            else:
                raise RequestError(405, "Method not allowed.")
        except RequestError as exc:
            self.close_connection = True
            self.send_error_json(exc)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            self.close_connection = True
            LOGGER.error("request_failed type=%s", type(exc).__name__)
            try:
                self.send_json(500, {"error": "The request could not be completed."})
            except (BrokenPipeError, ConnectionResetError):
                return

    def do_DELETE(self) -> None:
        self.close_connection = True
        try:
            self.verify_host()
            self.verify_origin()
            path = urlsplit(self.path).path
            room_match = re.fullmatch(r"/api/rooms/([0-9a-fA-F-]{36})", path)
            agent_match = re.fullmatch(r"/api/agents/([0-9a-fA-F-]{36})", path)
            if room_match:
                room_id = canonical_uuid(room_match.group(1))
                if room_id is None:
                    raise RequestError(404, "Chatroom not found.")
                self.delete_room(room_id)
            elif agent_match:
                agent_id = canonical_uuid(agent_match.group(1))
                if agent_id is None:
                    raise RequestError(404, "Agent not found.")
                self.delete_agent(agent_id)
            else:
                raise RequestError(404, "Page not found.")
        except RequestError as exc:
            self.close_connection = True
            self.send_error_json(exc)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            self.close_connection = True
            LOGGER.error("request_failed type=%s", type(exc).__name__)
            try:
                self.send_json(500, {"error": "The request could not be completed."})
            except (BrokenPipeError, ConnectionResetError):
                return

    def create_room(self) -> None:
        self.require_session(csrf=True)
        payload = self.read_json_body()
        if "name" not in payload or not set(payload) <= {
            "name",
            "maxAgentFanout",
            "maxAgentChatTurns",
            "template",
            "agents",
        }:
            raise RequestError(400, "Invalid chatroom details.")
        name = self.valid_room_name(payload["name"])
        template_id = payload.get("template")
        if template_id is not None and (
            not isinstance(template_id, str) or template_id not in ROOM_TEMPLATES
        ):
            raise RequestError(400, "Unknown chatroom template.")
        agents_payload = payload.get("agents", [])
        if not isinstance(agents_payload, list) or len(agents_payload) > MAX_ROOM_CREATE_AGENTS:
            raise RequestError(400, f"A chatroom can start with at most {MAX_ROOM_CREATE_AGENTS} agents.")
        template_agents: list[dict[str, Any]] = []
        seen_names: set[str] = set()
        for index, agent_payload in enumerate(agents_payload, start=1):
            try:
                agent = self.valid_agent_settings(agent_payload)
            except RequestError as exc:
                raise RequestError(exc.status, f"Agent {index}: {exc.message}") from None
            key = agent["name"].casefold()
            if key in seen_names:
                raise RequestError(409, f"Agent {index}: an agent named {agent['name']} is already in this list.")
            seen_names.add(key)
            agent["id"] = str(uuid.uuid4())
            template_agents.append(agent)
        max_agent_fanout = self.valid_room_limit(
            payload.get("maxAgentFanout", DEFAULT_ROOM_AGENT_FANOUT),
            "Max agents per message",
            1,
            MAX_ROOM_AGENT_FANOUT,
        )
        max_agent_chat_turns = self.valid_room_chat_turns(
            payload.get("maxAgentChatTurns", DEFAULT_ROOM_AGENT_CHAT_TURNS),
        )
        now = int(time.time())
        room_id = str(uuid.uuid4())
        try:
            with database(self.settings.db_path) as connection:
                connection.execute("BEGIN IMMEDIATE")
                self.ensure_room_name_available(connection, name, None)
                connection.execute(
                    """INSERT INTO chatrooms
                       (id, name, created_at, updated_at, max_agent_fanout, max_agent_chat_turns)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (room_id, name, now, now, max_agent_fanout, max_agent_chat_turns),
                )
                # Template agents are created in the same transaction as the room.
                for agent in template_agents:
                    connection.execute(
                        """INSERT INTO agents
                           (id, room_id, name, runtime, model, reasoning_effort,
                            sandbox, ask_for_approval, instructions,
                            codex_thread_id, pi_session_id, created_at, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (agent["id"], room_id, agent["name"], agent["runtime"], agent["model"],
                         agent["reasoning_effort"], agent["sandbox"],
                         agent["ask_for_approval"], agent["instructions"],
                         *session_columns(agent["runtime"], agent["session_id"]), now, now),
                    )
        except sqlite3.IntegrityError as exc:
            if "chatrooms.name" in str(exc):
                raise RequestError(409, ROOM_NAME_TAKEN) from None
            raise RequestError(409, SESSION_TAKEN) from None
        security_event("chatroom_created")
        if template_id is not None:
            security_event("chatroom_template_applied")
        for _ in template_agents:
            security_event("agent_created")
        self.send_json(
            201,
            {
                "room": {
                    "id": room_id,
                    "name": name,
                    "maxAgentFanout": max_agent_fanout,
                    "maxAgentChatTurns": max_agent_chat_turns,
                    "createdAt": iso_timestamp(now),
                }
            },
        )

    def rename_room(self, room_id: str) -> None:
        self.require_session(csrf=True)
        payload = self.read_json_body()
        allowed_fields = {"name", "maxAgentFanout", "maxAgentChatTurns"}
        if not payload or not set(payload) <= allowed_fields:
            raise RequestError(400, "Invalid chatroom details.")
        updates: list[str] = []
        values: list[Any] = []
        if "name" in payload:
            updates.append("name = ?")
            values.append(self.valid_room_name(payload["name"]))
        if "maxAgentFanout" in payload:
            updates.append("max_agent_fanout = ?")
            values.append(
                self.valid_room_limit(
                    payload["maxAgentFanout"],
                    "Max agents per message",
                    1,
                    MAX_ROOM_AGENT_FANOUT,
                )
            )
        if "maxAgentChatTurns" in payload:
            updates.append("max_agent_chat_turns = ?")
            values.append(
                self.valid_room_chat_turns(payload["maxAgentChatTurns"])
            )
        now = int(time.time())
        updates.append("updated_at = ?")
        values.extend((now, room_id))
        try:
            with database(self.settings.db_path) as connection:
                connection.execute("BEGIN IMMEDIATE")
                if "name" in payload:
                    self.ensure_room_name_available(connection, values[0], room_id)
                cursor = connection.execute(
                    f"UPDATE chatrooms SET {', '.join(updates)} WHERE id = ?",
                    values,
                )
                if cursor.rowcount == 0:
                    raise RequestError(404, "Chatroom not found.")
                room = connection.execute(
                    """SELECT id, name, max_agent_fanout, max_agent_chat_turns, updated_at
                       FROM chatrooms WHERE id = ?""",
                    (room_id,),
                ).fetchone()
        except sqlite3.IntegrityError:
            raise RequestError(409, ROOM_NAME_TAKEN) from None
        security_event("chatroom_settings_updated")
        self.chatroom_server.publish(room_id, {"type": "room_changed"})
        self.send_json(
            200,
            {
                "id": room["id"],
                "name": room["name"],
                "maxAgentFanout": room["max_agent_fanout"],
                "maxAgentChatTurns": room["max_agent_chat_turns"],
                "updatedAt": iso_timestamp(room["updated_at"]),
            },
        )

    def create_agent(self, room_id: str) -> None:
        self.require_session(csrf=True)
        payload = self.read_json_body()
        agent = self.valid_agent_settings(payload)
        name = agent["name"]
        instructions = agent["instructions"]
        runtime = agent["runtime"]
        model = agent["model"]
        reasoning_effort = agent["reasoning_effort"]
        sandbox = agent["sandbox"]
        ask_for_approval = agent["ask_for_approval"]
        now = int(time.time())
        agent_id = str(uuid.uuid4())
        room_lock = self.chatroom_server.acquire_room_lock(room_id)
        try:
            with database(self.settings.db_path) as connection:
                connection.execute("BEGIN IMMEDIATE")
                room = connection.execute("SELECT id FROM chatrooms WHERE id = ?", (room_id,)).fetchone()
                if room is None:
                    raise RequestError(404, "Chatroom not found.")
                names = connection.execute(
                    "SELECT name FROM agents WHERE room_id = ?", (room_id,)
                ).fetchall()
                if any(row["name"].casefold() == name.casefold() for row in names):
                    raise RequestError(409, "An agent with this name already exists in the chatroom.")
                connection.execute(
                    """INSERT INTO agents
                       (id, room_id, name, runtime, model, reasoning_effort,
                        sandbox, ask_for_approval, instructions,
                        codex_thread_id, pi_session_id, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (agent_id, room_id, name, runtime, model, reasoning_effort,
                     sandbox, ask_for_approval, instructions,
                     *session_columns(runtime, agent["session_id"]), now, now),
                )
                connection.execute(
                    "UPDATE chatrooms SET updated_at = ? WHERE id = ?", (now, room_id)
                )
        except sqlite3.IntegrityError:
            raise RequestError(409, SESSION_TAKEN) from None
        finally:
            room_lock.release()
        security_event("agent_created")
        self.chatroom_server.publish(room_id, {"type": "room_changed"})
        self.send_json(
            201,
            {
                "agent": {
                    "id": agent_id,
                    "name": name,
                    "runtime": runtime,
                    "model": model,
                    "reasoningEffort": reasoning_effort,
                    "sandbox": sandbox,
                    "askForApproval": ask_for_approval,
                    "instructions": instructions,
                    "hasSession": agent["session_id"] is not None,
                    "sessionId": agent["session_id"],
                    "createdAt": iso_timestamp(now),
                    "updatedAt": iso_timestamp(now),
                    "messageCount": 0,
                }
            },
        )

    def rename_agent(self, agent_id: str) -> None:
        self.require_session(csrf=True)
        payload = self.read_json_body()
        allowed_fields = {
            "name", "runtime", "model", "reasoningEffort", "sandbox", "askForApproval",
            "instructions", "sessionId",
        }
        if not payload or not set(payload) <= allowed_fields:
            raise RequestError(400, "Invalid agent details.")
        with database(self.settings.db_path) as connection:
            agent_room = connection.execute(
                "SELECT room_id FROM agents WHERE id = ?",
                (agent_id,),
            ).fetchone()
        if agent_room is None:
            raise RequestError(404, "Agent not found.")
        room_lock = self.chatroom_server.acquire_room_lock(agent_room["room_id"])
        agent_lock = self.chatroom_server.agent_lock(agent_id)
        if not agent_lock.acquire(blocking=False):
            room_lock.release()
            raise RequestError(409, "Wait for this agent to finish its current reply before changing its settings.")
        try:
            with database(self.settings.db_path) as connection:
                connection.execute("BEGIN IMMEDIATE")
                agent = connection.execute(
                    "SELECT room_id, name, runtime, model, reasoning_effort, "
                    "sandbox, ask_for_approval, codex_thread_id, pi_session_id, instructions "
                    "FROM agents WHERE id = ?",
                    (agent_id,),
                ).fetchone()
                if agent is None:
                    raise RequestError(404, "Agent not found.")
                name = self.valid_agent_name(payload.get("name", agent["name"]))
                runtime = self.valid_agent_runtime(payload.get("runtime", agent["runtime"]))
                if runtime == "pi" and self.settings.pi_bin is None:
                    raise RequestError(400, "Pi CLI was not found. Set PI_BIN or add pi to PATH.")
                model = self.valid_agent_model(payload.get("model", agent["model"]))
                reasoning_effort = self.valid_agent_reasoning_effort(
                    payload.get("reasoningEffort", agent["reasoning_effort"]), runtime
                )
                sandbox = self.valid_agent_sandbox(
                    payload.get("sandbox", agent["sandbox"])
                )
                ask_for_approval = self.valid_agent_ask_for_approval(
                    payload.get("askForApproval", agent["ask_for_approval"])
                )
                instructions = self.valid_agent_instructions(
                    payload.get("instructions", agent["instructions"])
                )
                # Codex fixes developer_instructions when its session is created and
                # ignores new values on resume, so they can only change together
                # with a runtime switch (which starts a new session).
                if (
                    instructions != agent["instructions"]
                    and runtime == "codex"
                    and agent["runtime"] == "codex"
                    and "sessionId" not in payload
                ):
                    raise RequestError(
                        400,
                        "Codex agent instructions are fixed when the agent is created and cannot be changed.",
                    )
                names = connection.execute(
                    "SELECT id, name FROM agents WHERE room_id = ? AND id <> ?",
                    (agent["room_id"], agent_id),
                ).fetchall()
                if any(row["name"].casefold() == name.casefold() for row in names):
                    raise RequestError(409, "An agent with this name already exists in the chatroom.")

            # Session files are never deleted; a runtime switch just forgets the old ID.
            if "sessionId" in payload:
                session_id = self.valid_agent_session_id(payload["sessionId"])
            elif runtime != agent["runtime"]:
                session_id = None
            else:
                session_id = agent["codex_thread_id"] or agent["pi_session_id"]

            now = int(time.time())
            try:
                with database(self.settings.db_path) as connection:
                    cursor = connection.execute(
                        "UPDATE agents SET name = ?, runtime = ?, model = ?, reasoning_effort = ?, "
                        "sandbox = ?, ask_for_approval = ?, instructions = ?, "
                        "codex_thread_id = ?, pi_session_id = ?, updated_at = ? WHERE id = ?",
                        (name, runtime, model, reasoning_effort, sandbox, ask_for_approval,
                         instructions, *session_columns(runtime, session_id), now, agent_id),
                    )
            except sqlite3.IntegrityError:
                raise RequestError(409, SESSION_TAKEN) from None
            if cursor.rowcount == 0:
                raise RequestError(404, "Agent not found.")
        finally:
            agent_lock.release()
            room_lock.release()
        self.chatroom_server.publish(agent["room_id"], {"type": "room_changed"})
        if name != agent["name"]:
            security_event("agent_renamed")
        if instructions != agent["instructions"]:
            security_event("agent_instructions_updated")
        if runtime != agent["runtime"] or model != agent["model"] or reasoning_effort != agent["reasoning_effort"] \
                or sandbox != agent["sandbox"] or ask_for_approval != agent["ask_for_approval"]:
            security_event("agent_runtime_settings_updated")
        self.send_json(
            200,
            {
                "id": agent_id,
                "name": name,
                "runtime": runtime,
                "model": model,
                "reasoningEffort": reasoning_effort,
                "sandbox": sandbox,
                "askForApproval": ask_for_approval,
                "instructions": instructions,
                "sessionId": session_id,
                "updatedAt": iso_timestamp(now),
            },
        )

    @staticmethod
    def ensure_room_name_available(
        connection: sqlite3.Connection, name: str, room_id: str | None
    ) -> None:
        key = room_name_key(name)
        rows = connection.execute("SELECT id, name FROM chatrooms").fetchall()
        if any(row["id"] != room_id and room_name_key(row["name"]) == key for row in rows):
            raise RequestError(409, ROOM_NAME_TAKEN)

    @staticmethod
    def valid_room_name(value: Any) -> str:
        if not isinstance(value, str):
            raise RequestError(400, "Chatroom name must be text.")
        if any(0xD800 <= ord(char) <= 0xDFFF for char in value):
            raise RequestError(400, "Chatroom name contains invalid characters.")
        name = unicodedata.normalize("NFC", value).strip()
        if (
            not name
            or len(name) > MAX_ROOM_NAME_CHARS
            or any(unicodedata.category(char) in {"Cc", "Cf"} for char in name)
        ):
            raise RequestError(400, "Chatroom name must be 1 to 80 printable characters.")
        if name in {".", ".."}:
            # Browsers collapse these URL path segments, so the room URL would break.
            raise RequestError(400, "Chatroom name cannot be . or ..")
        return name

    @staticmethod
    def valid_room_limit(
        value: Any, label: str, minimum: int, maximum: int
    ) -> int:
        if type(value) is not int or not minimum <= value <= maximum:
            raise RequestError(400, f"{label} must be between {minimum} and {maximum}.")
        return value

    @staticmethod
    def valid_room_chat_turns(value: Any) -> int:
        if type(value) is not int or value < 0:
            raise RequestError(
                400, "Max agent follow-up replies must be a nonnegative integer."
            )
        if value > 2**63 - 1:
            raise RequestError(
                400, "Max agent follow-up replies exceed the database storage range."
            )
        return value

    def delete_agent(self, agent_id: str) -> None:
        self.require_session(csrf=True)
        with database(self.settings.db_path) as connection:
            agent_room = connection.execute(
                "SELECT room_id FROM agents WHERE id = ?", (agent_id,)
            ).fetchone()
        if agent_room is None:
            raise RequestError(404, "Agent not found.")
        server = self.chatroom_server
        room_id = agent_room["room_id"]
        room_lock = server.acquire_room_lock(room_id)
        # Clear the agent's queue and stop its running reply before deleting it.
        server.cancel_agent(agent_id)
        lock = server.agent_lock(agent_id)
        if not lock.acquire(timeout=AGENT_STOP_WAIT_SECONDS):
            room_lock.release()
            raise RequestError(409, "This agent is still stopping. Try again shortly.")
        try:
            with database(self.settings.db_path) as connection:
                row = connection.execute(
                    "SELECT runtime, codex_thread_id, pi_session_id FROM agents WHERE id = ?",
                    (agent_id,),
                ).fetchone()
            if row is None:
                raise RequestError(404, "Agent not found.")
            # Chatroom never deletes Codex or Pi session files.
            with database(self.settings.db_path) as connection:
                connection.execute("DELETE FROM agents WHERE id = ?", (agent_id,))
            security_event("agent_deleted")
            self.send_json(200, {"deleted": True})
        finally:
            lock.release()
            room_lock.release()
        server.forget_idle_workers([agent_id])
        server.publish(room_id, {"type": "room_changed"})

    def delete_room(self, room_id: str) -> None:
        self.require_session(csrf=True)
        server = self.chatroom_server
        room_lock = server.acquire_room_lock(room_id)

        agent_locks: list[threading.Lock] = []
        try:
            with database(self.settings.db_path) as connection:
                room = connection.execute(
                    "SELECT id FROM chatrooms WHERE id = ?", (room_id,)
                ).fetchone()
                if room is None:
                    raise RequestError(404, "Chatroom not found.")
                agents = connection.execute(
                    "SELECT id, codex_thread_id, pi_session_id FROM agents "
                    "WHERE room_id = ? ORDER BY id",
                    (room_id,),
                ).fetchall()

            server.stop_room(room_id)
            for agent in agents:
                lock = server.agent_lock(agent["id"])
                if not lock.acquire(timeout=AGENT_STOP_WAIT_SECONDS):
                    raise RequestError(
                        409,
                        "This chatroom's agents are still stopping. Try again shortly.",
                    )
                agent_locks.append(lock)

            # Chatroom never deletes Codex or Pi session files.
            with database(self.settings.db_path) as connection:
                cursor = connection.execute(
                    "DELETE FROM chatrooms WHERE id = ?", (room_id,)
                )
                if cursor.rowcount == 0:
                    raise RequestError(404, "Chatroom not found.")
            security_event("chatroom_deleted")
            self.send_json(200, {"deleted": True})
        finally:
            for lock in reversed(agent_locks):
                lock.release()
            room_lock.release()
        server.forget_idle_workers([agent["id"] for agent in agents])
        server.close_room_subscribers(room_id, {"type": "room_deleted"})

    @staticmethod
    def valid_agent_name(value: Any) -> str:
        if not isinstance(value, str):
            raise RequestError(400, "Agent name must be text.")
        if any(0xD800 <= ord(char) <= 0xDFFF for char in value):
            raise RequestError(400, "Agent name contains invalid characters.")
        name = unicodedata.normalize("NFC", value).strip()
        if (
            not name
            or len(name) > MAX_AGENT_NAME_CHARS
            or "@" in name
            or any(unicodedata.category(char) in {"Cc", "Cf"} for char in name)
        ):
            raise RequestError(400, "Agent name must be 1 to 60 printable characters and cannot contain @.")
        return name

    def valid_agent_settings(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict) or "name" not in payload or not set(payload) <= AGENT_SETTING_FIELDS:
            raise RequestError(400, "Invalid agent details.")
        runtime = self.valid_agent_runtime(payload.get("runtime", DEFAULT_AGENT_RUNTIME))
        if runtime == "pi" and self.settings.pi_bin is None:
            raise RequestError(400, "Pi CLI was not found. Set PI_BIN or add pi to PATH.")
        return {
            "name": self.valid_agent_name(payload["name"]),
            "runtime": runtime,
            "model": self.valid_agent_model(payload.get("model", DEFAULT_AGENT_MODEL)),
            "reasoning_effort": self.valid_agent_reasoning_effort(
                payload.get("reasoningEffort", DEFAULT_AGENT_REASONING_EFFORT), runtime
            ),
            "sandbox": self.valid_agent_sandbox(payload.get("sandbox", DEFAULT_AGENT_SANDBOX)),
            "ask_for_approval": self.valid_agent_ask_for_approval(
                payload.get("askForApproval", DEFAULT_AGENT_ASK_FOR_APPROVAL)
            ),
            "instructions": self.valid_agent_instructions(payload.get("instructions", "")),
            "session_id": self.valid_agent_session_id(payload.get("sessionId", "")),
        }

    @staticmethod
    def valid_agent_session_id(value: Any) -> str | None:
        # Empty means "start a new session on the next reply".
        if value is None:
            return None
        if not isinstance(value, str):
            raise RequestError(400, "Session ID must be text.")
        if not value.strip():
            return None
        session_id = canonical_uuid(value.strip().lower())
        if session_id is None:
            raise RequestError(400, "Session ID must be a UUID.")
        return session_id

    @staticmethod
    def valid_agent_instructions(value: Any) -> str:
        if not isinstance(value, str):
            raise RequestError(400, "Agent instructions must be text.")
        if any(0xD800 <= ord(char) <= 0xDFFF for char in value):
            raise RequestError(400, "Agent instructions contain invalid characters.")
        text = unicodedata.normalize("NFC", value.replace("\r\n", "\n")).strip()
        if len(text) > MAX_AGENT_INSTRUCTIONS_CHARS:
            raise RequestError(
                400, f"Agent instructions must be at most {MAX_AGENT_INSTRUCTIONS_CHARS} characters."
            )
        if any(
            unicodedata.category(char) == "Cc" and char not in "\n\t" for char in text
        ):
            raise RequestError(400, "Agent instructions contain control characters.")
        return text

    @staticmethod
    def valid_agent_model(value: Any) -> str:
        if not isinstance(value, str):
            raise RequestError(400, "Model must be text.")
        value = value.strip()
        if value and (
            len(value) > MAX_AGENT_MODEL_CHARS or AGENT_MODEL_PATTERN.fullmatch(value) is None
        ):
            raise RequestError(
                400, "Model must be empty (CLI default) or a model identifier of up to 100 characters."
            )
        return value

    @staticmethod
    def valid_agent_runtime(value: Any) -> str:
        if not isinstance(value, str) or value not in AGENT_RUNTIMES:
            raise RequestError(400, "Unsupported agent runtime.")
        return value

    @staticmethod
    def valid_agent_reasoning_effort(value: Any, runtime: str) -> str:
        supported = PI_THINKING_LEVELS if runtime == "pi" else CODEX_REASONING_EFFORTS
        if not isinstance(value, str) or value not in supported:
            raise RequestError(400, "Unsupported reasoning effort.")
        return value

    @staticmethod
    def valid_agent_sandbox(value: Any) -> str:
        if not isinstance(value, str) or value not in CODEX_SANDBOX_MODES:
            raise RequestError(400, "Unsupported sandbox mode.")
        return value

    @staticmethod
    def valid_agent_ask_for_approval(value: Any) -> str:
        if not isinstance(value, str) or value not in CODEX_APPROVAL_MODES:
            raise RequestError(400, "Unsupported approval mode.")
        return value

    def require_room(self, room_id: str) -> None:
        with database(self.settings.db_path) as connection:
            room = connection.execute(
                "SELECT id FROM chatrooms WHERE id = ?", (room_id,)
            ).fetchone()
        if room is None:
            raise RequestError(404, "Chatroom not found.")

    def mark_room_read(self, room_id: str) -> None:
        self.require_session(csrf=True)
        payload = self.read_json_body()
        message_id = payload.get("messageId") if set(payload) == {"messageId"} else None
        if type(message_id) is not int or message_id < 0 or message_id > 9_223_372_036_854_775_807:
            raise RequestError(400, "Invalid read marker.")
        with database(self.settings.db_path) as connection:
            # The marker only moves forward, so a stale tab cannot mark new replies unread.
            cursor = connection.execute(
                "UPDATE chatrooms SET last_read_message_id = MAX(last_read_message_id, "
                "MIN(?, COALESCE((SELECT MAX(id) FROM messages WHERE room_id = ?), 0))) "
                "WHERE id = ?",
                (message_id, room_id, room_id),
            )
            if cursor.rowcount == 0:
                raise RequestError(404, "Chatroom not found.")
        self.send_json(200, {"read": True})

    def stop_room_work(self, room_id: str) -> None:
        self.require_session(csrf=True)
        if self.read_json_body():
            raise RequestError(400, "Invalid stop request.")
        self.require_room(room_id)
        stopping = self.chatroom_server.stop_room(room_id)
        if stopping:
            security_event("agent_work_stop_requested")
        self.send_json(200, {"stopping": stopping})

    def post_message(self, room_id: str) -> None:
        self.require_session(csrf=True)
        payload = self.read_json_body()
        user_author_name = "You"
        quote_message_id = None
        if not (
            "message" in payload
            and set(payload) <= {"message", "quoteMessageId"}
            and isinstance(payload["message"], str)
        ):
            raise RequestError(400, "Invalid message.")
        message = payload["message"]
        if any(0xD800 <= ord(char) <= 0xDFFF for char in message):
            raise RequestError(400, "Message contains invalid characters.")
        message = unicodedata.normalize("NFC", message)
        if not message.strip() or len(message) > MAX_MESSAGE_CHARS:
            raise RequestError(400, "Message must contain 1 to 20000 characters.")
        if "quoteMessageId" in payload:
            quote_message_id = payload["quoteMessageId"]
            if (
                type(quote_message_id) is not int
                or quote_message_id < 1
                or quote_message_id > 9_223_372_036_854_775_807
            ):
                raise RequestError(400, "Invalid quoted message.")

        server = self.chatroom_server
        room_lock = server.acquire_room_lock(room_id)
        items: list[QueueItem] = []
        try:
            with database(self.settings.db_path) as connection:
                room = connection.execute(
                    """SELECT id, max_agent_fanout, max_agent_chat_turns
                       FROM chatrooms WHERE id = ?""",
                    (room_id,),
                ).fetchone()
                if room is None:
                    raise RequestError(404, "Chatroom not found.")
                agents = connection.execute(
                    "SELECT id, name FROM agents WHERE room_id = ?", (room_id,)
                ).fetchall()
                quoted_message = None
                if quote_message_id is not None:
                    quoted_message = connection.execute(
                        """SELECT role, author_name, content, status
                           FROM messages WHERE id = ? AND room_id = ?""",
                        (quote_message_id, room_id),
                    ).fetchone()
                if not agents:
                    raise RequestError(400, "Add an agent to this chatroom before sending a message.")
                if quote_message_id is not None:
                    if quoted_message is None:
                        raise RequestError(404, "Quoted message not found.")
                    if (
                        quoted_message["role"] not in {"user", "assistant"}
                        or quoted_message["status"] != "complete"
                    ):
                        raise RequestError(400, "Only completed messages can be quoted.")
                    quoted_content = quoted_message["content"]
                    if (
                        not quoted_content
                        or len(quoted_content) > MAX_REPLY_CHARS
                        or any(0xD800 <= ord(char) <= 0xDFFF for char in quoted_content)
                    ):
                        raise RequestError(400, "This message cannot be quoted.")
                targets, mention_spans = resolve_agent_mentions(message, agents)
                if len(targets) > room["max_agent_fanout"]:
                    raise RequestError(
                        400, f"Mention at most {room['max_agent_fanout']} agents in one message."
                    )
                message_prompt = message
                for start, end in reversed(mention_spans):
                    message_prompt = message_prompt[:start] + message_prompt[end:]
                message_prompt = message_prompt.strip()
                if not message_prompt:
                    raise RequestError(400, "Add a message after the agent mentions.")
                prompt = ""
                if quoted_message is not None:
                    quoted_context = json.dumps(
                        {
                            "role": quoted_message["role"],
                            "author": quoted_message["author_name"],
                            "content": quoted_message["content"],
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    prompt = (
                        "The user quoted an earlier chat message as context: "
                        f"{quoted_context}\n\n"
                    )
                prompt += f"User's new prompt:\n{message_prompt}"

                for target in targets:
                    if server.queued_count(target["id"]) >= MAX_AGENT_QUEUE_ITEMS:
                        raise RequestError(
                            429,
                            f"@{target['name']} already has {MAX_AGENT_QUEUE_ITEMS} queued "
                            "messages. Try again after it catches up.",
                        )

                budget = ReplyBudget(
                    limit=room["max_agent_chat_turns"],
                    remaining=room["max_agent_chat_turns"],
                    epoch=server.room_epoch(room_id),
                )
                now = int(time.time())
                user_cursor = connection.execute(
                    """INSERT INTO messages
                       (room_id, agent_id, quote_message_id, role, author_name,
                        content, status, created_at)
                       VALUES (?, NULL, ?, 'user', ?, ?, 'complete', ?)""",
                    (room_id, quote_message_id, user_author_name, message, now),
                )
                user_message_id = user_cursor.lastrowid
                items = [
                    QueueItem(
                        room_id=room_id,
                        agent_id=target["id"],
                        agent_name=target["name"],
                        prompt=prompt,
                        budget=budget,
                    )
                    for target in targets
                ]
                connection.execute(
                    "UPDATE chatrooms SET updated_at = ? WHERE id = ?", (now, room_id)
                )
                user_row = connection.execute(
                    MESSAGE_SELECT + " WHERE message.id = ?", (user_message_id,)
                ).fetchone()
            accepted = message_payload(user_row)
            server.publish(room_id, {"type": "message", "message": accepted})
            server.enqueue_all(items)
        finally:
            room_lock.release()
        server.publish_activity(room_id)
        self.send_json(202, {"messages": [accepted], "queued": len(items)})

    def send_raw(self, data: bytes) -> bool:
        try:
            with self.event_write_lock:
                self.wfile.write(data)
                self.wfile.flush()
            return True
        except OSError:
            return False

    def begin_event_stream(self) -> None:
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.wfile.flush()

    def send_event(self, event: dict[str, Any]) -> bool:
        try:
            body = json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            with self.event_write_lock:
                self.wfile.write(b"data: " + body + b"\n\n")
                self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, OSError):
            return False


def terminate_process(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGTERM)
        else:
            process.terminate()
        process.wait(timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        try:
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
        except OSError:
            return
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            return


def request_process_stop(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGTERM)
        else:
            process.terminate()
    except OSError:
        return


class AgentWorkControl:
    def __init__(self) -> None:
        self.cancel_event = threading.Event()
        self.processes: set[subprocess.Popen[bytes]] = set()
        self.processes_guard = threading.Lock()

    def is_cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def check_cancelled(self) -> None:
        if self.is_cancelled():
            raise AgentWorkStopped()

    def cancel(self) -> None:
        self.cancel_event.set()
        with self.processes_guard:
            active = list(self.processes)
        for process in active:
            request_process_stop(process)

    def track_process(self, process: subprocess.Popen[bytes]) -> None:
        with self.processes_guard:
            self.processes.add(process)
            cancelled = self.cancel_event.is_set()
        if cancelled:
            request_process_stop(process)

    def untrack_process(self, process: subprocess.Popen[bytes]) -> None:
        with self.processes_guard:
            self.processes.discard(process)


def toml_basic_string(value: str) -> str:
    # JSON string escapes are valid TOML basic-string escapes for this input:
    # validation rejects surrogates and control characters other than \n and \t.
    return json.dumps(value, ensure_ascii=False)


def report_pi_activity(event: dict[str, Any], on_activity: Any) -> None:
    event_type = event.get("type")
    if event_type in ("agent_start", "turn_start"):
        on_activity("waiting", "Waiting for the model")
    elif event_type == "message_update":
        update = event.get("assistantMessageEvent")
        kind = update.get("type") if isinstance(update, dict) else None
        if kind in ("thinking_start", "thinking_delta"):
            on_activity("thinking", "Thinking")
        elif kind == "toolcall_start":
            on_activity("tool", f"Preparing {update.get('toolName') or 'a tool'}")
        elif kind == "error":
            on_activity("error", f"Model error: {update.get('error') or update.get('reason') or 'unknown'}")
    elif event_type == "message_end":
        message = event.get("message")
        if isinstance(message, dict) and message.get("role") == "assistant" and message.get("stopReason") == "error":
            on_activity("error", f"Model error: {message.get('errorMessage') or 'unknown'}")
    elif event_type == "tool_execution_start":
        detail = tool_arg_summary(event.get("args"))
        name = event.get("toolName") or "tool"
        on_activity("tool", f"Running {name}" + (f": {detail}" if detail else ""))
    elif event_type == "tool_execution_end":
        on_activity("waiting", "Waiting for the model")
    elif event_type == "auto_retry_start":
        on_activity(
            "retry",
            f"Retrying ({event.get('attempt')}/{event.get('maxAttempts')}) after: "
            f"{event.get('errorMessage') or 'model error'}",
        )
    elif event_type == "auto_retry_end" and event.get("success") is False:
        on_activity("error", f"Retries failed: {event.get('finalError') or 'model error'}")
    elif event_type == "compaction_start":
        on_activity("compacting", "Compacting context")
    elif event_type == "summarization_retry_scheduled":
        on_activity("retry", f"Retrying compaction after: {event.get('errorMessage') or 'model error'}")


SHELL_WRAPPER = re.compile(r"""^\S*/(?:ba|z)?sh -l?c (['"])(.*)\1$""", re.DOTALL)


def strip_shell_wrapper(command: Any) -> str:
    # Codex reports commands as `/bin/zsh -lc '<cmd>'`; show just <cmd>.
    if not isinstance(command, str):
        return ""
    match = SHELL_WRAPPER.match(command.strip())
    return match.group(2) if match else command


CODEX_ITEM_ACTIVITY = {
    "reasoning": ("thinking", "Thinking"),
    "web_search": ("tool", "Searching the web"),
    "file_change": ("tool", "Editing files"),
    "todo_list": ("thinking", "Planning"),
}


def report_codex_activity(event: dict[str, Any], on_activity: Any) -> None:
    event_type = event.get("type")
    if event_type == "turn.started":
        on_activity("waiting", "Waiting for the model")
        return
    if event_type in ("error", "turn.failed"):
        error = event.get("error")
        message = error.get("message") if isinstance(error, dict) else event.get("message")
        on_activity("error", f"Model error: {message or 'unknown'}")
        return
    item = event.get("item")
    if not isinstance(item, dict):
        return
    item_type = item.get("type")
    if event_type == "item.started":
        if item_type == "command_execution":
            on_activity("tool", f"Running: {strip_shell_wrapper(item.get('command')) or 'command'}")
        elif item_type == "mcp_tool_call":
            on_activity("tool", f"Calling {item.get('server') or 'MCP'}.{item.get('tool') or 'tool'}")
        elif item_type in CODEX_ITEM_ACTIVITY:
            on_activity(*CODEX_ITEM_ACTIVITY[item_type])
    elif event_type == "item.completed":
        if item_type in ("command_execution", "mcp_tool_call", "web_search", "file_change"):
            on_activity("waiting", "Waiting for the model")
        elif item_type == "error":
            on_activity("error", f"Error: {item.get('message') or 'unknown'}")


def codex_environment() -> dict[str, str]:
    environment = os.environ.copy()
    for name in list(environment):
        if name.startswith("CHATROOM_") or SENSITIVE_ENV_NAME.search(name):
            environment.pop(name, None)
    return environment


def pi_message_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "".join(
        block["text"]
        for block in content
        if isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
    )


def run_agent_turn(
    server: ChatroomServer,
    agent_id: str,
    runtime: str,
    identity_header: str,
    instructions: str,
    existing_codex_thread_id: str | None,
    existing_pi_session_id: str | None,
    model: str,
    reasoning_effort: str,
    sandbox: str,
    ask_for_approval: str,
    prompt: str,
    work_control: AgentWorkControl,
    on_delta: Any,
    on_activity: Any = None,
) -> tuple[str | None, str]:
    work_control.check_cancelled()
    on_activity = on_activity or (lambda kind, label: None)
    # The identity header lists the current room members, which can change
    # between turns, so it is sent with every turn's prompt for both runtimes.
    # Fixed per-agent instructions go through each runtime's own mechanism.
    turn_prompt = f"{identity_header}\n\n{prompt}"
    if runtime == "codex":
        return run_codex_turn(
            server=server,
            agent_id=agent_id,
            existing_thread_id=existing_codex_thread_id,
            instructions=instructions,
            model=model,
            reasoning_effort=reasoning_effort,
            sandbox=sandbox,
            ask_for_approval=ask_for_approval,
            prompt=turn_prompt,
            work_control=work_control,
            on_delta=on_delta,
            on_activity=on_activity,
        )
    if runtime == "pi":
        return run_pi_turn(
            server=server,
            agent_id=agent_id,
            existing_session_id=existing_pi_session_id,
            instructions=instructions,
            model=model,
            thinking_level=reasoning_effort,
            prompt=turn_prompt,
            work_control=work_control,
            on_delta=on_delta,
            on_activity=on_activity,
        )
    raise ValueError("Unsupported agent runtime.")


def run_pi_turn(
    server: ChatroomServer,
    agent_id: str,
    existing_session_id: str | None,
    instructions: str,
    model: str,
    thinking_level: str,
    prompt: str,
    work_control: AgentWorkControl,
    on_delta: Any,
    on_activity: Any,
) -> tuple[str | None, str]:
    work_control.check_cancelled()
    settings = server.settings
    if settings.pi_bin is None:
        raise FileNotFoundError("Pi CLI was not found.")
    session_id = existing_session_id
    if session_id is None:
        session_id = str(uuid.uuid4())
    valid_session_id = canonical_uuid(session_id)
    if valid_session_id is None:
        raise ValueError("Invalid saved Pi session id.")
    session_dir = pi_session_directory(settings, agent_id, create=True)
    if existing_session_id is not None and not any(session_dir.glob(f"*_{valid_session_id}.jsonl")):
        # The ID was set by hand; continue the session in the directory Pi keeps it in.
        found = find_pi_session_dir(settings, valid_session_id)
        if found is not None:
            session_dir = found
    argv = [
        settings.pi_bin,
        "--approve",
        "--no-context-files",
        "--mode",
        "json",
        *(["--model", model] if model else []),
        "--thinking",
        thinking_level,
        "--session-dir",
        str(session_dir),
        "--session-id",
        valid_session_id,
    ]
    if instructions:
        # Note: Pi treats a value that names an existing file as that file's contents.
        argv.extend(["--append-system-prompt", instructions])
    process = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=codex_environment(),
        cwd=settings.workspace,
        start_new_session=(os.name == "posix"),
    )
    server.track_process(process, work_control)
    response_parts: list[str] = []
    response_size = 0
    current_message_parts: list[str] = []
    current_message_is_assistant = False
    assistant_failed = False
    session_seen = False
    settled = False
    aborted = False
    output_exceeded = False
    buffer = bytearray()
    deadline = time.monotonic() + settings.agent_timeout_seconds

    def store_session_id(value: Any) -> None:
        nonlocal session_seen
        parsed = canonical_uuid(value)
        if parsed is None or parsed != valid_session_id:
            raise ValueError("Pi returned an unexpected session id.")
        with database(settings.db_path) as connection:
            cursor = connection.execute(
                "UPDATE agents SET pi_session_id = ? WHERE id = ? AND runtime = 'pi'",
                (parsed, agent_id),
            )
            if cursor.rowcount != 1:
                raise ValueError("Pi agent session could not be saved.")
        session_seen = True

    def append_output(value: str) -> None:
        nonlocal response_size, output_exceeded
        if not value or output_exceeded:
            return
        remaining = max(0, MAX_REPLY_CHARS - response_size)
        accepted = value[:remaining]
        response_size += len(accepted)
        for offset in range(0, len(accepted), MAX_STREAM_DELTA_CHARS):
            fragment = accepted[offset : offset + MAX_STREAM_DELTA_CHARS]
            response_parts.append(fragment)
            on_delta(fragment)
        if len(accepted) < len(value):
            output_exceeded = True
            terminate_process(process)

    def process_line(line: bytes) -> None:
        nonlocal current_message_parts, current_message_is_assistant
        nonlocal assistant_failed, settled, aborted
        try:
            event = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return
        if not isinstance(event, dict):
            return
        event_type = event.get("type")
        if event_type == "session":
            store_session_id(event.get("id"))
            return
        report_pi_activity(event, on_activity)
        if event_type == "message_start":
            message = event.get("message")
            current_message_is_assistant = (
                isinstance(message, dict) and message.get("role") == "assistant"
            )
            current_message_parts = []
            return
        if event_type == "message_update":
            update = event.get("assistantMessageEvent")
            if (
                current_message_is_assistant
                and isinstance(update, dict)
                and update.get("type") == "text_delta"
                and isinstance(update.get("delta"), str)
            ):
                delta = update["delta"]
                current_message_parts.append(delta)
                append_output(delta)
            return
        if event_type == "message_end":
            message = event.get("message")
            if isinstance(message, dict) and message.get("role") == "assistant":
                final_text = pi_message_text(message)
                streamed_text = "".join(current_message_parts)
                if final_text and not streamed_text:
                    append_output(final_text)
                elif final_text.startswith(streamed_text) and len(final_text) > len(streamed_text):
                    append_output(final_text[len(streamed_text) :])
                if message.get("stopReason") == "error":
                    assistant_failed = True
            current_message_is_assistant = False
            return
        if event_type == "agent_settled":
            settled = True
            aborted = event.get("aborted") is True

    try:
        if process.stdin is None or process.stdout is None:
            raise OSError("Pi process streams are unavailable.")
        try:
            process.stdin.write(prompt.encode("utf-8"))
            process.stdin.close()
        except (BrokenPipeError, OSError):
            pass

        selector = selectors.DefaultSelector()
        selector.register(process.stdout, selectors.EVENT_READ)
        stdout_closed = False
        while not stdout_closed or process.poll() is None:
            work_control.check_cancelled()
            if time.monotonic() > deadline:
                terminate_process(process)
                raise TimeoutError("Pi request timed out.")
            ready = selector.select(timeout=0.5)
            if not ready:
                continue
            try:
                chunk = os.read(process.stdout.fileno(), 65536)
            except OSError:
                chunk = b""
            if not chunk:
                stdout_closed = True
                try:
                    selector.unregister(process.stdout)
                except (KeyError, ValueError):
                    pass
            else:
                buffer.extend(chunk)
                first_newline = buffer.find(b"\n")
                if (
                    (first_newline < 0 and len(buffer) > MAX_CODEX_EVENT_BYTES)
                    or first_newline > MAX_CODEX_EVENT_BYTES
                ):
                    terminate_process(process)
                    raise ValueError("Pi output event exceeded the size limit.")
                while True:
                    newline = buffer.find(b"\n")
                    if newline < 0:
                        break
                    line = bytes(buffer[:newline]).strip()
                    del buffer[: newline + 1]
                    if line:
                        process_line(line)
            if output_exceeded:
                break
        if buffer.strip() and not output_exceeded:
            process_line(bytes(buffer).strip())
        return_code = process.wait(timeout=3)
        work_control.check_cancelled()
        if output_exceeded:
            raise ValueError("Pi reply exceeded the output limit.")
        if return_code != 0 or not settled or aborted or assistant_failed or not session_seen:
            raise RuntimeError("Pi returned an error.")
        return valid_session_id, "".join(response_parts)
    except BaseException:
        terminate_process(process)
        raise
    finally:
        server.untrack_process(process, work_control)
        if process.stdin is not None:
            try:
                process.stdin.close()
            except OSError:
                pass
        if process.stdout is not None:
            try:
                process.stdout.close()
            except OSError:
                pass


def run_codex_turn(
    server: ChatroomServer,
    agent_id: str,
    existing_thread_id: str | None,
    instructions: str,
    model: str,
    reasoning_effort: str,
    sandbox: str,
    ask_for_approval: str,
    prompt: str,
    work_control: AgentWorkControl,
    on_delta: Any,
    on_activity: Any,
) -> tuple[str | None, str]:
    work_control.check_cancelled()
    settings = server.settings
    argv = [
        settings.codex_bin,
        "--ask-for-approval",
        ask_for_approval,
        "--sandbox",
        sandbox,
        "exec",
        "--ignore-user-config",
        # CHATROOM_WORKSPACE need not be a Git repository; the sandbox still applies.
        "--skip-git-repo-check",
        "--json",
        "--cd",
        str(settings.workspace),
        *(["--model", model] if model else []),
        "--config",
        f"model_reasoning_effort={reasoning_effort}",
    ]
    if instructions:
        # Codex stores this as a developer message when the session is created
        # and ignores later values on resume; passing it every turn is harmless.
        argv.extend(["--config", f"developer_instructions={toml_basic_string(instructions)}"])
    if existing_thread_id is None:
        argv.append("-")
    else:
        valid_thread_id = canonical_uuid(existing_thread_id)
        if valid_thread_id is None:
            raise ValueError("Invalid saved session id.")
        argv.extend(["resume", valid_thread_id, "-"])

    # Popen keeps JSONL available for live replies; argv is fixed and exit status is checked below.
    process = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=codex_environment(),
        cwd=settings.workspace,
        start_new_session=(os.name == "posix"),
    )
    server.track_process(process, work_control)
    thread_id = existing_thread_id
    response_parts: list[str] = []
    response_size = 0
    public_item_ids: set[str] = set()
    emitted_sizes: dict[str, int] = {}
    buffer = bytearray()
    deadline = time.monotonic() + settings.agent_timeout_seconds
    output_exceeded = False

    def store_thread_id(value: Any) -> None:
        nonlocal thread_id
        valid = canonical_uuid(value)
        if valid is None:
            return
        thread_id = valid
        with database(settings.db_path) as connection:
            connection.execute(
                "UPDATE agents SET codex_thread_id = ? WHERE id = ?",
                (valid, agent_id),
            )

    def append_output(value: str) -> None:
        nonlocal response_size, output_exceeded
        if not value or output_exceeded:
            return
        remaining = max(0, MAX_REPLY_CHARS - response_size)
        accepted = value[:remaining]
        response_size += len(accepted)
        for offset in range(0, len(accepted), MAX_STREAM_DELTA_CHARS):
            fragment = accepted[offset : offset + MAX_STREAM_DELTA_CHARS]
            response_parts.append(fragment)
            on_delta(fragment)
        if len(accepted) < len(value):
            output_exceeded = True
            terminate_process(process)

    def process_line(line: bytes) -> None:
        try:
            event = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return
        if not isinstance(event, dict):
            return
        if event.get("type") == "thread.started":
            store_thread_id(event.get("thread_id"))
            return
        report_codex_activity(event, on_activity)
        item = event.get("item")
        if not isinstance(item, dict):
            item = {}
        item_id = item.get("id")
        item_type = item.get("type")
        is_agent_message = item_type in {"agent_message", "assistant_message"}
        if event.get("type") == "item.started" and is_agent_message and isinstance(item_id, str):
            public_item_ids.add(item_id)
            return
        if event.get("type") == "item.delta":
            delta_item_id = event.get("item_id")
            if delta_item_id in public_item_ids and isinstance(event.get("delta"), str):
                text = event["delta"]
                append_output(text)
                if isinstance(delta_item_id, str):
                    emitted_sizes[delta_item_id] = emitted_sizes.get(delta_item_id, 0) + len(text)
            return
        if event.get("type") == "item.completed" and is_agent_message:
            final_text = item.get("text")
            if isinstance(final_text, str) and isinstance(item_id, str) and emitted_sizes.get(item_id, 0) == 0:
                append_output(final_text)

    try:
        if process.stdin is None or process.stdout is None:
            raise OSError("Codex process streams are unavailable.")
        try:
            process.stdin.write(prompt.encode("utf-8"))
            process.stdin.close()
        except (BrokenPipeError, OSError):
            pass

        selector = selectors.DefaultSelector()
        selector.register(process.stdout, selectors.EVENT_READ)
        stdout_closed = False
        while not stdout_closed or process.poll() is None:
            work_control.check_cancelled()
            if time.monotonic() > deadline:
                terminate_process(process)
                raise TimeoutError("Codex request timed out.")
            ready = selector.select(timeout=0.5)
            if not ready:
                continue
            try:
                chunk = os.read(process.stdout.fileno(), 65536)
            except OSError:
                chunk = b""
            if not chunk:
                stdout_closed = True
                try:
                    selector.unregister(process.stdout)
                except (KeyError, ValueError):
                    pass
            else:
                buffer.extend(chunk)
                first_newline = buffer.find(b"\n")
                if (
                    (first_newline < 0 and len(buffer) > MAX_CODEX_EVENT_BYTES)
                    or first_newline > MAX_CODEX_EVENT_BYTES
                ):
                    terminate_process(process)
                    raise ValueError("Codex output event exceeded the size limit.")
                while True:
                    newline = buffer.find(b"\n")
                    if newline < 0:
                        break
                    line = bytes(buffer[:newline]).strip()
                    del buffer[: newline + 1]
                    if line:
                        process_line(line)
            if output_exceeded:
                break
        if buffer.strip() and not output_exceeded:
            process_line(bytes(buffer).strip())
        return_code = process.wait(timeout=3)
        work_control.check_cancelled()
        if output_exceeded:
            raise ValueError("Codex reply exceeded the output limit.")
        if return_code != 0:
            raise RuntimeError("Codex returned an error.")
        return thread_id, "".join(response_parts)
    except BaseException:
        terminate_process(process)
        raise
    finally:
        server.untrack_process(process, work_control)
        if process.stdin is not None:
            try:
                process.stdin.close()
            except OSError:
                pass
        if process.stdout is not None:
            try:
                process.stdout.close()
            except OSError:
                pass


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        settings = Settings.from_environment()
        initialize_database(settings)
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise SystemExit(str(exc)) from None

    server = ChatroomServer((settings.host, settings.port), settings)
    print(f"Chatroom listening on {settings.host}:{settings.port}", flush=True)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
