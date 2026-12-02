# cc-tally

A desk tally light for Claude Code. Each M5StickC shows one Claude account's live sessions:
which ones are waiting on you, which are working, which have finished their turn, and which hit
an error. A session that starts waiting lights the stick's LED until you acknowledge it.

It only shows. It never approves, denies or blocks anything, and a stopped daemon never slows a
session down.

![The board, with demo sessions: one waiting, one failed, two working and one whose turn it is, each with its age](docs/screenshot.jpg)

Each row is a session's full title; long titles scroll. The dot's color is the state: amber is
waiting on you, a green ring is working, dim is your turn, red is an error.

## Contents

- [How it works](#how-it-works)
- [Hardware](#hardware)
- [Install](#install)
- [Flash a stick](#flash-a-stick)
- [Using the stick](#using-the-stick)
- [Session states](#session-states)
- [Daemon reference](#daemon-reference)
- [Configuration](#configuration)
- [Development](#development)
- [Troubleshooting](#troubleshooting)
- [Files](#files)

## How it works

```
 Claude Code session ── hook events ──┐
   (one Claude config dir per account)│  POST /event, /status (this Mac only)
 status line ── plan usage ───────────┤
                                      ▼
                         daemon/tally.py  (LaunchAgent, port 8475)
                                      │  GET /board/<account>?token=...  (LAN)
                       ┌──────────────┴──────────────┐
                 stick: personal               stick: work
```

1. **Hooks.** `hook/tally-hook <account>` is registered as an async hook in each Claude config
   dir's `settings.json`, with that dir's account name in the command (hook payloads don't say
   which account they came from). It forwards the event JSON with a 1 s curl and always exits 0.
2. **Status line.** The shared status line script forwards its input too. It is the only source
   of context use and model, and carries plan usage (`rate_limits`), but Claude Code runs it only
   in terminal sessions, after the first reply.
   **Usage endpoint.** Plan usage comes from the account usage endpoint (the one behind Claude
   Code's `/usage`), asked every 5 minutes for each account in `USAGE_CONFIG_DIRS`, with the
   login read from that config dir's Keychain item. The token is read fresh each time and never
   logged or stored. It lists every limit (5 hour, 7 day, per-model weekly limits such as Fable)
   and usage credits. The endpoint is undocumented, so it may change; a failure is logged once
   to `/tmp/cc-tally.log`, and after 15 minutes without figures the status line's 5 h / 7 d
   take over.
3. **Daemon.** `daemon/tally.py` (Python standard library only) keeps one record per session and
   per-account tallies for the day. SessionEnd can be missed when a terminal or VS Code panel
   closes, so it also follows each hook's parent processes to the session's `claude` process and
   drops the session when that process exits. The same lookup tells VS Code from a terminal.
4. **Sticks.** Each stick polls its account's board every 2 s over WiFi. A board only ever holds
   its own account's sessions.

## Hardware

| Part | Notes |
| --- | --- |
| M5StickC Plus2 | Primary target (`esp32:esp32:m5stack_stickc_plus2`). |
| M5StickC Plus 1.1 | Also works (`esp32:esp32:m5stack_stickc_plus`, upload at 115200). |
| M5 Unit KEY (optional) | Grove port: button G33, SK6812 LED G32. The button acts as A; the LED flags waits. |
| Vibration HAT (optional) | Top header, motor on G26. Pulses on a new wait when buzz is on. |

Without the add-ons the same firmware runs fine; the pins are simply unused.

## Install

Requires macOS, `/opt/homebrew/bin/python3` (3.11+) and `curl`. Flashing also needs
`arduino-cli` with the `esp32:esp32` core and the M5Unified and ArduinoJson libraries.

```sh
./install.sh
```

The installer is safe to re-run; each step checks before it changes anything. It:

1. installs and starts the LaunchAgent `local.cc-tally` (log: `/tmp/cc-tally.log`; for another
   label, set `CC_TALLY_LABEL` or put it in a file named `.label`),
2. adds `tally-hook` to each account's `settings.json` (by default `~/.claude` for `personal` and
   `~/.claude-work` for `work`; see [Accounts](#accounts)), backing up
   each file as `settings.json.cc-tally-backup-<time>`,
3. adds a backgrounded forwarding line to `~/.claude/statusline-command.sh`, when that script exists
   and reads its input with `input=$(cat)` (see [Status line](#status-line)).

Restart Claude Code sessions afterwards so they load the hooks, then open
<http://localhost:8475/> for a live preview of each board.

On first start the daemon writes a random access token to
`~/Library/Application Support/cc-tally/config.json` (mode 600). Sticks need it; nothing else does.

### Accounts

A stick shows one Claude Code login at a time and switches between two. Each account is a Claude
config dir (`CLAUDE_CONFIG_DIR`). The defaults are `personal` (`~/.claude`) and `work`
(`~/.claude-work`). To use other names or dirs, add an `accounts` object to `config.json` before
running `install.sh`, then restart the daemon:

```json
{
  "token": "...",
  "accounts": {
    "personal": {"label": "Max", "color": "#d65cd6", "config_dir": "~/.claude"},
    "team": {"label": "Team", "color": "#4a8ff0", "config_dir": "~/.claude-team"}
  }
}
```

The first account is the default. `label` and `color` are what the stick shows in its header.
`tools/make-config.py` copies the first two names into the firmware as `ACCOUNT_A` and `ACCOUNT_B`.

### Status line

Optional. A [status line](https://code.claude.com/docs/en/statusline) is how the daemon learns a
terminal session's model and context, and plan usage when the usage endpoint has none. If yours
lives elsewhere or isn't a shell script, have it send the JSON it gets on stdin to the daemon, in
the background, with your account's name:

```sh
printf '%s' "$input" | curl -s -m 1 -o /dev/null -X POST -H "X-Tally-PPID: $PPID" --data-binary @- \
  "http://127.0.0.1:8475/status?account=personal" >/dev/null 2>&1 &
```

## Flash a stick

```sh
tools/make-config.py      # writes firmware/cc_tally/config.h (gitignored, mode 600)
```

`make-config.py` fills in the token, the two account names, this Mac's `en0` address, and WiFi credentials. Those come
from the `config.h` already there, or it asks for them; `--wifi-from PATH` copies them from another
sketch's `config.h` instead. It never prints them.

Find the port by running `arduino-cli board list` before and after plugging the stick in, then:

```sh
# M5StickC Plus2
arduino-cli compile --upload --fqbn esp32:esp32:m5stack_stickc_plus2 \
  -p /dev/cu.usbserial-XXXX firmware/cc_tally

# M5StickC Plus 1.1 (its USB bridge fails at the default upload speed)
arduino-cli compile --upload --fqbn esp32:esp32:m5stack_stickc_plus:UploadSpeed=115200 \
  -p /dev/cu.usbserial-XXXX firmware/cc_tally
```

A stick starts on the account in `DEFAULT_ACCOUNT` (`ACCOUNT_A`). To flash one straight to the
other board, add (with your second account's name):

```sh
--build-property 'compiler.cpp.extra_flags=-DDEFAULT_ACCOUNT="work"'
```

After a few seconds the stick appears in `curl -s localhost:8475/health` with its IP.

## Using the stick

### Screens

A steps through these. Any screen returns to the board after 30 s without a press, or at once
when a new session starts waiting.

| Screen | Shows |
| --- | --- |
| board | The session list, waiting first (longest wait on top). Past five sessions it pages. With nothing live, a dim clock. Header: account, counts, plan usage. |
| detail | The top session in large type: what it waits on, VS Code or terminal, time in this state, context bar and model (terminal sessions only). Skipped when there are no sessions. |
| today | Sessions, prompts, time spent waiting on you, longest single wait, errors. Resets at local midnight. |
| usage | One bar per limit the account has: 5 hour, 7 day, per-model weekly limits (such as Fable), and credits when they are on, each with percent and time to reset (credits: spent of the monthly cap). Four to a page. Skipped when the account has no usage data. |

<p>
<img src="docs/screen-detail.png" width="240" alt="Detail screen: the top session's title in large type, waiting on Bash in a terminal for 2 minutes, context 41 percent">
<img src="docs/screen-today.png" width="240" alt="Today screen: 9 sessions, 64 prompts, 25 minutes waited, 1 error">
<img src="docs/screen-usage.png" width="240" alt="Usage screen: 5 hour at 38 percent, 7 day at 22, 7 day Fable at 61, credits 3 of 20 dollars at 15">
</p>

Detail, today and usage, drawn by the firmware with demo data. The 5 hour bar appears only while a 5-hour window is running.

### Controls

| Input | Action |
| --- | --- |
| A | Acknowledge a waiting session (stops the LED); otherwise next page or screen. |
| KEY (Grove) | Same as A. |
| B | Backlight auto / off. A new wait turns it back on. |
| Hold B 1 s | Buzz on / off (default off, remembered). Buzz = HAT pulse and buzzer chirp on a new wait. |
| Hold B while powering on | Switch between the two accounts (remembered). |

The backlight dims after 60 s with nothing waiting and no presses, and turns off after 10 min
(`OFF_AFTER_MS` in `config.h`; 0 = never). A press or a new wait turns it back on, and a press on a
dark screen only wakes it. While a session waits unacknowledged the screen stays lit. The KEY LED
breathes amber while any session waits unacknowledged. `/screen.bmp` sends an `X-Backlight`
header with the current level (0 = off).

## Session states

| State | Color | Set by |
| --- | --- | --- |
| waiting | amber | PermissionRequest; permission or elicitation Notification; AskUserQuestion or ExitPlanMode starting |
| working | green ring | UserPromptSubmit; tool events |
| your turn | dim | SessionStart; Stop |
| error | red | StopFailure (an API error such as a rate limit) |

A waiting session goes back to working when the tool it waited on finishes, or when another tool
starts more than a second after the prompt (parallel tool calls can land just after a prompt
without answering it). Sessions are removed on SessionEnd, when their `claude` process exits, or
after 6 h of silence if the process was never found.

## Daemon reference

| Endpoint | Who | Purpose |
| --- | --- | --- |
| `POST /event?account=<a>` | this Mac only | Hook event JSON. |
| `POST /status?account=<a>` | this Mac only | Status line JSON (usage, context, model, session name). |
| `GET /board/<account>` | token (`?token=`), or this Mac | The board a stick renders. |
| `GET /` | this Mac only | Live preview of each board. |
| `GET /accounts` | this Mac only | The account names, in order. |
| `GET /health` | anyone; stick IPs only for this Mac | Liveness, and the IP each stick last polled from. |

`X-Tally-PPID` on POSTs carries the hook's parent pid so the daemon can find the session's
`claude` process.

A board (`GET /board/personal`) looks like:

```json
{
  "account": "personal", "label": "Personal", "color": "#d65cd6", "v": 42,
  "now": 1793313409, "utc_offset": -18000,
  "counts": {"waiting": 1, "error": 0, "working": 2, "turn": 1, "live": 4},
  "limits": {"5h": 62, "7d": 18}, "limits_reset": {"5h": 7140, "7d": 299500},
  "today": {"sessions": 6, "prompts": 41, "wait_s": 1830, "longest_wait_s": 412, "errors": 0},
  "sessions": [
    {"id": "7963f6e9", "label": "my-project", "state": "waiting", "age": 180,
     "detail": "Bash", "surface": "vscode", "ctx": null, "model": ""}
  ]
}
```

Session labels are the session's full title, read from its transcript: a `/rename` title if
set, else the automatic title VS Code shows on the panel. Until a title exists (the first few
seconds of a session) the label is the folder name (inside `.worktrees/<name>/`, the worktree
name), or for a home-folder session the opening words of its first prompt. The stick scrolls a
label that doesn't fit its row.

State persists in `~/Library/Application Support/cc-tally/state.json`, so a daemon restart keeps
sessions and the day's tallies.

## Configuration

| Where | Setting |
| --- | --- |
| `config.json` `accounts` | Account names, labels, colors and Claude config dirs ([Accounts](#accounts)). Usage is read from each dir's Keychain item: `Claude Code-credentials` for `~/.claude`, else that name plus `-` and the first 8 hex digits of the SHA-256 of the dir's path. |
| `CC_TALLY_PORT` env | Daemon port (default 8475); the hook reads it too. |
| `CC_TALLY_HOME` env | Daemon data dir (default `~/Library/Application Support/cc-tally`). |
| `firmware/cc_tally/config.h` | WiFi, daemon host/port/token, the two account names, default account, poll interval, brightness levels, add-on pins. See `config.example.h`. |

## Development

```sh
./check                                   # all gates; exits non-zero on the first failure
python3 -m unittest discover -s daemon    # daemon and hook tests only
```

`./check` runs the daemon and hook tests (state machine, today's tallies, the account split over
HTTP, the LAN token check, the hook exiting 0 within 50 ms with the daemon down) and compiles the
firmware for the Plus2 against `config.example.h`, so it needs no secrets.

To try the daemon without touching the installed one:

```sh
CC_TALLY_HOME=/tmp/tally-test CC_TALLY_PORT=8476 python3 daemon/tally.py
```

Check a stick's real screen from the Mac. `show` renders a given screen first (it returns to the
board after 30 s):

```sh
curl -o screen.bmp "http://<stick-ip>/screen.bmp?token=<token>&show=today"
```

Switch a stick's buzz on or off (same as holding B 1 s, remembered) and fire one test pulse of
the vibration HAT and buzzer, whatever the setting:

```sh
curl "http://<stick-ip>/buzz?token=<token>&set=on&test=1"   # replies {"buzz":"on"}
```

`daemon/preview.html` mirrors the board layout in the browser; the firmware is the reference for
the other screens. Layout constants are shared by name between the two; change both together.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| Stick shows `offline` | It can't reach the daemon. Check `launchctl list local.cc-tally`, `/tmp/cc-tally.log`, and that the Mac's address in `config.h` is current (rerun `tools/make-config.py` and reflash if it changed). |
| Sessions never appear | Sessions started before `install.sh` don't have the hooks; restart them. Check `grep tally-hook ~/.claude/settings.json`. |
| A closed session lingers | Its `claude` process is still running, or the process was never found (then it expires after 6 h). |
| No usage bars | Usage comes from terminal sessions' status line, or from the usage endpoint for `USAGE_CONFIG_DIRS` accounts; check `/tmp/cc-tally.log` for `usage <account>:` errors. |
| Plus 1.1 screen looks off when idle | Its backlight is near-black at low levels; raise `DIM_BRIGHT_PLUS1`. |
| Upload fails on a Plus 1.1 | Use `UploadSpeed=115200` in the FQBN. |
| Wrong board flashed, or "chip is ESP32-S3" | Another board grabbed the default port. Always pass `-p` with the stick's port. |

## Files

```
daemon/tally.py           daemon: state machine, HTTP server, reaper
daemon/test_tally.py      daemon and hook tests
daemon/preview.html       browser preview of each board
hook/tally-hook           hook command (one per config dir, with the account)
firmware/cc_tally/        Arduino sketch and config.example.h
launchd/                  LaunchAgent template
tools/make-config.py      writes the firmware config.h from local secrets
install.sh                one-time setup, safe to re-run
check                     all gates
```

## License

MIT. See [LICENSE](LICENSE).
