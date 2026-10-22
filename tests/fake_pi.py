#!/usr/bin/env python3
"""Fake `pi --mode json` used by the test suite.

Logs argv and the --append-system-prompt value to FAKE_PI_LOG.
"""
import json
import os
import sys


def option(name):
    args = sys.argv[1:]
    return args[args.index(name) + 1] if name in args else None


def main() -> int:
    prompt = sys.stdin.read()
    appended = option("--append-system-prompt")
    with open(os.environ["FAKE_PI_LOG"], "a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "argv": sys.argv[1:],
                    "appended": appended,
                    "prompt": prompt,
                }
            )
            + "\n"
        )

    def emit(event):
        sys.stdout.write(json.dumps(event) + "\n")
        sys.stdout.flush()

    script = {}
    if os.environ.get("FAKE_PI_SCRIPT"):
        with open(os.environ["FAKE_PI_SCRIPT"], encoding="utf-8") as handle:
            script = json.load(handle)
    reply = script.get("reply", "pi reply")
    emit({"type": "session", "id": option("--session-id")})
    for extra in script.get("events", []):
        emit(extra)
    if script.get("fail"):
        emit({"type": "message_start", "message": {"role": "assistant"}})
        emit({"type": "message_end", "message": {"role": "assistant", "content": "", "stopReason": "error", "errorMessage": script["fail"]}})
        emit({"type": "agent_settled"})
        return 1
    emit({"type": "message_start", "message": {"role": "assistant"}})
    emit({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": reply}})
    emit({"type": "message_end", "message": {"role": "assistant", "content": reply}})
    emit({"type": "agent_settled"})
    return 0


if __name__ == "__main__":
    sys.exit(main())
