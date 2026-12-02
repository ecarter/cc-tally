#!/bin/bash
# One-time setup on this Mac. Safe to re-run: every step checks before it changes anything.
#   1. Install + start the daemon LaunchAgent (port 8475).
#   2. In each account's settings.json (`daemon/tally.py --accounts` lists the accounts and their
#      Claude config dirs): remove the old cc-buddy-bridge hooks and add tally-hook (async) with
#      that account's name. Backs up each file first.
#   3. Teach the shared status line to forward plan usage to the daemon.
#   4. Retire the cc-buddy-bridge daemon and the Rollcall publisher LaunchAgents (plists kept).
set -euo pipefail
REPO="$(cd "$(dirname "$0")" && pwd)"
PY3=/opt/homebrew/bin/python3
ACCOUNTS="$("$PY3" "$REPO/daemon/tally.py" --accounts)"  # name<TAB>config dir, first is the default
AGENTS="$HOME/Library/LaunchAgents"
PLIST="$AGENTS/com.ecarter.cc-tally.plist"
STAMP="$(date +%Y%m%d-%H%M%S)"

echo "== 1. daemon LaunchAgent"
sed "s#REPO#$REPO#" "$REPO/launchd/com.ecarter.cc-tally.plist.example" > "$PLIST"
plutil -lint "$PLIST" >/dev/null
launchctl unload "$PLIST" 2>/dev/null || true
launchctl load -w "$PLIST"
for _ in 1 2 3 4 5 6 7 8 9 10; do
  curl -sf -m 1 http://127.0.0.1:8475/health >/dev/null && break
  sleep 0.5
done
curl -sf -m 1 http://127.0.0.1:8475/health >/dev/null || { echo "daemon did not come up; see /tmp/cc-tally.log"; exit 1; }
echo "daemon up on :8475"

echo "== 2. hooks"
while IFS=$'\t' read -r acct dir; do
  settings="$dir/settings.json"
  [ -f "$settings" ] || { echo "skip $settings (missing)"; continue; }
  cp "$settings" "$settings.cc-tally-backup-$STAMP"
  "$PY3" - "$settings" "$REPO/hook/tally-hook $acct" <<'PY'
import json, sys
path, command = sys.argv[1], sys.argv[2]
raw = open(path).read()
data = json.loads(raw)
hooks = data.setdefault("hooks", {})
removed = added = 0
for event, groups in list(hooks.items()):
    kept = []
    for g in groups:
        before = len(g.get("hooks", []))
        g["hooks"] = [h for h in g.get("hooks", []) if "cc_buddy_bridge" not in h.get("command", "")]
        removed += before - len(g["hooks"])
        if g["hooks"]:
            kept.append(g)
    hooks[event] = kept
for event in ("SessionStart", "SessionEnd", "UserPromptSubmit", "PreToolUse", "PostToolUse",
              "PermissionRequest", "Notification", "Stop", "StopFailure"):
    groups = hooks.setdefault(event, [])
    if any("tally-hook" in h.get("command", "") for g in groups for h in g.get("hooks", [])):
        continue
    groups.append({"hooks": [{"type": "command", "command": command, "async": True, "timeout": 5}]})
    added += 1
with open(path, "w") as f:
    f.write(json.dumps(data, indent=2, ensure_ascii=False) + ("\n" if raw.endswith("\n") else ""))
print(f"{path}: removed {removed} cc-buddy-bridge hooks, added tally-hook to {added} events")
PY
done <<< "$ACCOUNTS"

echo "== 3. status line"
SL="$HOME/.claude/statusline-command.sh"
if grep -q "cc-tally" "$SL"; then
  echo "status line already forwards to cc-tally"
else
  cp "$SL" "$SL.cc-tally-backup-$STAMP"
  "$PY3" - "$SL" "$ACCOUNTS" <<'PY'
import sys
path, accounts = sys.argv[1], [line.split("\t") for line in sys.argv[2].splitlines()]
# The status line knows its config dir as $cfg; match the other accounts' dirs, default to the first.
arms = [f"*/{d.rsplit('/', 1)[-1]}) tally_acct={a} ;;" for a, d in accounts[1:]]
case = " ".join(arms + [f"*) tally_acct={accounts[0][0]} ;;"])
src = open(path).read()
anchor = 'esac\n'
feed = f'''
# Forward to cc-tally (desk sticks); backgrounded so it never delays the status line.
case "$cfg" in {case} esac
printf '%s' "$input" | curl -s -m 1 -o /dev/null -X POST -H "X-Tally-PPID: $PPID" --data-binary @- \\
  "http://127.0.0.1:8475/status?account=$tally_acct" >/dev/null 2>&1 &
'''
i = src.index(anchor) + len(anchor)
open(path, "w").write(src[:i] + feed + src[i:])
print(f"{path}: added cc-tally feed")
PY
fi

echo "== 4. retire old agents"
for label in com.github.cc-buddy-bridge.daemon com.ecarter.rollcall-publisher; do
  p="$AGENTS/$label.plist"
  # Ask for the label directly: `launchctl list | grep -q` breaks the pipe, which pipefail reads as a miss.
  if launchctl list "$label" >/dev/null 2>&1; then
    launchctl unload -w "$p" && echo "unloaded $label"
  else
    echo "$label not loaded"
  fi
done

echo "== done. Restart Claude Code sessions (or open /hooks) so they pick up the new hooks."
