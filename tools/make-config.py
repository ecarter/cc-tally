#!/usr/bin/env python3
"""Write firmware/cc_tally/config.h from the example, filling in secrets without printing them.

WiFi credentials come from another sketch's config.h (default: mesh-rollcall's), the token from
the daemon's config.json, the two account names from its "accounts" (personal and work when it
has none), and the host from this Mac's en0 address.
Usage: tools/make-config.py [--wifi-from PATH]
"""
import argparse
import json
import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SKETCH = REPO / "firmware" / "cc_tally"
APP_CONFIG = Path.home() / "Library/Application Support/cc-tally/config.json"


def define(text: str, name: str) -> str:
    m = re.search(rf'^#define\s+{name}\s+"([^"]*)"', text, re.M)
    if not m or not m.group(1):
        raise SystemExit(f"{name} not found in the WiFi source file")
    return m.group(1)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--wifi-from", default=str(Path.home() / "src/mesh-rollcall/firmware/rollcall/config.h"))
    args = ap.parse_args()

    wifi = Path(args.wifi_from).read_text()
    ssid, password = define(wifi, "WIFI_SSID"), define(wifi, "WIFI_PASS")
    if not APP_CONFIG.exists():
        raise SystemExit("daemon config not found; start the daemon once (install.sh) first")
    app = json.loads(APP_CONFIG.read_text())
    token = app["token"]
    names = list(app.get("accounts") or ["personal", "work"])
    account_a, account_b = (names + names)[:2]  # one account: the stick never switches
    host = subprocess.run(["ipconfig", "getifaddr", "en0"], capture_output=True, text=True).stdout.strip()
    if not host:
        raise SystemExit("no en0 address; is the Mac on the LAN?")

    out = (SKETCH / "config.example.h").read_text()
    for name, value in (("WIFI_SSID", ssid), ("WIFI_PASS", password),
                        ("TALLY_HOST", host), ("TALLY_TOKEN", token),
                        ("ACCOUNT_A", account_a), ("ACCOUNT_B", account_b)):
        out = re.sub(rf'^(#define\s+{name}\s+)"[^"]*"', lambda m: f'{m.group(1)}"{value}"', out, flags=re.M)
    path = SKETCH / "config.h"
    path.write_text(out)
    path.chmod(0o600)
    print(f"wrote {path} (host {host}, accounts {account_a} and {account_b}; WiFi and token filled, not shown)")


if __name__ == "__main__":
    main()
