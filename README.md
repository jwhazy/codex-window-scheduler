# Codex window scheduler

`codex-windowd` reads the authenticated Codex account’s live
five-hour reset timestamp, then sends one minimal `gpt-5.4-mini` request just
after a real reset if no other work has already done so. It cannot increase an
account allowance or bypass a weekly cap; it replaces a guessed timetable with
the actual account window.

The daemon polls the local Codex app-server every five minutes while a
window is active and wakes 20 seconds after the reported reset timestamp. One
backend reset boundary gets exactly one decision. If real work has already made
the window nonzero, it holds. Otherwise GPT-5.4-mini uses one shell tool call
to append a timestamped heartbeat to
`~/.local/state/codex-window/window-heartbeats.log`, then the daemon refreshes
the backend timestamp. It does not call the account reset-credit redemption
method.

## Evidence

The daemon writes non-secret observations to
`~/.local/state/codex-window/daemon-events.jsonl`. `opened` means it started a
fresh window; `held` means actual usage had already begun that window;
`limited` and `status_error` distinguish account limits from client failures.
The current backend-derived primary and weekly reset timestamps are stored in
`daemon-state.json`.

## Install

```sh
install -Dm755 bin/codex-windowd.py "$HOME/.local/bin/codex-windowd"
install -Dm644 systemd/codex-windowd.service "$HOME/.config/systemd/user/codex-windowd.service"
systemctl --user daemon-reload
systemctl --user enable --now codex-windowd.service
```

For unattended operation after logout, enable lingering once:

```sh
loginctl enable-linger "$USER"
```

Inspect live state with `codex-windowd --status` and events with:

```sh
tail -n 30 ~/.local/state/codex-window/daemon-events.jsonl
journalctl --user -u codex-windowd.service -n 50
```
