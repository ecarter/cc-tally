// Copy to config.h (gitignored) and fill in. tools/make-config.py does this for you.
#pragma once

#define WIFI_SSID      "your-ssid"
#define WIFI_PASS      "your-password"

// The Mac running daemon/tally.py, and the token from
// ~/Library/Application Support/cc-tally/config.json
#define TALLY_HOST     "your-mac-ip"  // LAN IP address; no mDNS, so not a .local name
#define TALLY_PORT     8475
#define TALLY_TOKEN    "paste-token-here"

// The two accounts the stick switches between, named as the daemon names them (config.json
// "accounts", or personal and work by default). tools/make-config.py fills these in.
#define ACCOUNT_A      "personal"
#define ACCOUNT_B      "work"

// First-boot account; hold B while powering on to switch (remembered in flash).
// Override at build time: --build-property 'compiler.cpp.extra_flags=-DDEFAULT_ACCOUNT="work"'
#ifndef DEFAULT_ACCOUNT
#define DEFAULT_ACCOUNT ACCOUNT_A
#endif

#define POLL_MS        2000
#define DIM_AFTER_MS   60000         // dim when nothing is waiting and no button for this long
#define OFF_AFTER_MS   600000        // then backlight off (0 = never); a press or new wait wakes it
// Backlight levels (0-255). The two models drive the backlight differently (Plus2: PWM,
// Plus 1.1: power-chip voltage), so the same number looks brighter on the Plus 1.1. These
// pairs are starting points; adjust by eye.
#define BRIGHT         200           // Plus2
#define DIM_BRIGHT     80
#define BRIGHT_PLUS1   160           // StickC Plus 1.1
#define DIM_BRIGHT_PLUS1 90          // near-black below this on the Plus 1.1

// Optional add-ons; harmless when nothing is attached.
#define VIBE_PIN       26            // vibration HAT motor, active high
#define KEY_PIN        33            // Grove M5 Unit KEY button, active low
#define KEY_LED_PIN    32            // Grove M5 Unit KEY SK6812 LED
