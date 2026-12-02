"""Tests for the cc-tally daemon. Run: python3 -m unittest discover -s daemon"""
import json
import socket
import subprocess
import threading
import time
import unittest
import unittest.mock
import urllib.error
import urllib.request
from pathlib import Path

import tally

HOOK = Path(__file__).resolve().parent.parent / "hook" / "tally-hook"


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


def ev(name, sid="s1", **kw):
    return {"hook_event_name": name, "session_id": sid, "cwd": "/Users/x/src/my-project", **kw}


def make_board(alive=lambda pid: True):
    clock = Clock()
    return tally.Board(clock=clock, alive=alive, resolve=lambda ppid: (ppid, "terminal")), clock


def rows(board, account="personal"):
    return {r["id"]: r for r in board.board(account)["sessions"]}


class StateMachine(unittest.TestCase):
    def test_turn_cycle(self):
        b, _ = make_board()
        b.apply_event("personal", ev("SessionStart"))
        self.assertEqual(rows(b)["s1"]["state"], "turn")
        b.apply_event("personal", ev("UserPromptSubmit"))
        self.assertEqual(rows(b)["s1"]["state"], "working")
        b.apply_event("personal", ev("Stop"))
        self.assertEqual(rows(b)["s1"]["state"], "turn")
        b.apply_event("personal", ev("StopFailure", error="rate_limit"))
        self.assertEqual(rows(b)["s1"]["state"], "error")
        self.assertEqual(rows(b)["s1"]["detail"], "rate_limit")

    def test_permission_wait_survives_parallel_pretooluse(self):
        b, clock = make_board()
        b.apply_event("personal", ev("UserPromptSubmit"))
        b.apply_event("personal", ev("PermissionRequest", tool_name="Bash"))
        clock.t += 0.2
        b.apply_event("personal", ev("PreToolUse", tool_name="Read"))
        b.apply_event("personal", ev("PostToolUse", tool_name="Read"))
        self.assertEqual(rows(b)["s1"]["state"], "waiting")
        clock.t += 5
        b.apply_event("personal", ev("PostToolUse", tool_name="Bash"))
        self.assertEqual(rows(b)["s1"]["state"], "working")

    def test_late_pretooluse_means_answered(self):
        b, clock = make_board()
        b.apply_event("personal", ev("PermissionRequest", tool_name="Bash"))
        clock.t += 3
        b.apply_event("personal", ev("PreToolUse", tool_name="Edit"))
        self.assertEqual(rows(b)["s1"]["state"], "working")

    def test_question_tool_waits(self):
        b, _ = make_board()
        b.apply_event("personal", ev("PreToolUse", tool_name="AskUserQuestion"))
        r = rows(b)["s1"]
        self.assertEqual((r["state"], r["detail"]), ("waiting", "question"))
        b.apply_event("personal", ev("PostToolUse", tool_name="AskUserQuestion"))
        self.assertEqual(rows(b)["s1"]["state"], "working")

    def test_notification_types(self):
        b, _ = make_board()
        b.apply_event("personal", ev("Notification", notification_type="idle_prompt"))
        self.assertEqual(rows(b)["s1"]["state"], "turn")
        b.apply_event("personal", ev("Notification", notification_type="permission_prompt"))
        self.assertEqual(rows(b)["s1"]["state"], "waiting")

    def test_session_end_removes(self):
        b, _ = make_board()
        b.apply_event("personal", ev("UserPromptSubmit"))
        v = b.board("personal")["v"]
        b.apply_event("personal", ev("SessionEnd", reason="other"))
        self.assertEqual(rows(b), {})
        self.assertGreater(b.board("personal")["v"], v)

    def test_unknown_account_ignored(self):
        b, _ = make_board()
        b.apply_event("nobody", ev("UserPromptSubmit"))
        self.assertEqual(b.sessions, {})

    def test_sort_waiting_first_oldest_wait_first(self):
        b, clock = make_board()
        b.apply_event("personal", ev("UserPromptSubmit", sid="work"))
        b.apply_event("personal", ev("PermissionRequest", sid="old", tool_name="Bash"))
        clock.t += 10
        b.apply_event("personal", ev("PermissionRequest", sid="new", tool_name="Bash"))
        ids = [r["id"] for r in b.board("personal")["sessions"]]
        self.assertEqual(ids, ["old", "new", "work"])
        self.assertEqual(b.board("personal")["counts"]["waiting"], 2)


