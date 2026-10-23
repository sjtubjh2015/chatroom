#!/usr/bin/env python3
"""Fake `codex exec --json` used by the test suite.

Behaviour per agent comes from the JSON file in FAKE_CODEX_SCRIPT:
{"alice": {"reply": "hi @bob", "sleep": 0.5}}
Each run appends one JSON line to FAKE_CODEX_LOG.
"""
import json
import os
import re
import sys
import time
import uuid


def main() -> int:
    prompt = sys.stdin.read()
    match = re.search(r"You are @(.+?) in this chatroom\.", prompt)
    name = match.group(1) if match else "?"
    with open(os.environ["FAKE_CODEX_SCRIPT"], encoding="utf-8") as handle:
        script = json.load(handle).get(name, {})
    started = time.time()
    log_path = os.environ["FAKE_CODEX_LOG"]
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {"event": "start", "name": name, "at": started, "prompt": prompt, "argv": sys.argv[1:]}
            )
            + "\n"
        )

    def emit(event: dict) -> None:
        sys.stdout.write(json.dumps(event) + "\n")
        sys.stdout.flush()

    args = sys.argv[1:]
    # Like the real CLI, resume reports the resumed thread's own ID.
    thread_id = args[args.index("resume") + 1] if "resume" in args else str(uuid.uuid4())
    emit({"type": "thread.started", "thread_id": thread_id})
    for extra in script.get("events", []):
        emit(extra)
        time.sleep(float(script.get("event_sleep", 0.0)))
    emit({"type": "item.started", "item": {"id": "m1", "type": "agent_message"}})
    reply = script.get("reply", f"reply from {name}")
    if "replies" in script:
        # Pick the reply by how many times this agent has already started.
        with open(log_path, encoding="utf-8") as handle:
            runs = sum(1 for line in handle if '"event": "start"' in line and f'"name": {json.dumps(name)}' in line)
        replies = script["replies"]
        reply = replies[min(runs - 1, len(replies) - 1)]
    pieces = script.get("pieces", 2)
    delay = float(script.get("sleep", 0.0))
    step = max(1, len(reply) // pieces)
    chunks = [reply[i : i + step] for i in range(0, len(reply), step)]
    for chunk in chunks:
        time.sleep(delay / len(chunks))
        emit({"type": "item.delta", "item_id": "m1", "delta": chunk})
    emit({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": reply}})
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"event": "end", "name": name, "at": time.time()}) + "\n")
    return int(script.get("exit", 0))


if __name__ == "__main__":
    sys.exit(main())
