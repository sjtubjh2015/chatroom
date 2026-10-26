import http.client
import json
import os
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS_DIR.parent))

import server  # noqa: E402

FAKE_CODEX = TESTS_DIR / "fake_codex.py"
FAKE_PI = TESTS_DIR / "fake_pi.py"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def developer_instructions(config: str) -> str:
    # The server writes this value with json.dumps, so JSON reads it back
    # without needing a TOML parser.
    key, _, value = config.partition("=")
    assert key == "developer_instructions", config
    return json.loads(value)


def wait_for(predicate, timeout=10.0, interval=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError("condition was not met in time")


class EventReader(threading.Thread):
    def __init__(self, port, room_id, cookie):
        super().__init__(daemon=True)
        self.events = []
        self.lock = threading.Lock()
        self.connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        self.connection.request(
            "GET",
            f"/api/rooms/{room_id}/events",
            headers={"Host": f"127.0.0.1:{port}", "Cookie": cookie},
        )
        self.sock = self.connection.sock
        self.response = self.connection.getresponse()

    def run(self):
        try:
            for raw in self.response:
                line = raw.decode("utf-8").rstrip("\n")
                if line.startswith("data: "):
                    with self.lock:
                        self.events.append(json.loads(line[6:]))
        except (OSError, ValueError):
            return

    def of_type(self, kind):
        with self.lock:
            return [event for event in self.events if event["type"] == kind]

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.connection.close()


class ServerTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.data_dir = root / "data"
        self.data_dir.mkdir()
        self.script_path = root / "script.json"
        self.log_path = root / "codex.log"
        self.log_path.touch()
        self.set_script({})
        os.environ["FAKE_CODEX_SCRIPT"] = str(self.script_path)
        os.environ["FAKE_CODEX_LOG"] = str(self.log_path)
        self.pi_log_path = root / "pi.log"
        self.pi_log_path.touch()
        os.environ["FAKE_PI_LOG"] = str(self.pi_log_path)
        os.chmod(FAKE_CODEX, 0o755)
        os.chmod(FAKE_PI, 0o755)
        self.port = free_port()
        self.settings = server.Settings(
            host="127.0.0.1",
            port=self.port,
            workspace=root,
            data_dir=self.data_dir.resolve(),
            db_path=self.data_dir.resolve() / "chatroom.sqlite3",
            codex_bin=str(FAKE_CODEX),
            pi_bin=str(FAKE_PI),
            agent_timeout_seconds=60,
            pi_sessions_root=root / "pi-sessions",
        )
        server.initialize_database(self.settings)
        self.httpd = server.ChatroomServer(("127.0.0.1", self.port), self.settings)
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self.thread.start()
        self.readers = []
        status, body, headers = self.call("GET", "/api/session")
        self.assertEqual(status, 200)
        self.cookie = headers["Set-Cookie"].split(";", 1)[0]
        self.csrf = body["csrfToken"]

    def tearDown(self):
        for reader in self.readers:
            reader.close()
        with self.httpd.work_guard:
            rooms = {item.room_id for item in self.httpd.items.values()}
        for room_id in rooms:
            self.httpd.stop_room(room_id)
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    # ---- helpers ----

    def set_script(self, script):
        self.script_path.write_text(json.dumps(script), encoding="utf-8")

    def call(self, method, path, body=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        headers = {"Host": f"127.0.0.1:{self.port}"}
        if hasattr(self, "cookie"):
            headers["Cookie"] = self.cookie
        if method != "GET":
            headers["Origin"] = f"http://127.0.0.1:{self.port}"
            headers["X-CSRF-Token"] = self.csrf
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        connection.request(method, path, body=payload, headers=headers)
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response.status, json.loads(data or b"{}"), response.headers

    def create_room(self, **settings):
        status, body, _ = self.call("POST", "/api/rooms", {"name": "Room", **settings})
        self.assertEqual(status, 201, body)
        return body["room"]["id"]

    def create_agent(self, room_id, name, **settings):
        status, body, _ = self.call(
            "POST", f"/api/rooms/{room_id}/agents", {"name": name, **settings}
        )
        self.assertEqual(status, 201, body)
        return body["agent"]["id"]

    def post(self, room_id, message, expected=202):
        status, body, _ = self.call("POST", f"/api/rooms/{room_id}/messages", {"message": message})
        self.assertEqual(status, expected, body)
        return body

    def messages(self, room_id):
        with sqlite3.connect(self.settings.db_path) as connection:
            connection.row_factory = sqlite3.Row
            return connection.execute(
                "SELECT * FROM messages WHERE room_id = ? ORDER BY id", (room_id,)
            ).fetchall()

    def assistant_messages(self, room_id):
        return [row for row in self.messages(room_id) if row["role"] == "assistant"]

    def wait_idle(self, room_id, timeout=15.0):
        def idle():
            rows = self.assistant_messages(room_id)
            return (
                self.httpd.active_count(room_id) == 0
                and all(row["status"] not in ("queued", "pending") for row in rows)
            )

        wait_for(idle, timeout)

    def log(self):
        lines = self.log_path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line]

    def runs(self, name):
        entries = self.log()
        starts = [entry for entry in entries if entry["event"] == "start" and entry["name"] == name]
        ends = [entry for entry in entries if entry["event"] == "end" and entry["name"] == name]
        return starts, ends

    def reader(self, room_id):
        reader = EventReader(self.port, room_id, self.cookie)
        reader.start()
        self.readers.append(reader)
        wait_for(lambda: reader.of_type("snapshot"))
        return reader



class QueueTestCase(ServerTestCase):

    def test_room_list_reports_live_status(self):
        self.set_script({"alice": {"sleep": 1.5}, "bob": {"exit": 1}})
        room = self.create_room()
        self.create_agent(room, "alice")
        self.create_agent(room, "bob")

        def listed():
            return next(r for r in self.call("GET", "/api/rooms")[1]["rooms"] if r["id"] == room)

        self.assertEqual((listed()["activeCount"], listed()["lastReplyStatus"]), (0, None))
        self.post(room, "@alice one")
        self.post(room, "@alice two")
        wait_for(lambda: self.runs("alice")[0])
        self.assertEqual((listed()["activeCount"], listed()["queuedCount"]), (2, 1))
        self.wait_idle(room)
        self.assertEqual((listed()["activeCount"], listed()["lastReplyStatus"]), (0, "complete"))
        self.post(room, "@bob fail")
        self.wait_idle(room)
        self.assertEqual(listed()["lastReplyStatus"], "error")

    def test_unread_count_and_read_marker(self):
        self.set_script({"alice": {"reply": "hi"}, "bob": {"sleep": 2.0}})
        room = self.create_room()
        self.create_agent(room, "alice")
        self.create_agent(room, "bob")

        def unread():
            return next(r for r in self.call("GET", "/api/rooms")[1]["rooms"] if r["id"] == room)["unreadCount"]

        self.assertEqual(unread(), 0)
        self.post(room, "@alice one")
        self.post(room, "@alice two")
        self.wait_idle(room)
        self.assertEqual(unread(), 2)
        rows = self.assistant_messages(room)
        status, _, _ = self.call("POST", f"/api/rooms/{room}/read", {"messageId": rows[0]["id"]})
        self.assertEqual(status, 200)
        self.assertEqual(unread(), 1)
        # The marker never moves backwards and is capped at the newest message.
        self.call("POST", f"/api/rooms/{room}/read", {"messageId": 0})
        self.assertEqual(unread(), 1)
        self.call("POST", f"/api/rooms/{room}/read", {"messageId": 10**12})
        self.assertEqual(unread(), 0)
        self.post(room, "@alice three")
        self.wait_idle(room)
        self.assertEqual(unread(), 1)
        # Running replies are not unread until they finish.
        self.call("POST", f"/api/rooms/{room}/read", {"messageId": 10**12})
        self.post(room, "@bob slow")
        wait_for(lambda: self.runs("bob")[0])
        self.assertEqual(unread(), 0)
        self.wait_idle(room)
        self.assertEqual(unread(), 1)
        for bad in ({}, {"messageId": "1"}, {"messageId": -1}, {"messageId": 1, "x": 1}):
            self.assertEqual(self.call("POST", f"/api/rooms/{room}/read", bad)[0], 400, bad)

    def test_post_returns_202_with_user_message_only(self):
        self.set_script({"alice": {"reply": "hello", "sleep": 0.3}})
        room = self.create_room()
        self.create_agent(room, "alice")
        body = self.post(room, "@alice hi")
        statuses = [(m["role"], m["status"]) for m in body["messages"]]
        self.assertEqual(statuses, [("user", "complete")])
        self.assertEqual(body["queued"], 1)
        self.wait_idle(room)
        self.assertEqual(self.assistant_messages(room)[0]["content"], "hello")

    def test_same_agent_is_fifo_and_serial(self):
        self.set_script({"alice": {"reply": "done", "sleep": 0.4}})
        room = self.create_room()
        self.create_agent(room, "alice")
        for index in range(3):
            self.post(room, f"@alice task-{index}")
        self.wait_idle(room)
        starts, ends = self.runs("alice")
        self.assertEqual(len(starts), 3)
        order = [next(f"task-{i}" for i in range(3) if f"task-{i}" in s["prompt"]) for s in starts]
        self.assertEqual(order, ["task-0", "task-1", "task-2"])
        for previous_end, next_start in zip(ends, starts[1:]):
            self.assertGreaterEqual(next_start["at"], previous_end["at"])
        self.assertTrue(all(r["status"] == "complete" for r in self.assistant_messages(room)))

    def test_queued_items_have_no_message_until_started(self):
        self.set_script({"alice": {"sleep": 1.0}, "bob": {"sleep": 0.1}})
        room = self.create_room()
        self.create_agent(room, "alice")
        self.create_agent(room, "bob")
        reader = self.reader(room)
        self.post(room, "@alice first")
        self.post(room, "@alice second")
        wait_for(lambda: self.runs("alice")[0])
        self.assertEqual(len(self.assistant_messages(room)), 1)
        self.post(room, "@bob third")
        wait_for(lambda: self.runs("bob")[1])
        self.wait_idle(room)
        rows = self.assistant_messages(room)
        self.assertEqual([r["author_name"] for r in rows], ["alice", "bob", "alice"])
        statuses = {e["message"]["status"] for e in reader.of_type("message")}
        self.assertNotIn("queued", statuses)
        queued_counts = [e.get("queuedCount") for e in reader.of_type("activity")]
        self.assertIn(1, queued_counts)

    def test_different_agents_run_in_parallel(self):
        self.set_script({"alice": {"sleep": 1.0}, "bob": {"sleep": 1.0}})
        room = self.create_room()
        self.create_agent(room, "alice")
        self.create_agent(room, "bob")
        self.post(room, "@alice first")
        self.post(room, "@bob second")
        self.wait_idle(room)
        (alice_start,), (alice_end,) = self.runs("alice")
        (bob_start,), (bob_end,) = self.runs("bob")
        self.assertLess(bob_start["at"], alice_end["at"])
        self.assertLess(alice_start["at"], bob_end["at"])

    def test_relay_enqueues_without_waiting_for_round(self):
        self.set_script(
            {
                "alice": {"reply": "ping @bob", "sleep": 0.1},
                "bob": {"reply": "pong", "sleep": 0.1},
                "carol": {"reply": "slow", "sleep": 2.0},
            }
        )
        room = self.create_room()
        for name in ("alice", "bob", "carol"):
            self.create_agent(room, name)
        self.post(room, "@alice @carol go")
        self.wait_idle(room)
        (bob_start,), _ = self.runs("bob")
        _, (carol_end,) = self.runs("carol")
        self.assertLess(bob_start["at"], carol_end["at"])
        self.assertIn("Message from @alice: ping @bob", bob_start["prompt"])
        rows = {row["author_name"]: row for row in self.assistant_messages(room)}
        self.assertEqual(rows["bob"]["quote_message_id"], rows["alice"]["id"])
        self.assertEqual(rows["bob"]["content"], "pong")

    def test_relay_budget_is_shared_per_user_message(self):
        self.set_script(
            {"alice": {"reply": "to @bob"}, "bob": {"reply": "to @alice"}}
        )
        room = self.create_room(maxAgentChatTurns=3)
        self.create_agent(room, "alice")
        self.create_agent(room, "bob")
        reader = self.reader(room)
        self.post(room, "@alice start")
        self.wait_idle(room)
        self.assertEqual(len(self.assistant_messages(room)), 4)
        wait_for(
            lambda: any("stopped after 3" in e["message"] for e in reader.of_type("notice"))
        )

    def test_zero_budget_disables_relay(self):
        self.set_script({"alice": {"reply": "to @bob"}})
        room = self.create_room(maxAgentChatTurns=0)
        self.create_agent(room, "alice")
        self.create_agent(room, "bob")
        self.post(room, "@alice start")
        self.wait_idle(room)
        self.assertEqual(len(self.assistant_messages(room)), 1)

    def test_stop_room_cancels_running_and_queued(self):
        self.set_script({"alice": {"sleep": 10.0}})
        room = self.create_room()
        self.create_agent(room, "alice")
        self.post(room, "@alice one")
        self.post(room, "@alice two")
        wait_for(lambda: self.runs("alice")[0])
        status, body, _ = self.call("POST", f"/api/rooms/{room}/stop", {})
        self.assertEqual(status, 200)
        self.assertEqual(body["stopping"], 2)
        self.wait_idle(room, timeout=8)
        self.assertEqual([r["status"] for r in self.assistant_messages(room)], ["stopped"])
        self.assertEqual(len(self.runs("alice")[0]), 1)
        # The room keeps working after a stop.
        self.set_script({"alice": {"reply": "back"}})
        self.post(room, "@alice three")
        self.wait_idle(room)
        self.assertEqual(self.assistant_messages(room)[-1]["content"], "back")

    def test_queue_capacity_rejects_user_message(self):
        original = server.MAX_AGENT_QUEUE_ITEMS
        server.MAX_AGENT_QUEUE_ITEMS = 2
        self.addCleanup(setattr, server, "MAX_AGENT_QUEUE_ITEMS", original)
        self.set_script({"alice": {"sleep": 3.0}})
        room = self.create_room()
        self.create_agent(room, "alice")
        self.post(room, "@alice one")
        wait_for(lambda: self.runs("alice")[0])
        self.post(room, "@alice two")
        self.post(room, "@alice three")
        self.post(room, "@alice four", expected=429)
        self.assertEqual(len(self.assistant_messages(room)), 1)

    def test_delete_agent_clears_its_queue(self):
        self.set_script({"alice": {"sleep": 10.0}})
        room = self.create_room()
        agent = self.create_agent(room, "alice")
        self.post(room, "@alice one")
        self.post(room, "@alice two")
        wait_for(lambda: self.runs("alice")[0])
        status, _, _ = self.call("DELETE", f"/api/agents/{agent}")
        self.assertEqual(status, 200)
        self.wait_idle(room, timeout=8)
        self.assertEqual([r["status"] for r in self.assistant_messages(room)], ["stopped"])
        self.assertEqual(len(self.runs("alice")[0]), 1)

    def test_room_events_stream_snapshot_deltas_and_status(self):
        self.set_script({"alice": {"reply": "abcdef", "pieces": 3, "sleep": 0.3}})
        room = self.create_room()
        self.create_agent(room, "alice")
        reader = self.reader(room)
        self.post(room, "@alice hi")
        self.wait_idle(room)
        assistant_id = self.assistant_messages(room)[0]["id"]

        def statuses():
            return [
                e["message"]["status"]
                for e in reader.of_type("message")
                if e["message"]["id"] == assistant_id
            ]

        wait_for(lambda: statuses() and statuses()[-1] == "complete")
        self.assertEqual(statuses(), ["pending", "complete"])
        deltas = [e for e in reader.of_type("delta") if e["id"] == assistant_id]
        text = ""
        for delta in deltas:
            self.assertEqual(delta["offset"], len(text))
            text += delta["text"]
        self.assertEqual(text, "abcdef")
        wait_for(lambda: reader.of_type("activity") and reader.of_type("activity")[-1]["activeCount"] == 0)

    def test_snapshot_includes_live_reply_content(self):
        self.set_script({"alice": {"reply": "x" * 40, "pieces": 4, "sleep": 2.0}})
        room = self.create_room()
        self.create_agent(room, "alice")
        self.post(room, "@alice hi")
        wait_for(
            lambda: self.assistant_messages(room)
            and self.httpd.live_reply_text(self.assistant_messages(room)[0]["id"])
        )
        reader = self.reader(room)
        snapshot = reader.of_type("snapshot")[0]
        pending = [m for m in snapshot["messages"] if m["status"] == "pending"]
        self.assertEqual(len(pending), 1)
        self.assertTrue(pending[0]["content"].startswith("x"))
        self.assertEqual(snapshot["activeCount"], 1)

    def test_failed_reply_marks_error(self):
        self.set_script({"alice": {"exit": 1}})
        room = self.create_room()
        self.create_agent(room, "alice")
        self.post(room, "@alice hi")
        self.wait_idle(room)
        self.assertEqual(self.assistant_messages(room)[0]["status"], "error")


class RoomNameTestCase(ServerTestCase):
    def test_room_names_are_unique_case_insensitively(self):
        first = self.create_room()
        status, body, _ = self.call("POST", "/api/rooms", {"name": "room"})
        self.assertEqual((status, body["error"]), (409, server.ROOM_NAME_TAKEN))
        second = self.call("POST", "/api/rooms", {"name": "Other"})[1]["room"]["id"]
        status, _, _ = self.call("PATCH", f"/api/rooms/{second}", {"name": "ROOM"})
        self.assertEqual(status, 409)
        # Renaming a room to its own name (any case) is allowed.
        status, body, _ = self.call("PATCH", f"/api/rooms/{first}", {"name": "ROOM"})
        self.assertEqual((status, body["name"]), (200, "ROOM"))

    def test_unique_index_backs_up_the_check(self):
        self.create_room()
        with sqlite3.connect(self.settings.db_path) as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO chatrooms (id, name, created_at, updated_at) "
                    "VALUES ('x', 'ROOM', 1, 1)"
                )

    def test_dot_names_are_rejected(self):
        for name in (".", ".."):
            status, _, _ = self.call("POST", "/api/rooms", {"name": name})
            self.assertEqual(status, 400)

    def test_room_page_path_serves_app(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        connection.request(
            "GET", "/rooms/my%20room%2Fa", headers={"Host": f"127.0.0.1:{self.port}"}
        )
        response = connection.getresponse()
        body = response.read()
        connection.close()
        self.assertEqual(response.status, 200)
        self.assertIn(b"/static/app.js", body)

    def test_vendor_libraries_are_served(self):
        for path, marker in (
            ("/static/vendor/marked.umd.js", b"marked v18.1.1"),
            ("/static/vendor/purify.min.js", b"DOMPurify 3.4.17"),
            ("/static/vendor/README.md", None),
        ):
            connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            connection.request("GET", path, headers={"Host": f"127.0.0.1:{self.port}"})
            response = connection.getresponse()
            body = response.read()
            connection.close()
            if marker is None:
                self.assertEqual(response.status, 404)
            else:
                self.assertEqual(response.status, 200, path)
                self.assertIn(marker, body[:400])

    def test_existing_duplicates_are_renamed_on_startup(self):
        with sqlite3.connect(self.settings.db_path) as connection:
            connection.execute("DROP INDEX chatrooms_name_unique")
            for room_id, name, created in (("a", "Dup", 1), ("b", "dup", 2), ("c", "Dup (2)", 3)):
                connection.execute(
                    "INSERT INTO chatrooms (id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
                    (room_id, name, created, created),
                )
        server.initialize_database(self.settings)
        with sqlite3.connect(self.settings.db_path) as connection:
            names = dict(connection.execute("SELECT id, name FROM chatrooms").fetchall())
        self.assertEqual(names["a"], "Dup")
        self.assertEqual(names["c"], "Dup (2)")
        self.assertEqual(names["b"], "dup (3)")


class InstructionsTestCase(ServerTestCase):
    RULE = 'Line one with "quotes" and \\ backslash\nline two: naïve café Ωμέγα 😀\ttab'

    def pi_runs(self):
        lines = self.pi_log_path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line]

    def agent_info(self, room_id, agent_id):
        _, body, _ = self.call("GET", f"/api/rooms/{room_id}")
        return next(agent for agent in body["agents"] if agent["id"] == agent_id)

    def test_codex_receives_developer_instructions_every_turn(self):
        room = self.create_room()
        self.create_agent(room, "alice", instructions=self.RULE)
        self.post(room, "@alice one")
        self.wait_idle(room)
        self.post(room, "@alice two")
        self.wait_idle(room)
        starts, _ = self.runs("alice")
        self.assertEqual(len(starts), 2)
        for start in starts:
            argv = start["argv"]
            value = argv[argv.index("--config", argv.index("exec")) + 1:]
            configs = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--config"]
            dev = [c for c in configs if c.startswith("developer_instructions=")]
            self.assertEqual(len(dev), 1, value)
            parsed = developer_instructions(dev[0])
            self.assertEqual(parsed, self.RULE)
            self.assertNotIn(self.RULE, start["prompt"])
        self.assertIn("resume", starts[1]["argv"])

    def test_codex_without_instructions_passes_no_config(self):
        room = self.create_room()
        self.create_agent(room, "alice")
        self.post(room, "@alice hi")
        self.wait_idle(room)
        (start,), _ = self.runs("alice")
        self.assertFalse(any(a.startswith("developer_instructions=") for a in start["argv"]))

    def test_codex_instructions_cannot_be_changed(self):
        room = self.create_room()
        agent = self.create_agent(room, "alice", instructions="old")
        status, body, _ = self.call("PATCH", f"/api/agents/{agent}", {"instructions": "new"})
        self.assertEqual(status, 400, body)
        self.assertEqual(self.agent_info(room, agent)["instructions"], "old")
        # Resending the unchanged value with other edits is fine.
        status, _, _ = self.call(
            "PATCH", f"/api/agents/{agent}", {"instructions": "old", "model": "model-x"}
        )
        self.assertEqual(status, 200)

    def test_pi_instructions_are_appended_and_editable(self):
        room = self.create_room()
        agent = self.create_agent(
            room, "pia", runtime="pi", model="provider/model-x", instructions=self.RULE
        )
        self.post(room, "@pia one")
        self.wait_idle(room)
        status, body, _ = self.call("PATCH", f"/api/agents/{agent}", {"instructions": "v2 rules"})
        self.assertEqual((status, body["instructions"]), (200, "v2 rules"))
        self.post(room, "@pia two")
        self.wait_idle(room)
        first, second = self.pi_runs()
        self.assertEqual(first["appended"], self.RULE)
        self.assertEqual(second["appended"], "v2 rules")
        self.assertNotIn("--system-prompt", first["argv"])
        self.assertTrue(first["prompt"].startswith("You are @pia in this chatroom."))
        self.assertIn("User's new prompt:\none", first["prompt"])
        # Session continues after the edit.
        self.assertEqual(
            first["argv"][first["argv"].index("--session-id") + 1],
            second["argv"][second["argv"].index("--session-id") + 1],
        )

    def test_pi_without_instructions_has_no_append_flag(self):
        room = self.create_room()
        self.create_agent(room, "pia", runtime="pi", model="provider/model-x")
        self.post(room, "@pia hi")
        self.wait_idle(room)
        (run,) = self.pi_runs()
        self.assertNotIn("--append-system-prompt", run["argv"])

    def test_runtime_switch_allows_new_instructions(self):
        room = self.create_room()
        agent = self.create_agent(room, "alice", instructions="codex rules")
        status, body, _ = self.call(
            "PATCH",
            f"/api/agents/{agent}",
            {"runtime": "pi", "model": "provider/model-x", "instructions": "pi rules"},
        )
        self.assertEqual((status, body["instructions"]), (200, "pi rules"))

    def test_empty_model_uses_cli_default(self):
        room = self.create_room()
        agent = self.create_agent(room, "alice")
        self.assertEqual(self.agent_info(room, agent)["model"], "")
        self.create_agent(room, "pia", runtime="pi")
        self.post(room, "@alice @pia hi")
        self.wait_idle(room)
        (start,), _ = self.runs("alice")
        self.assertNotIn("--model", start["argv"])
        (pi_run,) = self.pi_runs()
        self.assertNotIn("--model", pi_run["argv"])
        status, _, _ = self.call("PATCH", f"/api/agents/{agent}", {"model": "  model-x  "})
        self.assertEqual(status, 200)
        self.assertEqual(self.agent_info(room, agent)["model"], "model-x")
        self.post(room, "@alice again")
        self.wait_idle(room)
        starts, _ = self.runs("alice")
        argv = starts[-1]["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], "model-x")

    def test_validation(self):
        room = self.create_room()
        long_text = "x" * (server.MAX_AGENT_INSTRUCTIONS_CHARS + 1)
        for value in (long_text, "bad\x07bell", 123):
            status, _, _ = self.call(
                "POST", f"/api/rooms/{room}/agents", {"name": "a", "instructions": value}
            )
            self.assertEqual(status, 400, value if isinstance(value, int) else value[:10])
        agent = self.create_agent(room, "b", instructions="  trimmed\r\nok  ")
        self.assertEqual(self.agent_info(room, agent)["instructions"], "trimmed\nok")


class TemplateTestCase(ServerTestCase):
    def template(self):
        status, body, _ = self.call("GET", "/api/room-templates")
        self.assertEqual(status, 200)
        (template,) = [t for t in body["templates"] if t["id"] == "orchestrator-2-workers"]
        return template

    def create_from_template(self, name="Team", edit=None, **room):
        template = self.template()
        agents = [dict(agent) for agent in template["agents"]]
        if edit:
            edit(agents)
        status, body, _ = self.call(
            "POST", "/api/rooms",
            {"name": name, "template": template["id"], "agents": agents,
             "maxAgentFanout": template["maxAgentFanout"],
             "maxAgentChatTurns": template["maxAgentChatTurns"], **room},
        )
        return status, body

    def test_template_returns_full_agent_defaults(self):
        agents = self.template()["agents"]
        self.assertEqual([a["name"] for a in agents], ["orchestrator", "worker-1", "worker-2"])
        for agent in agents:
            self.assertEqual(
                set(agent),
                {"name", "runtime", "model", "reasoningEffort", "sandbox", "askForApproval", "instructions"},
            )
        self.assertEqual(agents[0]["reasoningEffort"], "high")
        self.assertIn("orchestrator of this chatroom", agents[0]["instructions"])

    def test_create_room_with_template_defaults(self):
        status, body = self.create_from_template()
        self.assertEqual(status, 201, body)
        self.assertEqual(body["room"]["maxAgentChatTurns"], 20)
        _, detail, _ = self.call("GET", f"/api/rooms/{body['room']['id']}")
        agents = detail["agents"]
        self.assertEqual([a["name"] for a in agents], ["orchestrator", "worker-1", "worker-2"])
        self.assertEqual(agents[0]["reasoningEffort"], "high")
        self.assertIn("@orchestrator", agents[1]["instructions"])

    def test_every_setting_is_editable(self):
        def edit(agents):
            agents[0].update(name="lead", instructions="Lead the team.", sandbox="workspace-write")
            agents[1].update(runtime="pi", model="provider/other", reasoningEffort="off")
            agents.pop()
            agents.append({"name": "reviewer", "askForApproval": "on-request"})

        status, body = self.create_from_template(edit=edit, maxAgentChatTurns=6, maxAgentFanout=2)
        self.assertEqual(status, 201, body)
        self.assertEqual((body["room"]["maxAgentChatTurns"], body["room"]["maxAgentFanout"]), (6, 2))
        _, detail, _ = self.call("GET", f"/api/rooms/{body['room']['id']}")
        agents = {a["name"]: a for a in detail["agents"]}
        self.assertEqual(set(agents), {"lead", "worker-1", "reviewer"})
        self.assertEqual(agents["lead"]["instructions"], "Lead the team.")
        self.assertEqual(agents["lead"]["sandbox"], "workspace-write")
        self.assertEqual(
            (agents["worker-1"]["runtime"], agents["worker-1"]["model"], agents["worker-1"]["reasoningEffort"]),
            ("pi", "provider/other", "off"),
        )
        self.assertEqual(agents["reviewer"]["askForApproval"], "on-request")
        self.assertEqual(agents["reviewer"]["instructions"], "")

    def test_empty_room_can_also_start_with_agents(self):
        status, body, _ = self.call("POST", "/api/rooms", {"name": "Solo", "agents": [{"name": "a"}]})
        self.assertEqual(status, 201, body)
        _, detail, _ = self.call("GET", f"/api/rooms/{body['room']['id']}")
        self.assertEqual([a["name"] for a in detail["agents"]], ["a"])

    def test_invalid_agents_leave_nothing_behind(self):
        cases = [
            (lambda a: a.__setitem__(1, {**a[1], "name": "ORCHESTRATOR"}), 409),
            (lambda a: a.__setitem__(0, {**a[0], "reasoningEffort": "off"}), 400),
            (lambda a: a.__setitem__(0, {**a[0], "bogus": 1}), 400),
            (lambda a: a.__setitem__(2, {**a[2], "name": "bad@name"}), 400),
        ]
        for edit, expected in cases:
            status, body = self.create_from_template(edit=edit)
            self.assertEqual(status, expected, body)
            self.assertTrue(body["error"].startswith("Agent "), body)
        status, _, _ = self.call("POST", "/api/rooms", {"name": "X", "template": "nope"})
        self.assertEqual(status, 400)
        status, _, _ = self.call(
            "POST", "/api/rooms", {"name": "X", "agents": [{"name": f"a{i}"} for i in range(17)]}
        )
        self.assertEqual(status, 400)
        self.create_room()
        status, _ = self.create_from_template(name="ROOM")
        self.assertEqual(status, 409)
        with sqlite3.connect(self.settings.db_path) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM chatrooms").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT count(*) FROM agents").fetchone()[0], 0)

    def test_coder_tester_reviewer_defaults(self):
        status, body, _ = self.call("GET", "/api/room-templates")
        (template,) = [t for t in body["templates"] if t["id"] == "coder-tester-reviewer"]
        agents = {a["name"]: a for a in template["agents"]}
        self.assertEqual(list(agents), ["coder", "tester", "reviewer"])
        self.assertEqual(agents["coder"]["sandbox"], "workspace-write")
        self.assertEqual(agents["tester"]["sandbox"], "workspace-write")
        self.assertEqual(agents["reviewer"]["sandbox"], "read-only")
        self.assertEqual(agents["reviewer"]["reasoningEffort"], "high")
        for agent in agents.values():
            self.assertLessEqual(len(agent["instructions"]), server.MAX_AGENT_INSTRUCTIONS_CHARS)
            self.assertIn("spawn_agent", agent["instructions"])

    def test_coder_tester_reviewer_flow_loops_back_on_findings(self):
        self.set_script(
            {
                "coder": {"replies": ["Implemented X. @tester please verify.", "Fixed finding 1. @tester recheck."]},
                "tester": {"replies": ["All tests pass. @reviewer please review.", "Still green. @reviewer again."]},
                "reviewer": {"replies": ["1. blocking: missing null check. @coder", "No blocking findings. Done."]},
            }
        )
        _, body, _ = self.call("GET", "/api/room-templates")
        (template,) = [t for t in body["templates"] if t["id"] == "coder-tester-reviewer"]
        status, body, _ = self.call(
            "POST", "/api/rooms",
            {"name": "Pipeline", "template": template["id"], "agents": template["agents"],
             "maxAgentFanout": 2, "maxAgentChatTurns": 30},
        )
        self.assertEqual(status, 201, body)
        room = body["room"]["id"]
        self.post(room, "@coder add X")
        self.wait_idle(room)
        rows = self.assistant_messages(room)
        self.assertEqual(
            [r["author_name"] for r in rows],
            ["coder", "tester", "reviewer", "coder", "tester", "reviewer"],
        )
        self.assertEqual(rows[-1]["content"], "No blocking findings. Done.")
        (coder_start, _), _ = self.runs("coder")
        argv = coder_start["argv"]
        self.assertEqual(argv[argv.index("--sandbox") + 1], "workspace-write")

    def test_orchestrator_flow_dispatches_and_collects(self):
        self.set_script(
            {
                "orchestrator": {
                    "replies": ["Plan: @worker-1 do A. @worker-2 do B.", "Waiting for the other report.", "Final: A and B are done."]
                },
                "worker-1": {"reply": "A done @orchestrator", "sleep": 0.5},
                "worker-2": {"reply": "B done @orchestrator", "sleep": 0.5},
            }
        )
        status, body = self.create_from_template(name="Flow")
        self.assertEqual(status, 201, body)
        room = body["room"]["id"]
        self.post(room, "@orchestrator build it")
        self.wait_idle(room)
        rows = self.assistant_messages(room)
        # 1 dispatch + 2 parallel workers + 2 orchestrator turns (one per report).
        names = [r["author_name"] for r in rows]
        self.assertEqual(names.count("worker-1"), 1)
        self.assertEqual(names.count("worker-2"), 1)
        (w1_start,), (w1_end,) = self.runs("worker-1")
        (w2_start,), (w2_end,) = self.runs("worker-2")
        self.assertLess(w2_start["at"], w1_end["at"])
        self.assertLess(w1_start["at"], w2_end["at"])
        orch_starts, _ = self.runs("orchestrator")
        self.assertEqual(len(orch_starts), 3)
        self.assertEqual(rows[-1]["content"], "Final: A and B are done.")
        self.assertIn("Message from @worker-", orch_starts[1]["prompt"])
        argv = orch_starts[0]["argv"]
        configs = [argv[i + 1] for i, a in enumerate(argv) if a == "--config"]
        dev = [c for c in configs if c.startswith("developer_instructions=")]
        self.assertIn("orchestrator of this chatroom", developer_instructions(dev[0]))


