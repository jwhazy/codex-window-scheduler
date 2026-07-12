#!/usr/bin/env python3
"""Keep Codex window starts aligned to the account's actual five-hour reset."""

from __future__ import annotations

import argparse
import json
import os
import select
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MODEL = "gpt-5.4-mini"
POLL_SECONDS = 300
WINDOW_SECONDS = 5 * 60 * 60
RESET_GUARD_SECONDS = 20
CODEX = Path(os.environ.get("CODEX_BIN", Path.home() / ".local/bin/codex"))
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "codex-window"
STATE_FILE = STATE_DIR / "daemon-state.json"
EVENTS_FILE = STATE_DIR / "daemon-events.jsonl"
HEARTBEAT_FILE = STATE_DIR / "window-heartbeats.log"


def utc(epoch: int | None) -> str | None:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat() if epoch else None


def load_state() -> dict[str, Any]:
    try:
        return json.loads(STATE_FILE.read_text())
    except FileNotFoundError:
        return {}


def save_state(state: dict[str, Any]) -> None:
    STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = STATE_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, sort_keys=True) + "\n")
    temporary.replace(STATE_FILE)
    STATE_FILE.chmod(0o600)


def event(kind: str, **fields: Any) -> None:
    STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload = {"at": int(time.time()), "kind": kind, **fields}
    with EVENTS_FILE.open("a") as stream:
        stream.write(json.dumps(payload, sort_keys=True) + "\n")
    EVENTS_FILE.chmod(0o600)
    print(json.dumps(payload, sort_keys=True), flush=True)


def receive(process: subprocess.Popen[str], request_id: int) -> dict[str, Any]:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        ready, _, _ = select.select([process.stdout], [], [], 0.5)
        if not ready:
            continue
        line = process.stdout.readline()
        if not line:
            raise RuntimeError("Codex app-server closed before responding")
        message = json.loads(line)
        if message.get("id") == request_id:
            if "error" in message:
                raise RuntimeError(str(message["error"]))
            return message["result"]
    raise TimeoutError(f"Codex app-server timed out on request {request_id}")


def read_limits() -> dict[str, Any]:
    """Use the same read-only account endpoint the interactive /usage UI uses."""
    if not CODEX.is_file():
        raise FileNotFoundError(f"Codex CLI not found at {CODEX}")
    process = subprocess.Popen(
        [str(CODEX), "app-server", "--listen", "stdio://"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        bufsize=1,
    )
    assert process.stdin is not None and process.stdout is not None

    def send(message: dict[str, Any]) -> None:
        process.stdin.write(json.dumps(message) + "\n")
        process.stdin.flush()

    try:
        send({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "codex-windowd", "version": "1.0"}}})
        receive(process, 1)
        send({"method": "initialized", "params": {}})
        send({"id": 2, "method": "account/rateLimits/read", "params": None})
        return receive(process, 2)
    finally:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()


def opener() -> bool:
    STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    size_before = HEARTBEAT_FILE.stat().st_size if HEARTBEAT_FILE.exists() else 0
    result = subprocess.run(
        [
            str(CODEX), "exec", "--ephemeral", "--skip-git-repo-check",
            "--sandbox", "workspace-write", "--model", MODEL, "--color", "never",
            "--json", "-C", str(STATE_DIR),
            (
                f"Use one shell tool call to append exactly one line containing the current UTC "
                f"timestamp and 'codex-window heartbeat' to {HEARTBEAT_FILE}. Do not read "
                "other files or use any other tools. Then reply exactly WINDOW_OPENED."
            ),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    output = result.stdout + result.stderr
    size_after = HEARTBEAT_FILE.stat().st_size if HEARTBEAT_FILE.exists() else 0
    if "WINDOW_OPENED" in output and result.returncode == 0 and size_after > size_before:
        return True
    if "usage limit" in output.lower():
        event("limited", model=MODEL)
        return False
    event("opener_error", exit_code=result.returncode)
    return False


def step(state: dict[str, Any]) -> tuple[dict[str, Any], int]:
    now = int(time.time())
    previously_scheduled_reset = state.get("next_reset_at")
    snapshot = read_limits()
    limits = snapshot["rateLimits"]
    primary = limits.get("primary") or {}
    secondary = limits.get("secondary") or {}
    used = int(primary.get("usedPercent", 0))
    reset_at = primary.get("resetsAt")
    credit_count = (snapshot.get("rateLimitResetCredits") or {}).get("availableCount")
    prior_credit_count = state.get("credit_count")

    # A manual reset-credit redemption changes the available-credit count. It is
    # the only way this daemon clears its safety block early; it never redeems a
    # credit itself.
    if isinstance(prior_credit_count, int) and isinstance(credit_count, int) and credit_count < prior_credit_count:
        state["block_until"] = 0
        event("manual_reset_detected")

    state.update({
        "credit_count": credit_count,
        "last_primary_used_percent": used,
        "last_primary_reset_at": reset_at,
        "last_secondary_used_percent": secondary.get("usedPercent"),
        "last_secondary_reset_at": secondary.get("resetsAt"),
        "last_checked_at": now,
    })

    # A real backend reset time is authoritative. Preserve the prior reset
    # boundary long enough to make one decision after it rolls over: some
    # backends immediately report the *next* future reset with 0% usage.
    reset_due = isinstance(previously_scheduled_reset, int) and now >= previously_scheduled_reset + RESET_GUARD_SECONDS
    if isinstance(reset_at, int) and reset_at > now:
        state["next_reset_at"] = reset_at
        if not reset_due:
            state["block_until"] = reset_at + RESET_GUARD_SECONDS

    block_until = int(state.get("block_until", 0))
    if limits.get("rateLimitReachedType"):
        event("account_limited", resets_at=utc(secondary.get("resetsAt")))
        return state, POLL_SECONDS
    if block_until > now and not reset_due:
        return state, min(POLL_SECONDS, max(1, block_until - now + 1))
    if not isinstance(reset_at, int):
        event("status_unknown")
        return state, POLL_SECONDS
    boundary = previously_scheduled_reset if reset_due else reset_at
    if state.get("last_handled_reset_at") == boundary:
        # One decision per backend reset boundary. This protects against
        # rounded zero-percent readings and stale responses.
        return state, POLL_SECONDS
    if used > 0:
        # The account is already in a live window, likely from real work.
        state["last_handled_reset_at"] = boundary
        event("held", primary_used_percent=used, resets_at=utc(boundary))
        return state, POLL_SECONDS

    # The primary window has reset and no work has started it. Spend one tiny
    # mini request to establish the next predictable five-hour boundary.
    if opener():
        opened_at = int(time.time())
        state["last_opened_at"] = opened_at
        state["last_handled_reset_at"] = boundary
        state["block_until"] = opened_at + WINDOW_SECONDS + RESET_GUARD_SECONDS
        event("opened", model=MODEL, reset_boundary=utc(boundary))
        return state, 30
    state["last_handled_reset_at"] = boundary
    return state, POLL_SECONDS


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="Read usage and perform at most one opener decision")
    parser.add_argument("--status", action="store_true", help="Print the last recorded, non-secret account state")
    args = parser.parse_args()
    if args.status:
        print(json.dumps(load_state(), sort_keys=True))
        return 0

    state = load_state()
    while True:
        try:
            state, delay = step(state)
            save_state(state)
        except Exception as error:
            event("status_error", error=type(error).__name__)
            delay = POLL_SECONDS
        if args.once:
            return 0
        time.sleep(delay)


if __name__ == "__main__":
    raise SystemExit(main())