class AccountSplit(unittest.TestCase):
    def test_board_only_has_own_account(self):
        b, _ = make_board()
        b.apply_event("personal", ev("UserPromptSubmit", sid="p1"))
        b.apply_event("work", ev("UserPromptSubmit", sid="c1"))
        self.assertEqual(set(rows(b, "work")), {"c1"})
        self.assertEqual(set(rows(b, "personal")), {"p1"})


class ConfigAccounts(unittest.TestCase):
    def setUp(self):
        self.saved = {name: dict(acct) for name, acct in tally.ACCOUNTS.items()}

    def tearDown(self):
        tally.ACCOUNTS.clear()
        tally.ACCOUNTS.update(self.saved)

    def test_config_accounts_replace_the_defaults(self):
        tally.use_accounts({"home": {"label": "Home", "color": "#ffffff", "config_dir": "~/.claude"}})
        self.assertEqual(list(tally.ACCOUNTS), ["home"])
        b, _ = make_board()
        b.apply_event("home", ev("UserPromptSubmit", sid="h1"))
        b.apply_event("personal", ev("UserPromptSubmit", sid="p1"))  # no longer an account
        self.assertEqual(set(rows(b, "home")), {"h1"})
        self.assertEqual(b.board("home")["label"], "Home")

    def test_incomplete_account_is_refused_and_changes_nothing(self):
        with self.assertRaises(SystemExit):
            tally.use_accounts({"home": {"label": "Home", "color": "#ffffff"}})
        self.assertEqual(list(tally.ACCOUNTS), ["personal", "work"])


class Reaper(unittest.TestCase):
    def test_dead_process_dropped(self):
        alive = {"pid": True}
        b, _ = make_board(alive=lambda pid: alive["pid"])
        b.apply_event("personal", ev("UserPromptSubmit"), ppid=4242)
        b.reap()
        self.assertIn("s1", rows(b))
        alive["pid"] = False
        b.reap()
        self.assertEqual(rows(b), {})

    def test_orphan_without_pid_expires(self):
        b, clock = make_board()
        b.resolve = lambda ppid: (None, None)
        b.apply_event("personal", ev("Stop"), ppid=1)
        clock.t += tally.ORPHAN_TTL_S - 1
        b.reap()
        self.assertIn("s1", rows(b))
        clock.t += 2
        b.reap()
        self.assertEqual(rows(b), {})


