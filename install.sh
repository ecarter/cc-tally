#!/bin/bash
# One-time setup on this Mac. Safe to re-run: every step checks before it changes anything.
#   1. Install + start the daemon LaunchAgent (port 8475). Its label is local.cc-tally; set another
#      with CC_TALLY_LABEL, or in an ignored file named .label.
#   2. In each account's settings.json (`daemon/tally.py --accounts` lists the accounts and their
#      Claude config dirs): add tally-hook (async) with that account's name. Backs up each file first.
#   3. Teach the status line script, when there is one, to forward plan usage to the daemon.
set -euo pipefail
REPO="$(cd "$(dirname "$0")" && pwd)"
PY3=/opt/homebrew/bin/python3
ACCOUNTS="$("$PY3" "$REPO/daemon/tally.py" --accounts)"  # name<TAB>config dir, first is the default
AGENTS="$HOME/Library/LaunchAgents"
LABEL="${CC_TALLY_LABEL:-$(cat "$REPO/.label" 2>/dev/null || echo local.cc-tally)}"
PLIST="$AGENTS/$LABEL.plist"
STAMP="$(date +%Y%m%d-%H%M%S)"

echo "== 1. daemon LaunchAgent"
sed -e "s#REPO#$REPO#" -e "s#local\.cc-tally#$LABEL#" "$REPO/launchd/local.cc-tally.plist.example" > "$PLIST"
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
added = 0
for event in ("SessionStart", "SessionEnd", "UserPromptSubmit", "PreToolUse", "PostToolUse",
              "PermissionRequest", "Notification", "Stop", "StopFailure"):
    groups = hooks.setdefault(event, [])
    if any("tally-hook" in h.get("command", "") for g in groups for h in g.get("hooks", [])):
        continue
    groups.append({"hooks": [{"type": "command", "command": command, "async": True, "timeout": 5}]})
    added += 1
with open(path, "w") as f:
    f.write(json.dumps(data, indent=2, ensure_ascii=False) + ("\n" if raw.endswith("\n") else ""))
print(f"{path}: added tally-hook to {added} events")
PY
done <<< "$ACCOUNTS"

echo "== 3. status line"
SL="$HOME/.claude/statusline-command.sh"
if [ ! -f "$SL" ]; then
  echo "skip: no $SL (optional; see \"Status line\" in the README)"
elif grep -q "cc-tally" "$SL"; then
  echo "status line already forwards to cc-tally"
else
  "$PY3" - "$SL" "$ACCOUNTS" "$SL.cc-tally-backup-$STAMP" <<'PY'
import re, shlex, shutil, subprocess, sys
path, accounts, backup = sys.argv[1], [line.split("\t") for line in sys.argv[2].splitlines()], sys.argv[3]
src = open(path).read()
# The script has to read its stdin into $input, as Claude Code's own examples do.
m = re.search(r'^input=("?)(?:\$\(cat\)|`cat`)\1[ \t]*\n', src, re.M)
if not m:
    print(f'skip: {path} has no line input=$(cat) to add the feed after (see "Status line" in the README)')
    sys.exit()
# Match the other accounts' config dirs by name; anything else is the first account.
arms = [f"*/{shlex.quote(d.rstrip('/').rsplit('/', 1)[-1])}) tally_acct={shlex.quote(a)} ;;" for a, d in accounts[1:]]
case = " ".join(arms + [f"*) tally_acct={shlex.quote(accounts[0][0])} ;;"])
feed = f"""
# Forward to cc-tally (desk sticks); backgrounded so it never delays the status line.
case "${{CLAUDE_CONFIG_DIR:-$HOME/.claude}}" in {case} esac
printf '%s' "$input" | curl -s -m 1 -o /dev/null -X POST -H "X-Tally-PPID: $PPID" --data-binary @- \\
  "http://127.0.0.1:8475/status?account=$tally_acct" >/dev/null 2>&1 &
"""
new = src[:m.end()] + feed + src[m.end():]
if subprocess.run(["bash", "-n"], input=new, text=True, capture_output=True).returncode:
    print(f"skip: adding the feed would break {path}; left unchanged")
    sys.exit()
shutil.copy2(path, backup)
open(path, "w").write(new)
print(f"{path}: added cc-tally feed")
PY
fi

echo "== done. Restart Claude Code sessions (or open /hooks) so they pick up the new hooks."