class ActivityTestCase(ServerTestCase):
    def set_pi_script(self, script):
        path = Path(self.tmp.name) / "pi_script.json"
        path.write_text(json.dumps(script), encoding="utf-8")
        os.environ["FAKE_PI_SCRIPT"] = str(path)
        self.addCleanup(os.environ.pop, "FAKE_PI_SCRIPT", None)

    def progress_labels(self, reader):
        return [(e["kind"], e["label"]) for e in reader.of_type("progress")]

    def test_codex_tool_activity_is_streamed(self):
        self.set_script(
            {
                "alice": {
                    "events": [
                        {"type": "turn.started"},
                        {"type": "item.started", "item": {"id": "r1", "type": "reasoning"}},
                        {"type": "item.started", "item": {"id": "c1", "type": "command_execution", "command": "ls -la"}},
                        {"type": "item.completed", "item": {"id": "c1", "type": "command_execution"}},
                    ],
                    "event_sleep": 0.05,
                    "reply": "done",
                }
            }
        )
        room = self.create_room()
        self.create_agent(room, "alice")
        reader = self.reader(room)
        self.post(room, "@alice go")
        self.wait_idle(room)
        wait_for(lambda: ("writing", "Writing") in self.progress_labels(reader))
        labels = self.progress_labels(reader)
        self.assertIn(("thinking", "Thinking"), labels)
        self.assertIn(("tool", "Running: ls -la"), labels)
        event = reader.of_type("progress")[0]
        self.assertTrue({"id", "kind", "label", "at", "startedAt"} <= set(event))

    def test_pi_retry_and_error_reach_ui_and_failure_text(self):
        self.set_pi_script(
            {
                "events": [
                    {"type": "tool_execution_start", "toolName": "bash", "args": {"command": "cat big.json"}},
                    {"type": "tool_execution_end", "toolName": "bash"},
                    {"type": "auto_retry_start", "attempt": 1, "maxAttempts": 3, "errorMessage": "terminated"},
                ],
                "fail": "terminated",
            }
        )
        room = self.create_room()
        self.create_agent(room, "pia", runtime="pi")
        reader = self.reader(room)
        self.post(room, "@pia go")
        self.wait_idle(room)
        labels = self.progress_labels(reader)
        self.assertIn(("tool", "Running bash: cat big.json"), labels)
        self.assertIn(("retry", "Retrying (1/3) after: terminated"), labels)
        self.assertIn(("error", "Model error: terminated"), labels)
        row = self.assistant_messages(room)[0]
        self.assertEqual(row["status"], "error")
        self.assertIn("Last error: Model error: terminated", row["content"])
        notices = [e["message"] for e in reader.of_type("notice")]
        self.assertTrue(any("Last error: Model error: terminated" in n for n in notices))

    def test_snapshot_carries_current_activity(self):
        self.set_script(
            {"alice": {"events": [{"type": "item.started", "item": {"id": "c1", "type": "command_execution", "command": "sleep 5"}}],
                       "reply": "x" * 40, "pieces": 4, "sleep": 2.0}}
        )
        room = self.create_room()
        self.create_agent(room, "alice")
        self.post(room, "@alice go")
        wait_for(lambda: self.assistant_messages(room))
        wait_for(lambda: self.httpd.live_reply_text(self.assistant_messages(room)[0]["id"]))
        reader = self.reader(room)
        pending = [m for m in reader.of_type("snapshot")[0]["messages"] if m["status"] == "pending"]
        self.assertEqual(len(pending), 1)
        self.assertIn(pending[0]["activity"]["kind"], {"tool", "writing"})


