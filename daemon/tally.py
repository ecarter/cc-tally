#!/usr/bin/env python3
"""cc-tally daemon: tracks live Claude Code sessions and serves a per-account board.

Claude Code hooks (and the status line) POST to /event and /status from this Mac.
Desk displays GET /board/<account>?token=... over the LAN. Standard library only,
so it runs from any python3 without a venv.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
APP_DIR = Path(os.environ.get("CC_TALLY_HOME", Path.home() / "Library/Application Support/cc-tally"))
PORT = int(os.environ.get("CC_TALLY_PORT", "8475"))

# The accounts a stick can show, keyed by the name the hooks, status line and firmware send. Each
# is one Claude config dir (one login) with the label and colour the stick shows for it. An
# "accounts" object in config.json replaces these defaults; keep the firmware's ACCOUNT_A and
# ACCOUNT_B in step with its names (tools/make-config.py does that).
DEFAULT_ACCOUNTS = {
    "personal": {"label": "Personal", "color": "#d65cd6", "config_dir": "~/.claude"},
    "work": {"label": "Work", "color": "#4a8ff0", "config_dir": "~/.claude-work"},
}
ACCOUNTS = {name: dict(acct) for name, acct in DEFAULT_ACCOUNTS.items()}

STATES = ("waiting", "error", "working", "turn")
QUESTION_TOOLS = {"AskUserQuestion": "question", "ExitPlanMode": "plan"}
WAITING_NOTIFICATIONS = {"permission_prompt", "elicitation_dialog", "elicitation_url_dialog", "agent_needs_input"}
# PreToolUse events for parallel calls can land just after a permission prompt; only a
# tool that starts this long after the prompt means the prompt was answered.
WAIT_SETTLE_S = 1.0
# Sessions whose claude process we never found are dropped after this much quiet.
ORPHAN_TTL_S = 6 * 3600
MAX_ROWS = 24
# Plan usage comes from the account usage endpoint (the one behind Claude Code's /usage) for each
# account, through its config_dir. The login is read from that dir's Keychain item fresh each
# time (Claude Code refreshes it) and never logged or stored. The status line also carries
# 5 h / 7 d usage, but only in terminal sessions; it is the fallback.
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
USAGE_EVERY_S = 300
USAGE_FRESH_S = 3 * USAGE_EVERY_S  # endpoint figures older than this give way to the status line
HEADLESS_ARGS = re.compile(r"(^|\s)(-p|--print)(\s|$)")


# --------------------------------------------------------------------------
# process lookup
# --------------------------------------------------------------------------
def _ps(pid: int) -> tuple[int, str] | None:
    try:
        out = subprocess.run(["ps", "-o", "ppid=,comm=", "-p", str(pid)],
                             capture_output=True, text=True, timeout=2).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    if not out:
        return None
    ppid, _, comm = out.partition(" ")
    try:
        return int(ppid), comm.strip()
    except ValueError:
        return None


def _args(pid: int) -> str:
    try:
        return subprocess.run(["ps", "-o", "args=", "-p", str(pid)],
                              capture_output=True, text=True, timeout=2).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def find_claude(pid: int) -> tuple[int | None, str | None]:
    """Walk up from a hook's parent pid to the claude process and report its surface:
    vscode, terminal, or headless (a scripted `claude -p` run, which never waits on anyone)."""
    for _ in range(6):
        info = _ps(pid)
        if info is None:
            return None, None
        ppid, comm = info
        if os.path.basename(comm) == "claude":
            if HEADLESS_ARGS.search(_args(pid)):
                return pid, "headless"
            parent = _ps(ppid)
            surface = "vscode" if parent and "Code Helper" in parent[1] else "terminal"
            return pid, surface
        if ppid <= 1:
            return None, None
        pid = ppid
    return None, None


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def gist(prompt: str, width: int = 20) -> str:
    """The opening words of a prompt, cut at a word boundary; IDE context tags dropped."""
    text = " ".join(re.sub(r"<([\w-]+)[^>]*>.*?</\1>", " ", prompt or "", flags=re.S).split())
    if len(text) <= width:
        return text
    cut = text[:width + 1].rsplit(" ", 1)[0]
    return cut if width // 2 <= len(cut) <= width else text[:width]


def keychain_service(config_dir: str) -> str:
    """Claude Code's Keychain item for a config dir: the default dir has no suffix, any other
    gets the first 8 hex digits of the SHA-256 of its path."""
    path = os.path.expanduser(config_dir)
    if path == os.path.expanduser("~/.claude"):
        return "Claude Code-credentials"
    return "Claude Code-credentials-" + hashlib.sha256(path.encode()).hexdigest()[:8]


def _epoch(iso: str | None) -> float | None:
    return datetime.fromisoformat(iso).timestamp() if iso else None


def _limit_name(lim: dict) -> str:
    kind, scope = lim.get("kind") or "", lim.get("scope") or {}
    base = {"session": "5 hour", "weekly_all": "7 day", "weekly_scoped": "7 day"}.get(
        kind, (lim.get("group") or kind).replace("_", " "))
    for part in ("model", "surface"):
        name = (scope.get(part) or {}).get("display_name")
        if name:
            base += " " + name
    return base


def usage_items(data: dict) -> list[dict]:
    """The usage endpoint's reply as display items, in order: every limit it lists (5 hour, 7 day,
    per-model weekly limits, anything new), then credits when they are switched on. Each item:
    name, pct, resets_at (epoch or None), sev (the endpoint's severity), note (or "")."""
    items = []
    lims = data.get("limits")
    if lims is None:  # older reply shape: fixed windows only
        lims = [{"kind": k, "percent": (data.get(k) or {}).get("utilization"),
                 "resets_at": (data.get(k) or {}).get("resets_at")}
                for k in ("five_hour", "seven_day") if data.get(k)]
        for lim in lims:
            lim["kind"] = {"five_hour": "session", "seven_day": "weekly_all"}[lim["kind"]]
    for lim in lims:
        if lim.get("percent") is None:
            continue
        items.append({"kind": lim.get("kind") or "", "name": _limit_name(lim),
                      "pct": int(round(lim["percent"])), "resets_at": _epoch(lim.get("resets_at")),
                      "sev": lim.get("severity") or "normal", "note": ""})
    spend = data.get("spend") or {}
    if spend.get("enabled"):
        def money(m):
            if not m:
                return None
            v = m["amount_minor"] / 10 ** m.get("exponent", 2)
            cur = m.get("currency") or (spend.get("used") or {}).get("currency") or "USD"
            return ("$" if cur == "USD" else cur + " ") + f"{v:,.2f}"
        used = money(spend.get("used"))
        cap = money(spend.get("limit")) or money((spend.get("cap") or {}).get("credits"))
        items.append({"kind": "credits", "name": "credits", "pct": int(spend.get("percent") or 0),
                      "resets_at": None, "sev": spend.get("severity") or "normal",
                      "note": f"{used} of {cap}" if used and cap else (used or "")})
    return items


def fetch_usage(service: str) -> dict:
    """Read the login from the Keychain and ask the usage endpoint. Raises on any failure."""
    raw = subprocess.run(["/usr/bin/security", "find-generic-password", "-s", service, "-w"],
                         capture_output=True, text=True, timeout=30)
    if raw.returncode != 0:
        raise RuntimeError(f"keychain item {service!r} unreadable (exit {raw.returncode})")
    token = json.loads(raw.stdout)["claudeAiOauth"]["accessToken"]
    req = urllib.request.Request(USAGE_URL, headers={
        "Authorization": f"Bearer {token}", "anthropic-beta": "oauth-2025-04-20", "User-Agent": "cc-tally"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)


def read_titles(s: dict) -> bool:
    """Pick up the session's titles from its transcript: a /rename (custom-title) and the
    automatic one VS Code shows on the panel (ai-title). Reads only what was appended since
    the last call. True when a title changed."""
    path = s.get("transcript")
    if not path:
        return False
    try:
        with open(path, "rb") as f:
            size = f.seek(0, os.SEEK_END)
            pos = s.get("tpos", 0)
            if size < pos:  # rewritten
                pos = 0
            f.seek(pos)
            chunk = f.read()
    except OSError:
        return False
    end = chunk.rfind(b"\n") + 1  # leave a half-written last line for next time
    s["tpos"] = pos + end
    changed = False
    for line in chunk[:end].splitlines():
        if b'"custom-title"' not in line and b'"ai-title"' not in line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        key, field = {"custom-title": ("ctitle", "customTitle"),
                      "ai-title": ("atitle", "aiTitle")}.get(rec.get("type"), (None, None))
        val = " ".join(str(rec.get(field) or "").split()) if key else ""
        if val and val != s.get(key):
            s[key] = val
            changed = True
    return changed


def session_title(s: dict) -> str | None:
    """A rename wins, then a title the hooks or status line sent, then the automatic one."""
    return s.get("ctitle") or s.get("title") or s.get("atitle")


def label_for(cwd: str, title: str | None = None, first: str | None = None) -> str:
    if title:
        return title
    if not cwd or cwd == str(Path.home()):
        return first or "~"
    parts = Path(cwd).parts
    for marker in (".worktrees", "worktrees"):
        if marker in parts:
            i = parts.index(marker)
            if i + 1 < len(parts):
                return parts[i + 1]
    return parts[-1]


# --------------------------------------------------------------------------
# state
# --------------------------------------------------------------------------
class Board:
    def __init__(self, clock=time.time, alive=pid_alive, resolve=find_claude):
        self.clock = clock
        self.alive = alive
        self.resolve = resolve
        self.sessions: dict[str, dict] = {}
        self.limits: dict[str, dict] = {}  # status line rate_limits per account
        self.usage: dict[str, dict] = {}   # usage endpoint: {"items": [...], "at": epoch}
        self.today: dict[str, dict] = {}
        # Scripted `claude -p` runs (nightly jobs) load the same hooks; they are tracked
        # here only so their events are dropped, and leave no session or tally behind.
        self.headless: dict[str, int | None] = {}
        self.version = {a: 0 for a in ACCOUNTS}
        self.lock = threading.Lock()
        self.dirty = False

    def _bump(self, account: str) -> None:
        self.version[account] = self.version.get(account, 0) + 1
        self.dirty = True

    def _today(self, account: str) -> dict:
        """Per-account tallies for the local calendar day; a new day starts from zero."""
        day = time.strftime("%Y-%m-%d", time.localtime(self.clock()))
        t = self.today.get(account)
        if not t or t["day"] != day:
            t = {"day": day, "sessions": [], "prompts": 0, "wait_s": 0.0, "longest_wait_s": 0.0, "errors": 0}
            self.today[account] = t
        return t

    def _end_wait(self, s: dict) -> None:
        if s["state"] == "waiting":
            t = self._today(s["account"])
            waited = self.clock() - s["since"]
            t["wait_s"] += waited
            t["longest_wait_s"] = max(t["longest_wait_s"], waited)

    def _session(self, account: str, ev: dict, ppid: int | None) -> dict | None:
        """The session for this event, created on first sight; None for a headless run."""
        sid = ev["session_id"]
        s = self.sessions.get(sid)
        now = self.clock()
        if s is None:
            pid, surface = self.resolve(ppid) if ppid else (None, None)
            if surface == "headless":
                self.headless[sid] = pid
                return None
            s = {"id": sid, "account": account, "cwd": ev.get("cwd", ""), "state": "turn",
                 "since": now, "last": now, "detail": "", "title": None, "first": None,
                 "pid": pid, "surface": surface, "pending": None, "ctx": None, "model": None}
            self.sessions[sid] = s
        # A session counts for today once it does something: a panel that opens (or
        # reopens after an editor restart) and is never used fires only SessionStart.
        t = self._today(account)
        if ev.get("hook_event_name") not in (None, "SessionStart", "Notification") and sid not in t["sessions"]:
            t["sessions"].append(sid)
        if s["pid"] is None and ppid:
            s["pid"], s["surface"] = self.resolve(ppid)
        if ev.get("cwd"):
            s["cwd"] = ev["cwd"]
        if ev.get("transcript_path"):
            s["transcript"] = ev["transcript_path"]
        s["last"] = now
        return s

    def _set(self, s: dict, state: str, detail: str = "") -> bool:
        if s["state"] == state and s["detail"] == detail:
            return False
        if s["state"] != state:
            self._end_wait(s)
            if state == "error":
                self._today(s["account"])["errors"] += 1
            s["since"] = self.clock()
        s["state"], s["detail"] = state, detail
        return True

    def apply_event(self, account: str, ev: dict, ppid: int | None = None) -> None:
        if account not in ACCOUNTS:
            return
        sid, name = ev.get("session_id"), ev.get("hook_event_name")
        if not sid or not name:
            return
        with self.lock:
            if sid in self.headless:
                if name == "SessionEnd":
                    del self.headless[sid]
                return
            if name == "SessionEnd":
                s = self.sessions.pop(sid, None)
                if s:
                    self._end_wait(s)
                    self._bump(account)
                return
            changed = sid not in self.sessions
            s = self._session(account, ev, ppid)
            if s is None:
                return
            tool = ev.get("tool_name") or ""
            changed |= read_titles(s)
            if name == "SessionStart":
                changed |= self._set(s, "turn")
            elif name == "UserPromptSubmit":
                if ev.get("session_title") and ev["session_title"] != s["title"]:
                    s["title"] = ev["session_title"]
                    changed = True
                if not s.get("first") and gist(ev.get("prompt", "")):
                    s["first"] = gist(ev["prompt"])
                    changed = True
                self._today(account)["prompts"] += 1
                s["pending"] = None
                changed |= self._set(s, "working")
            elif name == "PreToolUse":
                if tool in QUESTION_TOOLS:
                    s["pending"] = tool
                    changed |= self._set(s, "waiting", QUESTION_TOOLS[tool])
                elif s["state"] != "waiting" or self.clock() - s["since"] >= WAIT_SETTLE_S:
                    s["pending"] = None
                    changed |= self._set(s, "working", tool)
            elif name in ("PostToolUse", "PostToolUseFailure"):
                if s["state"] != "waiting" or s["pending"] in (None, tool):
                    s["pending"] = None
                    changed |= self._set(s, "working", tool)
            elif name == "PermissionRequest":
                s["pending"] = tool or None
                changed |= self._set(s, "waiting", tool or "permission")
            elif name == "Notification":
                if ev.get("notification_type") in WAITING_NOTIFICATIONS and s["state"] != "waiting":
                    changed |= self._set(s, "waiting", "permission")
            elif name == "Stop":
                s["pending"] = None
                changed |= self._set(s, "turn")
            elif name == "StopFailure":
                s["pending"] = None
                changed |= self._set(s, "error", str(ev.get("error") or "error"))
            if changed:
                self._bump(account)

    def apply_status(self, account: str, st: dict, ppid: int | None = None) -> None:
        """Status line input: plan usage for the account; session name, model and context use."""
        if account not in ACCOUNTS or not st.get("session_id"):
            return
        with self.lock:
            if st["session_id"] in self.headless:
                return
            rl = st.get("rate_limits")
            if rl and rl != self.limits.get(account):
                self.limits[account] = rl
                self._bump(account)
            known = st["session_id"] in self.sessions
            s = self._session(account, {"session_id": st["session_id"], "cwd": st.get("cwd", ""),
                                        "transcript_path": st.get("transcript_path")}, ppid)
            if s is None:
                return
            name = st.get("session_name")
            ctx = (st.get("context_window") or {}).get("used_percentage")
            ctx = int(ctx) if ctx is not None else None
            model = (st.get("model") or {}).get("display_name")
            changed = (not known or (name and name != s["title"])
                       or ctx != s.get("ctx") or model != s.get("model"))
            if name:
                s["title"] = name
            changed |= read_titles(s)
            s["ctx"], s["model"] = ctx, model
            if changed:
                self._bump(account)

    def reap(self) -> None:
        now = self.clock()
        with self.lock:
            for sid, s in list(self.sessions.items()):
                gone = (not self.alive(s["pid"])) if s["pid"] else (now - s["last"] > ORPHAN_TTL_S)
                if gone:
                    self._end_wait(s)
                    del self.sessions[sid]
                    self._bump(s["account"])
            for sid, pid in list(self.headless.items()):
                if not pid or not self.alive(pid):
                    del self.headless[sid]

    def board(self, account: str) -> dict:
        now = self.clock()
        with self.lock:
            rows = [s for s in self.sessions.values() if s["account"] == account]
            # Longest wait first; otherwise most recent change first.
            rows.sort(key=lambda s: (STATES.index(s["state"]),
                                     s["since"] if s["state"] in ("waiting", "error") else -s["since"]))
            counts = {st: sum(1 for s in rows if s["state"] == st) for st in STATES}
            # Header figures (5 h, 7 d) and the usage screen's items.
            items = self._usage_items(account, now)
            limits, resets = {}, {}
            for it in items:
                short = {"session": "5h", "weekly_all": "7d"}.get(it["kind"])
                if short:
                    limits[short] = it["pct"]
                    if it["resets_at"]:
                        resets[short] = int(it["resets_at"] - now)
            # Today's tallies, counting waits that are still open.
            t = self._today(account)
            open_waits = [now - s["since"] for s in rows if s["state"] == "waiting"]
            today = {
                "sessions": len(t["sessions"]),
                "prompts": t["prompts"],
                "wait_s": int(t["wait_s"] + sum(open_waits)),
                "longest_wait_s": int(max([t["longest_wait_s"], *open_waits])),
                "errors": t["errors"],
            }
            return {
                "account": account,
                "label": ACCOUNTS[account]["label"],
                "color": ACCOUNTS[account]["color"],
                "v": self.version.get(account, 0),
                "now": int(now),
                "utc_offset": time.localtime(now).tm_gmtoff,
                "counts": {**counts, "live": len(rows)},
                "limits": limits,
                "limits_reset": resets,
                "usage": [{"name": it["name"], "pct": it["pct"], "sev": it["sev"], "note": it["note"],
                           "reset": int(it["resets_at"] - now) if it["resets_at"] else None}
                          for it in items],
                "today": today,
                "sessions": [{
                    "id": s["id"][:8],
                    "label": label_for(s["cwd"], session_title(s), s.get("first")),
                    "state": s["state"],
                    "age": int(now - s["since"]),
                    "detail": s["detail"],
                    "surface": s["surface"] or "",
                    "ctx": s.get("ctx"),
                    "model": s.get("model") or "",
                } for s in rows[:MAX_ROWS]],
            }

    # persistence, so a daemon restart keeps sessions and today's tallies (the reaper clears dead ones)
    def set_usage(self, account: str, items: list[dict]) -> None:
        """Display items from the usage endpoint; replaces what the account had."""
        with self.lock:
            old = (self.usage.get(account) or {}).get("items")
            self.usage[account] = {"items": items, "at": self.clock()}
            if items != old:
                self._bump(account)

    def _usage_items(self, account: str, now: float) -> list[dict]:
        """Fresh endpoint items, else the status line's 5 h / 7 d; windows already reset dropped."""
        u = self.usage.get(account)
        if u and now - u["at"] < USAGE_FRESH_S:
            items = u["items"]
        else:
            rl = self.limits.get(account) or {}
            items = [{"kind": kind, "name": name, "pct": int(w["used_percentage"]),
                      "resets_at": w.get("resets_at"), "sev": "normal", "note": ""}
                     for key, kind, name in (("five_hour", "session", "5 hour"), ("seven_day", "weekly_all", "7 day"))
                     if (w := rl.get(key)) and w.get("used_percentage") is not None]
        return [it for it in items if not it["resets_at"] or it["resets_at"] > now]

    def dump(self) -> dict:
        with self.lock:
            self.dirty = False
            return {"sessions": self.sessions, "limits": self.limits, "usage": self.usage, "today": self.today,
                    "version": self.version}

    def load(self, data: dict) -> None:
        with self.lock:
            self.sessions = data.get("sessions", {})
            self.limits = data.get("limits", {})
            self.usage = data.get("usage", {})
            self.today = data.get("today", {})
            self.version.update(data.get("version", {}))


# --------------------------------------------------------------------------
# config
# --------------------------------------------------------------------------
def load_config() -> dict:
    APP_DIR.mkdir(parents=True, exist_ok=True)
    path = APP_DIR / "config.json"
    if path.exists():
        return json.loads(path.read_text())
    cfg = {"token": secrets.token_urlsafe(18)}
    path.write_text(json.dumps(cfg, indent=2))
    path.chmod(0o600)
    return cfg


def use_accounts(accounts: dict) -> None:
    """Swap in config.json's accounts, in place so every holder of ACCOUNTS sees them."""
    for name, acct in accounts.items():
        missing = {"label", "color", "config_dir"} - set(acct)
        if missing:
            raise SystemExit(f"config.json account {name!r} is missing {', '.join(sorted(missing))}")
    ACCOUNTS.clear()
    ACCOUNTS.update({name: dict(acct) for name, acct in accounts.items()})


def save_state(board: Board) -> None:
    tmp = APP_DIR / "state.json.tmp"
    tmp.write_text(json.dumps(board.dump()))
    tmp.replace(APP_DIR / "state.json")


# --------------------------------------------------------------------------
# http
# --------------------------------------------------------------------------
class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError, TimeoutError)):
            return  # a stick dropped the connection mid-response; it polls again in 2 s
        super().handle_error(request, client_address)

    def __init__(self, addr, board: Board, token: str, trust_local: bool = True):
        super().__init__(addr, Handler)
        self.board = board
        self.token = token
        self.trust_local = trust_local
        self.sticks: dict[str, dict] = {}