class Labels(unittest.TestCase):
    def test_labels(self):
        home = str(Path.home())
        self.assertEqual(tally.label_for(home), "~")
        self.assertEqual(tally.label_for("/Users/x/src/my-project"), "my-project")
        self.assertEqual(tally.label_for("/Users/x/apps/.worktrees/feature-x/src"), "feature-x")
        self.assertEqual(tally.label_for("/Users/x/src/a", title="Fix login"), "Fix login")
        self.assertEqual(tally.label_for(home, first="check the logs"), "check the logs")
        self.assertEqual(tally.label_for("/Users/x/src/a", first="check the logs"), "a")

    def test_gist(self):
        self.assertEqual(tally.gist("Why isn't the red stick working?"), "Why isn't the red")
        self.assertEqual(tally.gist("<ide_selection>lots\nof code</ide_selection>\n  fix   this"), "fix this")
        self.assertEqual(tally.gist("supercalifragilisticexpialidocious"), "supercalifragilistic")
        self.assertEqual(tally.gist(""), "")

    def test_home_session_named_by_first_prompt(self):
        b, _ = make_board()
        home = str(Path.home())
        b.apply_event("personal", ev("UserPromptSubmit", cwd=home, prompt="Uninstall problem extension"))
        b.apply_event("personal", ev("UserPromptSubmit", cwd=home, prompt="Continue"))
        self.assertEqual(rows(b)["s1"]["label"], "Uninstall problem")

    def test_title_from_transcript(self):
        import tempfile
        b, _ = make_board()
        with tempfile.TemporaryDirectory() as d:
            tp = Path(d) / "t.jsonl"
            tp.write_text('{"type":"user","message":"hi"}\n')
            b.apply_event("personal", ev("UserPromptSubmit", prompt="fix it", transcript_path=str(tp)))
            self.assertEqual(rows(b)["s1"]["label"], "my-project")  # no title yet: folder
            with tp.open("a") as f:
                f.write('{"type":"ai-title","aiTitle":"M5Stack mechanic button mapping"}\n')
                f.write('{"type":"ai-title","aiTitle":"Half writ')  # unfinished line is not read
            b.apply_event("personal", ev("PreToolUse", tool_name="Read"))
            self.assertEqual(rows(b)["s1"]["label"], "M5Stack mechanic button mapping")
            with tp.open("a") as f:
                f.write('ten"}\n{"type":"custom-title","customTitle":"Stick buttons"}\n')
            b.apply_status("personal", {"session_id": "s1", "transcript_path": str(tp)})
            self.assertEqual(rows(b)["s1"]["label"], "Stick buttons")  # a rename wins
            with tp.open("a") as f:
                f.write('{"type":"ai-title","aiTitle":"Later automatic title"}\n')
            b.apply_event("personal", ev("Stop"))
            self.assertEqual(rows(b)["s1"]["label"], "Stick buttons")
            tp.unlink()  # a missing transcript keeps the last titles
            b.apply_event("personal", ev("Stop"))
            self.assertEqual(rows(b)["s1"]["label"], "Stick buttons")


class Limits(unittest.TestCase):
    def test_limits_and_expiry(self):
        b, clock = make_board()
        b.apply_status("personal", {"session_id": "s1", "rate_limits": {
            "five_hour": {"used_percentage": 62.4, "resets_at": clock.t + 100},
            "seven_day": {"used_percentage": 11, "resets_at": clock.t + 9000}}})
        self.assertEqual(b.board("personal")["limits"], {"5h": 62, "7d": 11})
        self.assertEqual(b.board("work")["limits"], {})
        clock.t += 200
        self.assertEqual(b.board("personal")["limits"], {"7d": 11})

    def test_usage_endpoint(self):
        from datetime import datetime, timezone
        b, clock = make_board()
        iso = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat()
        reply = {
            "five_hour": {"utilization": 1.0, "resets_at": iso(clock.t + 600)},
            "limits": [
                {"kind": "session", "group": "session", "percent": 1, "severity": "normal",
                 "resets_at": iso(clock.t + 600), "scope": None},
                {"kind": "weekly_all", "group": "weekly", "percent": 21, "severity": "normal",
                 "resets_at": iso(clock.t + 9000), "scope": None},
                {"kind": "weekly_scoped", "group": "weekly", "percent": 87, "severity": "warning",
                 "resets_at": iso(clock.t + 9000), "scope": {"model": {"id": None, "display_name": "Fable"}}},
            ],
            "spend": {"enabled": True, "percent": 12, "severity": "normal",
                      "used": {"amount_minor": 237, "currency": "USD", "exponent": 2},
                      "limit": {"amount_minor": 2000, "currency": "USD", "exponent": 2}},
        }
        calls = []
        def fetch(service):
            calls.append(service)
            return reply
        # A stale status line window gives way to the endpoint.
        b.apply_status("personal", {"session_id": "s1", "rate_limits": {
            "five_hour": {"used_percentage": 90, "resets_at": clock.t + 100}}})
        with unittest.mock.patch.dict(tally.ACCOUNTS, {"personal": tally.DEFAULT_ACCOUNTS["personal"]}, clear=True):
            tally.usage_loop(b, fetch=fetch, sleep=lambda s: None, rounds=1)
        self.assertEqual(calls, ["Claude Code-credentials"])
        out = b.board("personal")
        self.assertEqual(out["limits"], {"5h": 1, "7d": 21})
        self.assertEqual([(u["name"], u["pct"], u["sev"], u["note"], u["reset"]) for u in out["usage"]], [
            ("5 hour", 1, "normal", "", 600),
            ("7 day", 21, "normal", "", 9000),
            ("7 day Fable", 87, "warning", "", 9000),
            ("credits", 12, "normal", "$2.37 of $20.00", None),
        ])
        self.assertEqual(b.board("work")["usage"], [])
        clock.t += 700  # the 5 hour window reset: its stale figure goes
        self.assertEqual([u["name"] for u in b.board("personal")["usage"]], ["7 day", "7 day Fable", "credits"])
        clock.t += tally.USAGE_FRESH_S  # endpoint silent too long: back to the status line (expired)
        self.assertEqual(b.board("personal")["usage"], [])

    def test_keychain_service(self):
        self.assertEqual(tally.keychain_service("~/.claude"), "Claude Code-credentials")
        self.assertEqual(tally.keychain_service(str(Path.home() / ".claude-work")),
                         "Claude Code-credentials-" + __import__("hashlib").sha256(
                             str(Path.home() / ".claude-work").encode()).hexdigest()[:8])

    def test_status_line_fallback_items(self):
        b, clock = make_board()
        b.apply_status("work", {"session_id": "s1", "rate_limits": {
            "five_hour": {"used_percentage": 62.4, "resets_at": clock.t + 100}}})
        self.assertEqual([(u["name"], u["pct"], u["reset"]) for u in b.board("work")["usage"]],
                         [("5 hour", 62, 100)])

    def test_usage_failure_keeps_last_figures(self):
        b, clock = make_board()
        b.set_usage("personal", [{"kind": "weekly_all", "name": "7 day", "pct": 30,
                                  "resets_at": clock.t + 999, "sev": "normal", "note": ""}])
        def fail(service):
            raise RuntimeError("keychain item unreadable")
        import io, contextlib
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            tally.usage_loop(b, fetch=fail, sleep=lambda s: None, rounds=3)
        self.assertEqual(b.board("personal")["limits"], {"7d": 30})
        self.assertEqual(err.getvalue().count("keychain item unreadable"), 2)  # once per account