class SessionIdTestCase(ServerTestCase):
    SID = "01a1626d-ba4e-7a70-a0b6-7c41735d2dad"

    def detail(self, room):
        return {a["name"]: a for a in self.call("GET", f"/api/rooms/{room}")[1]["agents"]}

    def pi_runs(self):
        lines = self.pi_log_path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line]

    def test_codex_session_id_crud_and_resume(self):
        room = self.create_room()
        agent = self.create_agent(room, "alice", sessionId=self.SID.upper())
        self.assertEqual(self.detail(room)["alice"]["sessionId"], self.SID)
        self.post(room, "@alice hi")
        self.wait_idle(room)
        (start,), _ = self.runs("alice")
        self.assertEqual(start["argv"][-3:], ["resume", self.SID, "-"])
        self.assertIn("--skip-git-repo-check", start["argv"])
        other = "11111111-1111-4111-8111-111111111111"
        status, body, _ = self.call("PATCH", f"/api/agents/{agent}", {"sessionId": other})
        self.assertEqual((status, body["sessionId"]), (200, other))
        status, body, _ = self.call("PATCH", f"/api/agents/{agent}", {"sessionId": ""})
        self.assertEqual((status, body["sessionId"]), (200, None))

    def test_pi_session_id_found_in_pis_own_store(self):
        pi_dir = Path(self.tmp.name) / "pi-sessions" / "--Users-me-proj--"
        pi_dir.mkdir(parents=True)
        (pi_dir / f"2026-07-13T08-34-53-615Z_{self.SID}.jsonl").write_text("{}\n")
        room = self.create_room()
        self.create_agent(room, "pia", runtime="pi", sessionId=self.SID)
        self.post(room, "@pia hi")
        self.wait_idle(room)
        (run,) = self.pi_runs()
        argv = run["argv"]
        self.assertEqual(argv[argv.index("--session-dir") + 1], str(pi_dir))
        self.assertEqual(argv[argv.index("--session-id") + 1], self.SID)

    def test_session_id_validation_and_uniqueness(self):
        room = self.create_room()
        status, body, _ = self.call("POST", f"/api/rooms/{room}/agents", {"name": "a", "sessionId": "nope"})
        self.assertEqual(status, 400)
        self.create_agent(room, "alice", sessionId=self.SID)
        status, body, _ = self.call("POST", f"/api/rooms/{room}/agents", {"name": "bob", "sessionId": self.SID})
        self.assertEqual((status, body["error"]), (409, server.SESSION_TAKEN))

    def test_session_files_are_never_deleted(self):
        room = self.create_room()
        codex = self.create_agent(room, "alice")
        pi = self.create_agent(room, "pia", runtime="pi")
        self.post(room, "@alice @pia hi")
        self.wait_idle(room)
        pi_dir = self.data_dir / "pi_sessions" / pi
        self.assertTrue(pi_dir.is_dir())
        self.call("PATCH", f"/api/agents/{codex}", {"runtime": "pi"})
        self.call("DELETE", f"/api/agents/{pi}")
        self.call("DELETE", f"/api/rooms/{room}")
        self.assertTrue(pi_dir.is_dir())
        self.assertFalse(any(e["argv"][:1] == ["delete"] for e in self.log() if e["event"] == "start"))


