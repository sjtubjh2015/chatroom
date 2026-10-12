from __future__ import annotations

import hashlib
import hmac
import ipaddress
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
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qs, urlsplit


APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"
COOKIE_NAME = "chatroom_session"
SESSION_TTL_SECONDS = 12 * 60 * 60
MAX_REQUEST_BYTES = 128 * 1024
MAX_MESSAGE_CHARS = 20_000
MAX_REPLY_CHARS = 1_000_000
MAX_CODEX_EVENT_BYTES = 8 * 1024 * 1024
MAX_STREAM_DELTA_CHARS = 8_192
MAX_AGENT_NAME_CHARS = 60
MAX_ROOM_NAME_CHARS = 80
HISTORY_PAGE_SIZE = 30
DEFAULT_ROOM_AGENT_FANOUT = 4
MAX_ROOM_AGENT_FANOUT = 16
DEFAULT_ROOM_AGENT_CHAT_TURNS = 8
DEFAULT_AGENT_MODEL = "gpt-6-luna"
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
GENERIC_AGENT_ERROR = "The agent could not complete this reply. Check its local CLI setup and try again."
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


def migrate_stopped_message_status(connection: sqlite3.Connection) -> None:
    row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'messages'"
    ).fetchone()
    if row is None or not row[0] or "'stopped'" in row[0].casefold():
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
            """CREATE TABLE messages_with_stopped_status (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                room_id TEXT NOT NULL REFERENCES chatrooms(id) ON DELETE CASCADE,
                agent_id TEXT REFERENCES agents(id) ON DELETE SET NULL,
                quote_message_id INTEGER REFERENCES messages_with_stopped_status(id)
                    ON DELETE SET NULL,
                role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
                author_name TEXT NOT NULL,
                content TEXT NOT NULL,
                status TEXT NOT NULL CHECK (
                    status IN ('complete', 'pending', 'error', 'stopped')
                ),
                created_at INTEGER NOT NULL
            )"""
        )
        connection.execute(
            """INSERT INTO messages_with_stopped_status
               (id, room_id, agent_id, quote_message_id, role, author_name,
                content, status, created_at)
               SELECT id, room_id, agent_id, quote_message_id, role, author_name,
                      content, status, created_at
               FROM messages ORDER BY id"""
        )
        connection.execute("DROP TABLE messages")
        connection.execute(
            "ALTER TABLE messages_with_stopped_status RENAME TO messages"
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.execute("PRAGMA foreign_keys = ON")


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
                    CHECK (max_agent_chat_turns >= 0)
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
                    model TEXT NOT NULL DEFAULT 'gpt-6-luna'
                        CHECK (length(model) BETWEEN 1 AND 100),
                    reasoning_effort TEXT NOT NULL DEFAULT 'medium'
                        CHECK (reasoning_effort IN (
                            'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra'
                        )),
                    sandbox TEXT NOT NULL DEFAULT 'read-only'
                        CHECK (sandbox IN ('read-only', 'workspace-write', 'danger-full-access')),
                    ask_for_approval TEXT NOT NULL DEFAULT 'never'
                        CHECK (ask_for_approval IN ('on-request', 'never')),
                    codex_thread_id TEXT UNIQUE,
                    pi_session_id TEXT,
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
                "DEFAULT 'gpt-6-luna' CHECK (length(model) BETWEEN 1 AND 100)"
            )
        if "reasoning_effort" not in agent_columns:
            connection.execute(
                "ALTER TABLE agents ADD COLUMN reasoning_effort TEXT NOT NULL "
                "DEFAULT 'medium' CHECK (reasoning_effort IN "
                "('minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra'))"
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
                    status IN ('complete', 'pending', 'error', 'stopped')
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

        migrate_stopped_message_status(connection)

        connection.execute(
            "CREATE INDEX IF NOT EXISTS agents_room_name ON agents(room_id, name COLLATE NOCASE)"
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
        connection.execute(
            "UPDATE messages SET content = ?, status = 'error' WHERE status = 'pending'",
            (GENERIC_AGENT_ERROR,),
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


def remove_pi_session_directory(settings: Settings, agent_id: str) -> None:
    agent_dir = pi_session_directory(settings, agent_id)
    if not agent_dir.exists():
        return
    if agent_dir.is_symlink() or not agent_dir.is_dir():
        raise ValueError("Pi agent session storage is invalid.")
    shutil.rmtree(agent_dir)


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


class ChatroomServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], settings: Settings) -> None:
        self.settings = settings
        self.agent_locks: dict[str, threading.Lock] = {}
        self.agent_locks_guard = threading.Lock()
        self.room_locks: dict[str, threading.Lock] = {}
        self.room_locks_guard = threading.Lock()
        self.turn_slots_guard = threading.Lock()
        self.turn_slots = threading.BoundedSemaphore(MAX_CONCURRENT_AGENT_TURNS)
        self.request_slots = threading.BoundedSemaphore(32)
        self.processes: set[subprocess.Popen[bytes]] = set()
        self.processes_guard = threading.Lock()
        self.active_work: dict[tuple[str, str], AgentWorkControl] = {}
        self.active_work_guard = threading.Lock()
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

    def register_work(self, room_id: str, work_id: str) -> AgentWorkControl:
        key = (room_id, work_id)
        control = AgentWorkControl()
        with self.active_work_guard:
            if key in self.active_work:
                raise RequestError(409, "Agent work is already running.")
            self.active_work[key] = control
        return control

    def stop_work(self, room_id: str, work_id: str) -> bool:
        with self.active_work_guard:
            control = self.active_work.get((room_id, work_id))
            if control is None:
                return False
            control.cancel()
            return True

    def unregister_work(
        self, room_id: str, work_id: str, control: AgentWorkControl
    ) -> None:
        with self.active_work_guard:
            key = (room_id, work_id)
            if self.active_work.get(key) is control:
                del self.active_work[key]

    def active_work_ids(self, room_id: str) -> list[str]:
        with self.active_work_guard:
            return [
                work_id
                for active_room_id, work_id in self.active_work
                if active_room_id == room_id
            ]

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
        try:
            query = parse_qs(urlsplit(self.path).query, keep_blank_values=True, strict_parsing=True)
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
        if path == "/":
            self.send_bytes(200, (STATIC_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
            return
        if path == "/static/app.js":
            self.send_bytes(200, (STATIC_DIR / "app.js").read_bytes(), "text/javascript; charset=utf-8")
            return
        if path == "/static/styles.css":
            self.send_bytes(200, (STATIC_DIR / "styles.css").read_bytes(), "text/css; charset=utf-8")
            return
        if path == "/api/session":
            session = self.get_session()
            if session is None:
                session_token, _ = self.create_session()
            else:
                session_token, _ = session
            self.send_session(session_token)
            return
        if path == "/api/rooms":
            self.require_session()
            with database(self.settings.db_path) as connection:
                rows = connection.execute(
                    """SELECT chatrooms.id, chatrooms.name, chatrooms.created_at,
                              chatrooms.updated_at, chatrooms.max_agent_fanout,
                              chatrooms.max_agent_chat_turns,
                              COUNT(DISTINCT agents.id) AS agent_count,
                              COUNT(DISTINCT messages.id) AS message_count
                       FROM chatrooms
                       LEFT JOIN agents ON agents.room_id = chatrooms.id
                       LEFT JOIN messages ON messages.room_id = chatrooms.id
                       GROUP BY chatrooms.id
                       ORDER BY chatrooms.updated_at DESC, chatrooms.id ASC"""
                ).fetchall()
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
                              agents.created_at, agents.updated_at,
                              COUNT(messages.id) AS message_count
                       FROM agents
                       LEFT JOIN messages ON messages.agent_id = agents.id
                       WHERE agents.room_id = ?
                       GROUP BY agents.id
                       ORDER BY agents.created_at ASC, agents.id ASC""",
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
                            "hasSession": (
                                row["codex_thread_id"] is not None
                                or row["pi_session_id"] is not None
                            ),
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
                        """SELECT message.id, message.agent_id, message.quote_message_id,
                                  message.role, message.author_name, message.content,
                                  message.status, message.created_at,
                                  quoted.role AS quote_role,
                                  quoted.author_name AS quote_author_name,
                                  quoted.content AS quote_content
                           FROM messages AS message
                           LEFT JOIN messages AS quoted
                             ON quoted.id = message.quote_message_id
                            AND quoted.room_id = message.room_id
                           WHERE message.room_id = ?
                           ORDER BY message.id DESC LIMIT ?""",
                        (room_id, limit),
                    ).fetchall()
                else:
                    rows = connection.execute(
                        """SELECT message.id, message.agent_id, message.quote_message_id,
                                  message.role, message.author_name, message.content,
                                  message.status, message.created_at,
                                  quoted.role AS quote_role,
                                  quoted.author_name AS quote_author_name,
                                  quoted.content AS quote_content
                           FROM messages AS message
                           LEFT JOIN messages AS quoted
                             ON quoted.id = message.quote_message_id
                            AND quoted.room_id = message.room_id
                           WHERE message.room_id = ? AND message.id < ?
                           ORDER BY message.id DESC LIMIT ?""",
                        (room_id, before, limit),
                    ).fetchall()
            has_more = len(rows) == limit
            rows = list(reversed(rows))
            messages = [
                {
                    "id": row["id"],
                    "agentId": row["agent_id"],
                    "role": row["role"],
                    "authorName": row["author_name"],
                    "content": row["content"],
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
                for row in rows
            ]
            self.send_json(
                200,
                {
                    "messages": messages,
                    "activeWorkIds": self.chatroom_server.active_work_ids(room_id),
                    "hasMore": has_more,
                    "nextBefore": messages[0]["id"] if messages else None,
                },
            )
            return
        raise RequestError(404, "Page not found.")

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
        match = re.fullmatch(
            r"/api/rooms/([0-9a-fA-F-]{36})/work/([0-9a-fA-F-]{36})/stop",
            path,
        )
        if match:
            room_id = canonical_uuid(match.group(1))
            work_id = canonical_uuid(match.group(2))
            if room_id is None or work_id is None:
                raise RequestError(404, "Agent work not found.")
            self.stop_agent_work(room_id, work_id)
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
        }:
            raise RequestError(400, "Invalid chatroom details.")
        name = self.valid_room_name(payload["name"])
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
        with database(self.settings.db_path) as connection:
            connection.execute(
                """INSERT INTO chatrooms
                   (id, name, created_at, updated_at, max_agent_fanout, max_agent_chat_turns)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (room_id, name, now, now, max_agent_fanout, max_agent_chat_turns),
            )
        security_event("chatroom_created")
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
        with database(self.settings.db_path) as connection:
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
        security_event("chatroom_settings_updated")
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
        if "name" not in payload or not set(payload) <= {
            "name",
            "runtime",
            "model",
            "reasoningEffort",
            "sandbox",
            "askForApproval",
        }:
            raise RequestError(400, "Invalid agent details.")
        name = self.valid_agent_name(payload["name"])
        runtime = self.valid_agent_runtime(payload.get("runtime", DEFAULT_AGENT_RUNTIME))
        if runtime == "pi" and self.settings.pi_bin is None:
            raise RequestError(400, "Pi CLI was not found. Set PI_BIN or add pi to PATH.")
        model = self.valid_agent_model(payload.get("model", DEFAULT_AGENT_MODEL))
        reasoning_effort = self.valid_agent_reasoning_effort(
            payload.get("reasoningEffort", DEFAULT_AGENT_REASONING_EFFORT), runtime
        )
        sandbox = self.valid_agent_sandbox(
            payload.get("sandbox", DEFAULT_AGENT_SANDBOX)
        )
        ask_for_approval = self.valid_agent_ask_for_approval(
            payload.get("askForApproval", DEFAULT_AGENT_ASK_FOR_APPROVAL)
        )
        now = int(time.time())
        agent_id = str(uuid.uuid4())
        room_lock = self.chatroom_server.room_lock(room_id)
        if not room_lock.acquire(blocking=False):
            raise RequestError(409, "This chatroom is being deleted. Try again shortly.")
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
                        sandbox, ask_for_approval, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (agent_id, room_id, name, runtime, model, reasoning_effort,
                     sandbox, ask_for_approval, now, now),
                )
                connection.execute(
                    "UPDATE chatrooms SET updated_at = ? WHERE id = ?", (now, room_id)
                )
        finally:
            room_lock.release()
        security_event("agent_created")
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
                    "hasSession": False,
                    "createdAt": iso_timestamp(now),
                    "updatedAt": iso_timestamp(now),
                    "messageCount": 0,
                }
            },
        )

    def rename_agent(self, agent_id: str) -> None:
        self.require_session(csrf=True)
        payload = self.read_json_body()
        allowed_fields = {"name", "runtime", "model", "reasoningEffort", "sandbox", "askForApproval"}
        if not payload or not set(payload) <= allowed_fields:
            raise RequestError(400, "Invalid agent details.")
        with database(self.settings.db_path) as connection:
            agent_room = connection.execute(
                "SELECT room_id FROM agents WHERE id = ?",
                (agent_id,),
            ).fetchone()
        if agent_room is None:
            raise RequestError(404, "Agent not found.")
        room_lock = self.chatroom_server.room_lock(agent_room["room_id"])
        if not room_lock.acquire(blocking=False):
            raise RequestError(409, "This chatroom is being deleted. Try again shortly.")
        agent_lock = self.chatroom_server.agent_lock(agent_id)
        if not agent_lock.acquire(blocking=False):
            room_lock.release()
            raise RequestError(409, "Wait for this agent to finish its reply before changing its settings.")
        try:
            with database(self.settings.db_path) as connection:
                connection.execute("BEGIN IMMEDIATE")
                agent = connection.execute(
                    "SELECT room_id, name, runtime, model, reasoning_effort, "
                    "sandbox, ask_for_approval, codex_thread_id, pi_session_id "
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
                names = connection.execute(
                    "SELECT id, name FROM agents WHERE room_id = ? AND id <> ?",
                    (agent["room_id"], agent_id),
                ).fetchall()
                if any(row["name"].casefold() == name.casefold() for row in names):
                    raise RequestError(409, "An agent with this name already exists in the chatroom.")

            runtime_changed = runtime != agent["runtime"]
            if runtime_changed:
                if agent["codex_thread_id"] is not None:
                    valid_thread_id = canonical_uuid(agent["codex_thread_id"])
                    if valid_thread_id is None:
                        raise RequestError(500, "The saved Codex session could not be identified.")
                    try:
                        subprocess.run(
                            [self.settings.codex_bin, "delete", "--force", valid_thread_id],
                            check=True,
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=20,
                        )
                    except (OSError, subprocess.SubprocessError):
                        raise RequestError(
                            502,
                            "The saved Codex session could not be deleted. Check Codex CLI status and retry.",
                        ) from None
                try:
                    remove_pi_session_directory(self.settings, agent_id)
                except (OSError, ValueError):
                    raise RequestError(500, "The saved Pi session could not be deleted.") from None

            now = int(time.time())
            with database(self.settings.db_path) as connection:
                cursor = connection.execute(
                    "UPDATE agents SET name = ?, runtime = ?, model = ?, reasoning_effort = ?, "
                    "sandbox = ?, ask_for_approval = ?, "
                    "codex_thread_id = CASE WHEN ? THEN NULL ELSE codex_thread_id END, "
                    "pi_session_id = CASE WHEN ? THEN NULL ELSE pi_session_id END, "
                    "updated_at = ? WHERE id = ?",
                    (name, runtime, model, reasoning_effort, sandbox, ask_for_approval,
                     runtime_changed, runtime_changed, now, agent_id),
                )
            if cursor.rowcount == 0:
                raise RequestError(404, "Agent not found.")
        finally:
            agent_lock.release()
            room_lock.release()
        if name != agent["name"]:
            security_event("agent_renamed")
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
                "updatedAt": iso_timestamp(now),
            },
        )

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
        room_lock = self.chatroom_server.room_lock(agent_room["room_id"])
        if not room_lock.acquire(blocking=False):
            raise RequestError(409, "This chatroom is being deleted. Try again shortly.")
        lock = self.chatroom_server.agent_lock(agent_id)
        if not lock.acquire(blocking=False):
            room_lock.release()
            raise RequestError(409, "Wait for this agent to finish its reply before deleting it.")
        try:
            with database(self.settings.db_path) as connection:
                row = connection.execute(
                    "SELECT runtime, codex_thread_id, pi_session_id FROM agents WHERE id = ?",
                    (agent_id,),
                ).fetchone()
            if row is None:
                raise RequestError(404, "Agent not found.")
            thread_id = row["codex_thread_id"]
            if thread_id is not None:
                valid_thread_id = canonical_uuid(thread_id)
                if valid_thread_id is None:
                    raise RequestError(500, "The saved Codex session could not be identified.")
                try:
                    subprocess.run(
                        [self.settings.codex_bin, "delete", "--force", valid_thread_id],
                        check=True,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=20,
                    )
                except (OSError, subprocess.SubprocessError):
                    raise RequestError(
                        502,
                        "The Codex session could not be deleted. Check Codex CLI status and retry.",
                    ) from None
            try:
                remove_pi_session_directory(self.settings, agent_id)
            except (OSError, ValueError):
                raise RequestError(500, "The Pi session could not be deleted. The agent was kept.") from None
            with database(self.settings.db_path) as connection:
                connection.execute("DELETE FROM agents WHERE id = ?", (agent_id,))
            security_event("agent_deleted")
            self.send_json(200, {"deleted": True})
        finally:
            lock.release()
            room_lock.release()

    def delete_room(self, room_id: str) -> None:
        self.require_session(csrf=True)
        server = self.chatroom_server
        room_lock = server.room_lock(room_id)
        if not room_lock.acquire(blocking=False):
            raise RequestError(409, "This chatroom is already being deleted. Try again shortly.")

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

            for agent in agents:
                lock = server.agent_lock(agent["id"])
                if not lock.acquire(blocking=False):
                    raise RequestError(
                        409,
                        "Wait for this chatroom's agents to finish replying before deleting it.",
                    )
                agent_locks.append(lock)

            sessions = []
            for agent in agents:
                thread_id = agent["codex_thread_id"]
                if thread_id is None:
                    continue
                valid_thread_id = canonical_uuid(thread_id)
                if valid_thread_id is None:
                    raise RequestError(500, "A saved Codex session could not be identified.")
                sessions.append((agent["id"], valid_thread_id))

            for agent_id, thread_id in sessions:
                try:
                    subprocess.run(
                        [self.settings.codex_bin, "delete", "--force", thread_id],
                        check=True,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=20,
                    )
                except (OSError, subprocess.SubprocessError):
                    raise RequestError(
                        502,
                        "A saved Codex session could not be deleted. The chatroom was kept; retry after checking Codex CLI status.",
                    ) from None
                with database(self.settings.db_path) as connection:
                    connection.execute(
                        "UPDATE agents SET codex_thread_id = NULL WHERE id = ? AND room_id = ?",
                        (agent_id, room_id),
                    )

            for agent in agents:
                try:
                    remove_pi_session_directory(self.settings, agent["id"])
                except (OSError, ValueError):
                    raise RequestError(
                        500,
                        "A saved Pi session could not be deleted. The chatroom was kept.",
                    ) from None
                if agent["pi_session_id"] is not None:
                    with database(self.settings.db_path) as connection:
                        connection.execute(
                            "UPDATE agents SET pi_session_id = NULL WHERE id = ? AND room_id = ?",
                            (agent["id"], room_id),
                        )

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

    @staticmethod
    def valid_agent_model(value: Any) -> str:
        if (
            not isinstance(value, str)
            or len(value) > MAX_AGENT_MODEL_CHARS
            or AGENT_MODEL_PATTERN.fullmatch(value) is None
        ):
            raise RequestError(400, "Model must be a 1 to 100 character model identifier.")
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

    def stop_agent_work(self, room_id: str, work_id: str) -> None:
        self.require_session(csrf=True)
        if self.read_json_body():
            raise RequestError(400, "Invalid stop request.")
        with database(self.settings.db_path) as connection:
            room = connection.execute(
                "SELECT id FROM chatrooms WHERE id = ?", (room_id,)
            ).fetchone()
        if room is None:
            raise RequestError(404, "Chatroom not found.")
        stopping = self.chatroom_server.stop_work(room_id, work_id)
        if stopping:
            security_event("agent_work_stop_requested")
        self.send_json(200, {"stopping": stopping})

    def post_message(self, room_id: str) -> None:
        self.require_session(csrf=True)
        payload = self.read_json_body()
        user_author_name = "You"
        quoted_message = None
        quote_message_id = None
        if (
            "message" in payload
            and set(payload) <= {"message", "quoteMessageId", "workId"}
            and isinstance(payload["message"], str)
        ):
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
            work_id = (
                canonical_uuid(payload["workId"])
                if "workId" in payload
                else str(uuid.uuid4())
            )
            if work_id is None:
                raise RequestError(400, "Invalid agent work id.")

            with database(self.settings.db_path) as connection:
                room = connection.execute(
                    """SELECT id, max_agent_fanout, max_agent_chat_turns
                       FROM chatrooms WHERE id = ?""",
                    (room_id,),
                ).fetchone()
                if room is None:
                    raise RequestError(404, "Chatroom not found.")
                max_agent_fanout = room["max_agent_fanout"]
                max_agent_chat_turns = room["max_agent_chat_turns"]
                agents = connection.execute(
                    "SELECT id, name, runtime, model, reasoning_effort, "
                    "codex_thread_id, pi_session_id "
                    "FROM agents WHERE room_id = ?",
                    (room_id,),
                ).fetchall()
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
                if quoted_message["role"] not in {"user", "assistant"} or quoted_message["status"] != "complete":
                    raise RequestError(400, "Only completed messages can be quoted.")
                quoted_content = quoted_message["content"]
                if (
                    not quoted_content
                    or len(quoted_content) > MAX_REPLY_CHARS
                    or any(0xD800 <= ord(char) <= 0xDFFF for char in quoted_content)
                ):
                    raise RequestError(400, "This message cannot be quoted.")
            targets, mention_spans = resolve_agent_mentions(message, agents)
            if len(targets) > max_agent_fanout:
                raise RequestError(
                    400, f"Mention at most {max_agent_fanout} agents in one message."
                )
            prompt = message
            for start, end in reversed(mention_spans):
                prompt = prompt[:start] + prompt[end:]
            prompt = prompt.strip()
            if not prompt:
                raise RequestError(400, "Add a message after the agent mentions.")
            message_prompt = prompt
            prompt = ""
            if quoted_message is not None:
                quoted_context = json.dumps(
                    {
                        "role": quoted_message["role"],
                        "author": quoted_message["author_name"],
                        "content": quoted_content,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                prompt = (
                    "The user quoted an earlier chat message as context: "
                    f"{quoted_context}\n\n"
                    f"{prompt}"
                )
            prompt += f"User's new prompt:\n{message_prompt}"
        else:
            raise RequestError(400, "Invalid message.")

        server = self.chatroom_server
        reservations: list[dict[str, Any]] = []
        reservations_guard = threading.Lock()
        tasks: list[dict[str, Any]] = []
        work_control: AgentWorkControl | None = None

        def release_reservation(reservation: dict[str, Any]) -> None:
            with reservations_guard:
                if not reservation["active"]:
                    return
                reservation["active"] = False
                has_slot = reservation["slot"]
            reservation["lock"].release()
            if has_slot:
                server.turn_slots.release()

        try:
            for target in sorted(targets, key=lambda item: item["id"]):
                lock = server.agent_lock(target["id"])
                if not lock.acquire(blocking=False):
                    raise RequestError(409, f"Agent {target['name']} is already replying.")
                reservations.append({"lock": lock, "slot": False, "active": True})

            with server.turn_slots_guard:
                acquired_slots = 0
                for _ in targets:
                    if not server.turn_slots.acquire(blocking=False):
                        for _ in range(acquired_slots):
                            server.turn_slots.release()
                        raise RequestError(429, "The chat service is busy. Try again shortly.")
                    acquired_slots += 1
                for reservation in reservations:
                    reservation["slot"] = True

            work_control = server.register_work(room_id, work_id)

            reservations_by_agent = {
                target["id"]: reservation
                for target, reservation in zip(
                    sorted(targets, key=lambda item: item["id"]), reservations
                )
            }
            now = int(time.time())
            with database(self.settings.db_path) as connection:
                current_by_id = {}
                for target in targets:
                    agent = connection.execute(
                        "SELECT id, name, runtime, model, reasoning_effort, "
                        "sandbox, ask_for_approval, codex_thread_id, pi_session_id "
                        "FROM agents WHERE room_id = ? AND id = ?",
                        (room_id, target["id"]),
                    ).fetchone()
                    if agent is not None:
                        current_by_id[agent["id"]] = agent
                if len(current_by_id) != len(targets):
                    raise RequestError(404, "One or more agents were removed. Refresh and try again.")
                user_cursor = connection.execute(
                    """INSERT INTO messages
                       (room_id, agent_id, quote_message_id, role, author_name,
                        content, status, created_at)
                       VALUES (?, NULL, ?, 'user', ?, ?, 'complete', ?)""",
                    (room_id, quote_message_id, user_author_name, message, now),
                )
                for target in targets:
                    agent = current_by_id[target["id"]]
                    cursor = connection.execute(
                        """INSERT INTO messages
                           (room_id, agent_id, role, author_name, content, status, created_at)
                           VALUES (?, ?, 'assistant', ?, '', 'pending', ?)""",
                        (room_id, agent["id"], agent["name"], now),
                    )
                    tasks.append(
                        {
                            "assistant_id": cursor.lastrowid,
                            "user_message_id": user_cursor.lastrowid,
                            "agent_id": agent["id"],
                            "agent_name": agent["name"],
                            "runtime": agent["runtime"],
                            "model": agent["model"],
                            "reasoning_effort": agent["reasoning_effort"],
                            "sandbox": agent["sandbox"],
                            "ask_for_approval": agent["ask_for_approval"],
                            "thread_id": agent["codex_thread_id"],
                            "pi_session_id": agent["pi_session_id"],
                        }
                    )
                    connection.execute(
                        "UPDATE agents SET updated_at = ? WHERE id = ?",
                        (now, agent["id"]),
                    )
                connection.execute("UPDATE chatrooms SET updated_at = ? WHERE id = ?", (now, room_id))

            self.begin_event_stream()
            self.send_event({"type": "work_started", "workId": work_id})
            for task in tasks:
                self.send_event(
                    {
                        "type": "started",
                        "assistantId": task["assistant_id"],
                        "agentId": task["agent_id"],
                        "agentName": task["agent_name"],
                        "userMessageId": task["user_message_id"],
                        "userAuthorName": user_author_name,
                    }
                )

            def run_target(
                task: dict[str, Any],
                agent_prompt: str | None = None,
                system_prompt: str | None = None,
            ) -> None:
                assistant_id = task["assistant_id"]
                agent_id = task["agent_id"]
                header = system_prompt or agent_prompt_header(
                    agent_id, task["agent_name"], agents
                )
                target_prompt = prompt if agent_prompt is None else agent_prompt
                reply = ""
                streamed_reply_parts: list[str] = []
                success = False
                last_checkpoint_at = 0.0

                def forward_delta(text: str) -> None:
                    nonlocal last_checkpoint_at
                    streamed_reply_parts.append(text)
                    self.send_event(
                        {"type": "delta", "assistantId": assistant_id, "text": text}
                    )
                    now = time.monotonic()
                    if not text or now - last_checkpoint_at < 0.25:
                        return
                    last_checkpoint_at = now
                    try:
                        with database(self.settings.db_path) as connection:
                            connection.execute(
                                "UPDATE messages SET content = ? "
                                "WHERE id = ? AND agent_id = ? AND status = 'pending'",
                                (
                                    "".join(streamed_reply_parts)[:MAX_REPLY_CHARS],
                                    assistant_id,
                                    agent_id,
                                ),
                            )
                    except sqlite3.Error as exc:
                        LOGGER.error(
                            "agent_stream_checkpoint_failed type=%s",
                            type(exc).__name__,
                        )

                try:
                    failure_message = GENERIC_AGENT_ERROR
                    work_control.check_cancelled()
                    session_id, reply = run_agent_turn(
                        server=server,
                        agent_id=agent_id,
                        runtime=task["runtime"],
                        system_prompt=header,
                        existing_codex_thread_id=task["thread_id"],
                        existing_pi_session_id=task["pi_session_id"],
                        model=task["model"],
                        reasoning_effort=task["reasoning_effort"],
                        sandbox=task["sandbox"],
                        ask_for_approval=task["ask_for_approval"],
                        prompt=target_prompt,
                        work_control=work_control,
                        on_delta=forward_delta,
                    )
                    success = bool(reply.strip()) and session_id is not None
                except Exception as exc:
                    if not work_control.is_cancelled():
                        failure_message = agent_failure_message(
                            exc, self.settings.agent_timeout_seconds
                        )
                        LOGGER.error(
                            "agent_turn_failed runtime=%s type=%s",
                            task["runtime"],
                            type(exc).__name__,
                        )

                stopped = work_control.is_cancelled()
                if stopped:
                    success = False
                    if not reply:
                        reply = "".join(streamed_reply_parts)
                status = "stopped" if stopped else "complete" if success else "error"
                stored_reply = reply[:MAX_REPLY_CHARS]
                if stopped and not stored_reply:
                    stored_reply = "Stopped by you."
                elif not success and not stored_reply:
                    stored_reply = failure_message
                try:
                    with database(self.settings.db_path) as connection:
                        cursor = connection.execute(
                            "UPDATE messages SET content = ?, status = ? "
                            "WHERE id = ? AND agent_id = ? AND status = 'pending'",
                            (stored_reply, status, assistant_id, agent_id),
                        )
                        if cursor.rowcount != 1:
                            raise sqlite3.DatabaseError("Pending reply was not found.")
                        connection.execute(
                            "UPDATE agents SET updated_at = ? WHERE id = ?",
                            (int(time.time()), agent_id),
                        )
                        connection.execute(
                            "UPDATE chatrooms SET updated_at = ? WHERE id = ?",
                            (int(time.time()), room_id),
                        )
                except sqlite3.Error as exc:
                    LOGGER.error("agent_reply_save_failed type=%s", type(exc).__name__)
                    success = False
                    status = "error"
                    stored_reply = GENERIC_AGENT_ERROR

                task["reply"] = stored_reply
                task["success"] = success
                task["status"] = status
                if status == "stopped":
                    self.send_event({"type": "stopped", "assistantId": assistant_id})
                elif success:
                    self.send_event(
                        {
                            "type": "done",
                            "assistantId": assistant_id,
                        }
                    )
                else:
                    self.send_event(
                        {
                            "type": "error",
                            "assistantId": assistant_id,
                            "message": failure_message,
                        }
                    )

            def run_reserved_target(task: dict[str, Any]) -> None:
                try:
                    run_target(task)
                except Exception as exc:
                    LOGGER.error("agent_task_failed type=%s", type(exc).__name__)
                    self.send_event(
                        {
                            "type": "error",
                            "assistantId": task["assistant_id"],
                            "message": GENERIC_AGENT_ERROR,
                        }
                    )
                finally:
                    release_reservation(reservations_by_agent[task["agent_id"]])

            with ThreadPoolExecutor(max_workers=len(tasks)) as executor:
                futures = [executor.submit(run_reserved_target, task) for task in tasks]
                for future in futures:
                    future.result()

            pending_mentions: deque[dict[str, Any]] = deque()

            def enqueue_agent_mentions(source_task: dict[str, Any]) -> None:
                with database(self.settings.db_path) as connection:
                    room_agents = connection.execute(
                        "SELECT id, name FROM agents WHERE room_id = ? ORDER BY name COLLATE NOCASE",
                        (room_id,),
                    ).fetchall()
                mentioned, _ = find_agent_mentions(source_task["reply"], room_agents)
                mentioned = [
                    target for target in mentioned if target["id"] != source_task["agent_id"]
                ]
                if len(mentioned) > max_agent_fanout:
                    self.send_event(
                        {
                            "type": "notice",
                            "message": f"Only the first {max_agent_fanout} agent mentions in one reply can start a response.",
                        }
                    )
                for target in mentioned[:max_agent_fanout]:
                    pending_mentions.append(
                        {
                            "agent_id": target["id"],
                            "agent_name": target["name"],
                            "source_id": source_task["assistant_id"],
                            "source_name": source_task["agent_name"],
                        }
                    )

            for task in tasks:
                if work_control.is_cancelled():
                    break
                if task.get("success"):
                    enqueue_agent_mentions(task)

            followup_count = 0
            while (
                pending_mentions
                and followup_count < max_agent_chat_turns
                and not work_control.is_cancelled()
            ):
                mention = pending_mentions.popleft()
                if work_control.is_cancelled():
                    break
                agent_lock = server.agent_lock(mention["agent_id"])
                if not agent_lock.acquire(blocking=False):
                    self.send_event(
                        {
                            "type": "notice",
                            "message": f"@{mention['agent_name']} is already replying; this mention was skipped.",
                        }
                    )
                    continue
                followup_reservation = {
                    "lock": agent_lock,
                    "slot": False,
                    "active": True,
                }
                if not server.turn_slots.acquire(blocking=False):
                    release_reservation(followup_reservation)
                    self.send_event(
                        {
                            "type": "notice",
                            "message": "The chat service is busy; this agent mention was skipped.",
                        }
                    )
                    continue
                followup_reservation["slot"] = True
                try:
                    if work_control.is_cancelled():
                        continue
                    with database(self.settings.db_path) as connection:
                        agent = connection.execute(
                            "SELECT id, room_id, name, runtime, model, reasoning_effort, "
                            "sandbox, ask_for_approval, codex_thread_id, pi_session_id "
                            "FROM agents WHERE room_id = ? AND id = ?",
                            (room_id, mention["agent_id"]),
                        ).fetchone()
                        source = connection.execute(
                            "SELECT id, role, author_name, content, status FROM messages "
                            "WHERE room_id = ? AND id = ?",
                            (room_id, mention["source_id"]),
                        ).fetchone()
                        if agent is None or source is None or source["status"] != "complete":
                            self.send_event(
                                {
                                    "type": "notice",
                                    "message": f"@{mention['agent_name']} could not be reached because the chat changed.",
                                }
                            )
                            continue
                        now = int(time.time())
                        cursor = connection.execute(
                            """INSERT INTO messages
                               (room_id, agent_id, quote_message_id, role, author_name,
                                content, status, created_at)
                               VALUES (?, ?, ?, 'assistant', ?, '', 'pending', ?)""",
                            (room_id, agent["id"], source["id"], agent["name"], now),
                        )
                        followup_task = {
                            "assistant_id": cursor.lastrowid,
                            "agent_id": agent["id"],
                            "agent_name": agent["name"],
                            "runtime": agent["runtime"],
                            "model": agent["model"],
                            "reasoning_effort": agent["reasoning_effort"],
                            "sandbox": agent["sandbox"],
                            "ask_for_approval": agent["ask_for_approval"],
                            "thread_id": agent["codex_thread_id"],
                            "pi_session_id": agent["pi_session_id"],
                        }
                        tasks.append(followup_task)
                        connection.execute(
                            "UPDATE agents SET updated_at = ? WHERE id = ?",
                            (now, agent["id"]),
                        )
                        connection.execute(
                            "UPDATE chatrooms SET updated_at = ? WHERE id = ?",
                            (now, room_id),
                        )
                        current_agents = connection.execute(
                            "SELECT id, name FROM agents WHERE room_id = ? ORDER BY name COLLATE NOCASE",
                            (room_id,),
                        ).fetchall()

                    quote = {
                        "id": source["id"],
                        "role": source["role"],
                        "authorName": source["author_name"],
                        "content": source["content"],
                    }
                    self.send_event(
                        {
                            "type": "started",
                            "assistantId": followup_task["assistant_id"],
                            "agentId": followup_task["agent_id"],
                            "agentName": followup_task["agent_name"],
                            "quote": quote,
                        }
                    )
                    triggering_message = clip_agent_source_message(
                        source["content"]
                    )
                    followup_system_prompt = agent_prompt_header(
                        followup_task["agent_id"],
                        followup_task["agent_name"],
                        current_agents,
                    )
                    agent_prompt = (
                        f"Message from @{source['author_name']}: "
                        f"{triggering_message}"
                    )
                    followup_count += 1
                    try:
                        run_target(
                            followup_task,
                            agent_prompt,
                            system_prompt=followup_system_prompt,
                        )
                    except Exception as exc:
                        LOGGER.error("agent_task_failed type=%s", type(exc).__name__)
                        with database(self.settings.db_path) as connection:
                            connection.execute(
                                "UPDATE messages SET content = ?, status = 'error' "
                                "WHERE id = ? AND status = 'pending'",
                                (GENERIC_AGENT_ERROR, followup_task["assistant_id"]),
                            )
                        followup_task["reply"] = GENERIC_AGENT_ERROR
                        followup_task["success"] = False
                        self.send_event(
                            {
                                "type": "error",
                                "assistantId": followup_task["assistant_id"],
                                "message": GENERIC_AGENT_ERROR,
                            }
                        )
                    if followup_task.get("success"):
                        enqueue_agent_mentions(followup_task)
                finally:
                    release_reservation(followup_reservation)

            if pending_mentions and max_agent_chat_turns == 0:
                self.send_event(
                    {
                        "type": "notice",
                        "message": "Agent follow-up replies are disabled in this chatroom.",
                    }
                )
            elif pending_mentions:
                self.send_event(
                    {
                        "type": "notice",
                        "message": f"Agent discussion stopped after {max_agent_chat_turns} replies for this user message.",
                    }
                )
            if work_control.is_cancelled():
                self.send_event({"type": "work_stopped", "workId": work_id})
        finally:
            for reservation in reservations:
                release_reservation(reservation)
            if tasks:
                try:
                    with database(self.settings.db_path) as connection:
                        for task in tasks:
                            if work_control is not None and work_control.is_cancelled():
                                connection.execute(
                                    "UPDATE messages SET content = CASE WHEN content = '' "
                                    "THEN 'Stopped by you.' ELSE content END, status = 'stopped' "
                                    "WHERE id = ? AND status = 'pending'",
                                    (task["assistant_id"],),
                                )
                            else:
                                connection.execute(
                                    "UPDATE messages SET content = ?, status = 'error' "
                                    "WHERE id = ? AND status = 'pending'",
                                    (GENERIC_AGENT_ERROR, task["assistant_id"]),
                                )
                except sqlite3.Error:
                    LOGGER.error("pending_message_cleanup_failed")
            if work_control is not None:
                server.unregister_work(room_id, work_id, work_control)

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
    system_prompt: str,
    existing_codex_thread_id: str | None,
    existing_pi_session_id: str | None,
    model: str,
    reasoning_effort: str,
    sandbox: str,
    ask_for_approval: str,
    prompt: str,
    work_control: AgentWorkControl,
    on_delta: Any,
) -> tuple[str | None, str]:
    work_control.check_cancelled()
    if runtime == "codex":
        codex_prompt = f"{system_prompt}\n\n{prompt}"
        return run_codex_turn(
            server=server,
            agent_id=agent_id,
            existing_thread_id=existing_codex_thread_id,
            model=model,
            reasoning_effort=reasoning_effort,
            sandbox=sandbox,
            ask_for_approval=ask_for_approval,
            prompt=codex_prompt,
            work_control=work_control,
            on_delta=on_delta,
        )
    if runtime == "pi":
        return run_pi_turn(
            server=server,
            agent_id=agent_id,
            existing_session_id=existing_pi_session_id,
            system_prompt=system_prompt,
            model=model,
            thinking_level=reasoning_effort,
            prompt=prompt,
            work_control=work_control,
            on_delta=on_delta,
        )
    raise ValueError("Unsupported agent runtime.")


def run_pi_turn(
    server: ChatroomServer,
    agent_id: str,
    existing_session_id: str | None,
    system_prompt: str,
    model: str,
    thinking_level: str,
    prompt: str,
    work_control: AgentWorkControl,
    on_delta: Any,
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
    argv = [
        settings.pi_bin,
        "--approve",
        "--no-context-files",
        "--mode",
        "json",
        "--model",
        model,
        "--thinking",
        thinking_level,
        "--session-dir",
        str(session_dir),
        "--session-id",
        valid_session_id,
        "--system-prompt",
        system_prompt,
    ]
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
    model: str,
    reasoning_effort: str,
    sandbox: str,
    ask_for_approval: str,
    prompt: str,
    work_control: AgentWorkControl,
    on_delta: Any,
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
        "--json",
        "--cd",
        str(settings.workspace),
        "--model",
        model,
        "--config",
        f"model_reasoning_effort={reasoning_effort}",
    ]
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