class Handler(BaseHTTPRequestHandler):
    server: Server

    def log_message(self, fmt, *args):  # quiet; launchd log only gets errors
        pass

    def _local(self) -> bool:
        return self.server.trust_local and self.client_address[0] in ("127.0.0.1", "::1")

    def _send(self, code: int, body: bytes = b"", ctype: str = "application/json") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        url = urlparse(self.path)
        if not self._local():
            return self._send(403)
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        except (ValueError, json.JSONDecodeError):
            return self._send(400)
        account = (parse_qs(url.query).get("account") or [""])[0]
        try:
            ppid = int(self.headers.get("X-Tally-PPID") or 0) or None
        except ValueError:
            ppid = None
        if url.path == "/event":
            self.server.board.apply_event(account, body, ppid)
        elif url.path == "/status":
            self.server.board.apply_status(account, body, ppid)
        else:
            return self._send(404)
        self._send(204)

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/health":
            sticks = self.server.sticks if self._local() else {}
            return self._send(200, json.dumps({"ok": True, "sticks": sticks}).encode())
        if url.path == "/accounts" and self._local():
            return self._send(200, json.dumps(list(ACCOUNTS)).encode())
        if url.path == "/" and self._local():
            return self._send(200, (HERE / "preview.html").read_bytes(), "text/html; charset=utf-8")
        if url.path.startswith("/board/"):
            account = url.path.removeprefix("/board/")
            token = (parse_qs(url.query).get("token") or [""])[0]
            if not (self._local() or secrets.compare_digest(token, self.server.token)):
                return self._send(403)
            if account not in ACCOUNTS:
                return self._send(404)
            if not self._local():  # remember where each stick polls from, for /screen.bmp
                self.server.sticks[account] = {"ip": self.client_address[0], "seen": int(time.time())}
            return self._send(200, json.dumps(self.server.board.board(account)).encode())
        self._send(404)