class MigrationTestCase(unittest.TestCase):
    def test_read_marker_backfill_marks_history_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp).resolve()
            settings = server.Settings(
                host="127.0.0.1", port=1, workspace=data, data_dir=data,
                db_path=data / "chatroom.sqlite3", codex_bin="/usr/bin/true", pi_bin=None,
                agent_timeout_seconds=60,
            )
            server.initialize_database(settings)
            with sqlite3.connect(settings.db_path) as connection:
                connection.execute("INSERT INTO chatrooms (id, name, created_at, updated_at) VALUES ('r', 'R', 1, 1)")
                connection.execute(
                    "INSERT INTO messages (room_id, role, author_name, content, status, created_at) "
                    "VALUES ('r', 'assistant', 'a', 'x', 'complete', 1)"
                )
                connection.execute("ALTER TABLE chatrooms DROP COLUMN last_read_message_id")
            server.initialize_database(settings)
            with sqlite3.connect(settings.db_path) as connection:
                marker = connection.execute("SELECT last_read_message_id FROM chatrooms").fetchone()[0]
            self.assertEqual(marker, 1)

    def test_agent_effort_constraint_gains_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "chatroom.sqlite3"
            connection = sqlite3.connect(db_path)
            connection.executescript(
                """
                CREATE TABLE chatrooms (id TEXT PRIMARY KEY);
                INSERT INTO chatrooms VALUES ('r');
                CREATE TABLE agents (
                    id TEXT PRIMARY KEY,
                    room_id TEXT NOT NULL REFERENCES chatrooms(id) ON DELETE CASCADE,
                    name TEXT NOT NULL, codex_thread_id TEXT UNIQUE,
                    created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
                    model TEXT NOT NULL DEFAULT 'm' CHECK (length(model) BETWEEN 1 AND 100),
                    runtime TEXT NOT NULL DEFAULT 'codex',
                    reasoning_effort TEXT NOT NULL DEFAULT 'medium' CHECK (reasoning_effort IN ('low', 'medium')),
                    pi_session_id TEXT, sandbox TEXT NOT NULL DEFAULT 'read-only',
                    ask_for_approval TEXT NOT NULL DEFAULT 'never', instructions TEXT NOT NULL DEFAULT '');
                INSERT INTO agents (id, room_id, name, codex_thread_id, created_at, updated_at)
                    VALUES ('a', 'r', 'alice', 't1', 1, 2);
                """
            )
            connection.commit()
            server.migrate_agent_table_constraints(connection)
            connection.execute("UPDATE agents SET reasoning_effort = 'off', model = ''")
            row = connection.execute("SELECT name, codex_thread_id, reasoning_effort FROM agents").fetchone()
            connection.close()
            self.assertEqual(row, ("alice", "t1", "off"))

    def test_old_status_constraint_gains_queued(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "chatroom.sqlite3"
            with sqlite3.connect(db_path) as connection:
                connection.executescript(
                    """
                    CREATE TABLE agents (id TEXT PRIMARY KEY);
                    CREATE TABLE chatrooms (id TEXT PRIMARY KEY, name TEXT NOT NULL,
                        created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
                        max_agent_fanout INTEGER NOT NULL DEFAULT 4,
                        max_agent_chat_turns INTEGER NOT NULL DEFAULT 8);
                    CREATE TABLE messages (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        room_id TEXT NOT NULL REFERENCES chatrooms(id) ON DELETE CASCADE,
                        agent_id TEXT,
                        quote_message_id INTEGER REFERENCES messages(id) ON DELETE SET NULL,
                        role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
                        author_name TEXT NOT NULL,
                        content TEXT NOT NULL,
                        status TEXT NOT NULL CHECK (
                            status IN ('complete', 'pending', 'error', 'stopped')),
                        created_at INTEGER NOT NULL);
                    INSERT INTO chatrooms VALUES ('r', 'Room', 1, 1, 4, 8);
                    INSERT INTO messages (room_id, role, author_name, content, status, created_at)
                        VALUES ('r', 'user', 'You', 'hi', 'complete', 1);
                    """
                )
            connection = sqlite3.connect(db_path)
            server.migrate_message_status_constraint(connection)
            connection.execute(
                "INSERT INTO messages (room_id, role, author_name, content, status, created_at) "
                "VALUES ('r', 'assistant', 'a', '', 'queued', 2)"
            )
            connection.commit()
            rows = connection.execute("SELECT content, status FROM messages ORDER BY id").fetchall()
            connection.close()
            self.assertEqual(rows, [("hi", "complete"), ("", "queued")])


if __name__ == "__main__":
    unittest.main()