class Today(unittest.TestCase):
    def test_tallies(self):
        b, clock = make_board()
        b.apply_event("personal", ev("UserPromptSubmit", sid="a"))
        b.apply_event("personal", ev("UserPromptSubmit", sid="a"))
        b.apply_event("personal", ev("PermissionRequest", sid="a", tool_name="Bash"))
        clock.t += 120
        b.apply_event("personal", ev("PostToolUse", sid="a", tool_name="Bash"))
        b.apply_event("personal", ev("PermissionRequest", sid="b", tool_name="Bash"))
        clock.t += 30
        b.apply_event("personal", ev("StopFailure", sid="b", error="rate_limit"))
        t = b.board("personal")["today"]
        self.assertEqual(t, {"sessions": 2, "prompts": 2, "wait_s": 150, "longest_wait_s": 120, "errors": 1})
        self.assertEqual(b.board("work")["today"]["sessions"], 0)

    def test_unused_session_not_counted(self):
        b, _ = make_board()
        for sid in ("a", "b", "c"):  # an editor restart reopening three panels
            b.apply_event("personal", ev("SessionStart", sid=sid, source="startup"))
        b.apply_event("personal", ev("Notification", sid="b", notification_type="idle_prompt"))
        self.assertEqual(len(rows(b)), 3)
        self.assertEqual(b.board("personal")["today"]["sessions"], 0)
        b.apply_event("personal", ev("UserPromptSubmit", sid="c"))
        self.assertEqual(b.board("personal")["today"]["sessions"], 1)

    def test_open_wait_counts_and_ended_session_keeps_it(self):
        b, clock = make_board()
        b.apply_event("personal", ev("PermissionRequest", tool_name="Bash"))
        clock.t += 300
        self.assertEqual(b.board("personal")["today"]["longest_wait_s"], 300)
        b.apply_event("personal", ev("SessionEnd", reason="other"))
        self.assertEqual(b.board("personal")["today"]["wait_s"], 300)

    def test_new_day_starts_at_zero(self):
        b, clock = make_board()
        b.apply_event("personal", ev("UserPromptSubmit"))
        clock.t += 86400
        t = b.board("personal")["today"]
        self.assertEqual((t["sessions"], t["prompts"]), (0, 0))

    def test_status_context_and_old_state(self):
        b, _ = make_board()
        b.load({"sessions": {"s1": {"id": "s1", "account": "personal", "cwd": "/x/y", "state": "turn",
                                    "since": 0, "last": 0, "detail": "", "title": None,
                                    "pid": None, "surface": None, "pending": None}}})
        b.apply_status("personal", {"session_id": "s1", "context_window": {"used_percentage": 43.7},
                                    "model": {"display_name": "Opus 5.5"}})
        r = rows(b)["s1"]
        self.assertEqual((r["ctx"], r["model"]), (43, "Opus 5.5"))


