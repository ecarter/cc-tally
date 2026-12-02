#!/usr/bin/env python3
"""Write firmware/cc_tally/config.h from the example, filling in secrets without printing them.

WiFi credentials come from --wifi-from (any file with WIFI_SSID and WIFI_PASS #defines), else
from the config.h already there, else this asks for them. The token comes from the daemon's
config.json, the two account names from its "accounts" (personal and work when it has none),
and the host from this Mac's en0 address.
Usage: tools/make-config.py [--wifi-from PATH]
"""
from __future__ import annotations

import argparse
import getpass
import json
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SKETCH = REPO / "firmware" / "cc_tally"
APP_CONFIG = Path.home() / "Library/Application Support/cc-tally/config.json"


def define(text: str, name: str) -> str:
    """The value of a string #define, still escaped as C."""
    m = re.search(rf'^#define\s+{name}\s+"((?:[^"\\\n]|\\.)*)"', text, re.M)
    if not m or not m.group(1):
        raise SystemExit(f"{name} not found in the WiFi source file")
    return m.group(1)


def c_string(value: str) -> str:
    if any(ord(ch) < 32 for ch in value):
        raise SystemExit("WiFi names and passwords can't contain control characters")
    return value.replace("\\", "\\\\").replace('"', '\\"')


def wifi_credentials(source: str | None, example: str) -> tuple[str, str, str]:
    """(ssid, password, where they came from), escaped for a #define."""
    if source:
        path = Path(source).expanduser()
        if not path.is_file():
            raise SystemExit(f"{path} not found")
        text = path.read_text()
        return define(text, "WIFI_SSID"), define(text, "WIFI_PASS"), str(path)
    current = SKETCH / "config.h"
    if current.exists():
        text = current.read_text()
        ssid, password = define(text, "WIFI_SSID"), define(text, "WIFI_PASS")
        if (ssid, password) != (define(example, "WIFI_SSID"), define(example, "WIFI_PASS")):
            return ssid, password, "the existing config.h"
    if not sys.stdin.isatty():
        raise SystemExit("no WiFi credentials: run this in a terminal to type them, or pass --wifi-from PATH")
    ssid = input("WiFi network (2.4 GHz): ").strip()
    password = getpass.getpass("WiFi password (not shown): ")
    if not ssid or not password:
        raise SystemExit("the WiFi network and password can't be empty")
    return c_string(ssid), c_string(password), "your answers"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--wifi-from", metavar="PATH", help="file with WIFI_SSID and WIFI_PASS #defines")
    args = ap.parse_args()

    example = (SKETCH / "config.example.h").read_text()
    if not APP_CONFIG.exists():
        raise SystemExit("daemon config not found; start the daemon once (install.sh) first")
    app = json.loads(APP_CONFIG.read_text())
    token = app["token"]
    names = list(app.get("accounts") or ["personal", "work"])
    account_a, account_b = (names + names)[:2]  # one account: the stick never switches
    host = subprocess.run(["ipconfig", "getifaddr", "en0"], capture_output=True, text=True).stdout.strip()
    if not host:
        raise SystemExit("no en0 address; is the Mac on the LAN?")

    ssid, password, wifi_from = wifi_credentials(args.wifi_from, example)

    out = example
    for name, value in (("WIFI_SSID", ssid), ("WIFI_PASS", password),
                        ("TALLY_HOST", host), ("TALLY_TOKEN", token),
                        ("ACCOUNT_A", account_a), ("ACCOUNT_B", account_b)):
        out = re.sub(rf'^(#define\s+{name}\s+)"[^"]*"', lambda m: f'{m.group(1)}"{value}"', out, flags=re.M)
    path = SKETCH / "config.h"
    path.write_text(out)
    path.chmod(0o600)
    print(f"wrote {path} (host {host}, accounts {account_a} and {account_b}; WiFi from {wifi_from}; WiFi and token not shown)")


if __name__ == "__main__":
    main()