def usage_loop(board: Board, fetch=fetch_usage, sleep=time.sleep, rounds: int | None = None) -> None:
    """Every USAGE_EVERY_S, refresh plan usage for every account. Logs each new
    error once (never the token); the last figures stay until they go stale."""
    last_err: dict[str, str] = {}
    n = 0
    while rounds is None or n < rounds:
        n += 1
        for account, config_dir in [(a, v["config_dir"]) for a, v in ACCOUNTS.items()]:
            try:
                board.set_usage(account, usage_items(fetch(keychain_service(config_dir))))
                if last_err.pop(account, None):
                    print(f"usage {account}: ok again", file=sys.stderr, flush=True)
            except Exception as e:  # noqa: BLE001 - any failure just skips this round
                msg = f"{type(e).__name__}: {e}"[:200]
                if last_err.get(account) != msg:
                    last_err[account] = msg
                    print(f"usage {account}: {msg}", file=sys.stderr, flush=True)
        if rounds is None or n < rounds:
            sleep(USAGE_EVERY_S)


def main() -> None:
    cfg = load_config()
    use_accounts(cfg.get("accounts") or DEFAULT_ACCOUNTS)
    if sys.argv[1:] == ["--accounts"]:  # for install.sh: one "name<TAB>config dir" line each
        for name, acct in ACCOUNTS.items():
            print(f"{name}\t{Path(acct['config_dir']).expanduser()}")
        return
    board = Board()
    state = APP_DIR / "state.json"
    if state.exists():
        try:
            board.load(json.loads(state.read_text()))
        except (ValueError, OSError):
            pass
    board.reap()
    srv = Server(("0.0.0.0", PORT), board, cfg["token"])

    def housekeeping():
        while True:
            time.sleep(15)
            board.reap()
            if board.dirty:
                save_state(board)

    threading.Thread(target=housekeeping, daemon=True).start()
    threading.Thread(target=usage_loop, args=(board,), daemon=True).start()
    print(f"cc-tally listening on :{PORT}", file=sys.stderr, flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