class Headless(unittest.TestCase):
    def test_headless_run_leaves_no_trace(self):
        b, _ = make_board()
        b.resolve = lambda ppid: (ppid, "headless")
        for name in ("SessionStart", "UserPromptSubmit", "PreToolUse", "PermissionRequest", "Stop"):
            b.apply_event("personal", ev(name, tool_name="Bash"), ppid=777)
        b.apply_status("personal", {"session_id": "s1", "rate_limits": None})
        self.assertEqual(rows(b), {})
        t = b.board("personal")["today"]
        self.assertEqual((t["sessions"], t["prompts"], t["wait_s"]), (0, 0, 0))
        b.apply_event("personal", ev("SessionEnd"), ppid=777)
        self.assertEqual(b.headless, {})

    def test_headless_args_pattern(self):
        cases = {
            "/x/claude -p Reply with the single word ok.": True,
            "/x/claude --print --model opus": True,
            "/x/native-binary/claude --output-format stream-json --verbose --input-format stream-json": False,
            "claude --channels plugin:telegram@claude-plugins-official": False,
            "claude --permission-mode plan": False,
        }
        for args, want in cases.items():
            self.assertEqual(bool(tally.HEADLESS_ARGS.search(args)), want, args)


class Http(unittest.TestCase):
    """The LAN path: no token, no board; a token for one account never leaks the other."""

    def setUp(self):
        self.board, _ = make_board()
        self.board.apply_event("personal", ev("UserPromptSubmit", sid="p1"))
        self.board.apply_event("work", ev("UserPromptSubmit", sid="c1"))
        self.srv = tally.Server(("127.0.0.1", 0), self.board, "secret-token", trust_local=False)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def get(self, path):
        return urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=3)

    def test_requires_token(self):
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.get("/board/work")
        self.assertEqual(cm.exception.code, 403)
        with self.assertRaises(urllib.error.HTTPError):
            self.get("/board/work?token=wrong")

    def test_account_list_is_local_only(self):
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.get("/accounts")
        self.assertEqual(cm.exception.code, 404)

    def test_token_board_is_one_account(self):
        data = json.load(self.get("/board/work?token=secret-token"))
        self.assertEqual([r["id"] for r in data["sessions"]], ["c1"])
        self.assertEqual(data["label"], "Work")

    def test_events_rejected_from_lan(self):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/event?account=work",
                                     data=b"{}", method="POST")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=3)
        self.assertEqual(cm.exception.code, 403)


class Hook(unittest.TestCase):
    def test_hook_fast_and_silent_when_daemon_down(self):
        with socket.socket() as s:  # a port nothing listens on
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        payload = json.dumps(ev("Stop")).encode()
        times = []
        for _ in range(5):
            t0 = time.perf_counter()
            p = subprocess.run([str(HOOK), "personal"], input=payload, capture_output=True,
                               env={"PATH": "/usr/bin:/bin", "CC_TALLY_PORT": str(port)})
            times.append(time.perf_counter() - t0)
            self.assertEqual(p.returncode, 0)
            self.assertEqual(p.stdout + p.stderr, b"")
        self.assertLess(min(times), 0.05, f"hook took {min(times) * 1000:.0f} ms")


if __name__ == "__main__":
    unittest.main()
