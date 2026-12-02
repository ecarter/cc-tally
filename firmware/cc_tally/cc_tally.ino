// cc-tally: shows one Claude account's live Claude Code sessions on an M5StickC Plus2.
//
// Polls the Mac daemon over WiFi, never gates anything. A session that starts waiting
// on you lights the KEY LED until acknowledged (and buzzes once, if buzz is turned on).
//
// Screens (A steps through): board (and its pages), detail of the top session, today's tallies,
// plan usage. Detail and usage are skipped when there is nothing to show. Any screen returns to
// the board after 30 s idle or when a new wait arrives. With nothing live the board shows a clock.
//
// Backlight: dims after 60 s idle and turns off after 10 min; a press or a new wait wakes it.
// Buttons: A = acknowledge if something waits, else next page / screen (on a dark screen a press
//          only wakes it). B = backlight auto/off,
//          hold B 1s = buzz on/off (default off), hold B while powering on = switch account.
//          KEY (Grove) = same as A.
// Serves GET /screen.bmp?token=...[&show=board|detail|today|usage] on port 80 so any screen can
// be checked remotely; the X-Backlight header gives the backlight level (0 = off).
// GET /buzz?token=...[&set=on|off][&test=1] switches buzz and fires a test pulse.
//
// Layout constants match daemon/preview.html; change both together.
#include <M5Unified.h>
#include <WiFi.h>
#include <HTTPClient.h>
#include <WebServer.h>
#include <Preferences.h>
#include <ArduinoJson.h>
#include "config.h"
#if !defined(ACCOUNT_A) || !defined(ACCOUNT_B)
#error "config.h has no ACCOUNT_A/ACCOUNT_B; run tools/make-config.py again"
#endif

static const int W = 240, H = 135, HEADER = 18, ROW_Y = 22, ROW_H = 22, ROWS = 5, LABEL_X = 18, RIGHT = 236;
static const int MAX_SESSIONS = 24;
static const uint32_t SCREEN_IDLE_MS = 30000;
#ifndef OFF_AFTER_MS
#define OFF_AFTER_MS 600000  // backlight off after this long idle (config.h can override; 0 = never)
#endif

enum Screen { SCR_BOARD, SCR_DETAIL, SCR_TODAY, SCR_USAGE, SCR_COUNT };
static const char* SCREEN_NAMES[SCR_COUNT] = {"board", "detail", "today", "usage"};

static uint16_t C_WAIT, C_WORK, C_ERR, C_TURN, C_INK, C_DIM, C_RULE, C_ACCT;

struct Row {
  char id[9];
  char label[96];   // full session title; drawn scrolling when it doesn't fit
  char state;      // 'w' waiting, 'k' working, 'e' error, 't' your turn
  long age;
  char detail[20];
  char surface[10];
  char model[20];
  int ctx;         // context used %, -1 when unknown (only terminal sessions report it)
};

// One usage bar: 5 hour, 7 day, a per-model weekly limit, credits... whatever the daemon lists.
struct Usage {
  char name[24];
  char note[24];   // e.g. "$2.37 of $20.00"; shown in place of the reset time
  int pct;
  long reset;      // seconds to reset at poll time, -1 when none
  char sev;        // 'n' normal, 'w' warning, 'c' anything worse
};
static const int MAX_USAGE = 8, USAGE_PER_PAGE = 4, USAGE_H = 28;
static Usage g_usage[MAX_USAGE];
static int g_nUsage = 0;

static M5Canvas canvas(&M5.Display);
static WebServer web(80);
static Preferences prefs;

static String g_account;
static char g_label[12] = "...";
static Row g_rows[MAX_SESSIONS];
static int g_nRows = 0, g_waiting = 0, g_live = 0;
static int g_lim5 = -1, g_lim7 = -1;
static long g_tSessions = 0, g_tPrompts = 0, g_tWait = 0, g_tLongest = 0, g_tErrors = 0;
static long g_serverNow = 0, g_utcOff = 0;
static uint32_t g_pollAt = 0, g_lastPoll = 0, g_lastActivity = 0, g_vibeUntil = 0, g_toastUntil = 0;
static uint32_t g_lastButton = 0;
static int g_fails = 0, g_page = 0, g_screen = SCR_BOARD;
static uint8_t g_brightLevel = BRIGHT, g_dimLevel = DIM_BRIGHT, g_curBright = 0;
static bool g_haveData = false, g_acked = false, g_sound = true, g_screenOff = false;
static char g_toast[32] = "";
static char g_waitIds[MAX_SESSIONS][9];
static int g_nWaitIds = 0;

// --------------------------------------------------------------------------
// helpers
// --------------------------------------------------------------------------
static uint16_t hex565(const char* hex) {
  if (!hex || hex[0] != '#' || strlen(hex) != 7) return C_INK;
  long v = strtol(hex + 1, nullptr, 16);
  return lgfx::color565((v >> 16) & 0xff, (v >> 8) & 0xff, v & 0xff);
}

static void fmtAge(long s, char* out, size_t n) {
  if (s < 60) snprintf(out, n, "%lds", s);
  else if (s < 3600) snprintf(out, n, "%ldm", s / 60);
  else if (s < 86400) snprintf(out, n, "%ldh", s / 3600);
  else snprintf(out, n, "%ldd", s / 86400);
}

static void printClipped(const char* s, int x, int y, int maxW) {
  if (canvas.textWidth(s) <= maxW) { canvas.drawString(s, x, y); return; }
  char buf[40];
  for (int n = strlen(s) - 1; n > 0; n--) {
    snprintf(buf, sizeof(buf), "%.*s.", n, s);
    if (canvas.textWidth(buf) <= maxW) { canvas.drawString(buf, x, y); return; }
  }
}

// A label too wide for its space scrolls left, then comes round to its start again. All labels
// on screen share one cycle: they rest together at the start, scroll together at the same speed,
// and a shorter one waits at its start until the longest is round. The cycle length comes from
// the previous frame's widest label. Draws the static string when it fits.
static bool g_scrolling = false;      // set by draw() when any label on screen scrolls
static uint32_t g_travelMs = 0;       // longest scroll on the previous frame
static uint32_t g_travelNext = 0;     // ...and on this frame
static const int SCROLL_GAP = 40, SCROLL_PX_S = 40;
static const uint32_t SCROLL_REST_MS = 1500;

static void printScrolled(const char* s, int x, int y, int maxW) {
  int w = canvas.textWidth(s);
  if (w <= maxW) { canvas.drawString(s, x, y); return; }
  g_scrolling = true;
  uint32_t travel = (uint32_t)(w + SCROLL_GAP) * 1000 / SCROLL_PX_S;
  if (travel > g_travelNext) g_travelNext = travel;
  uint32_t cycle = SCROLL_REST_MS + max(g_travelMs, travel);
  uint32_t phase = millis() % cycle;
  int off = phase < SCROLL_REST_MS ? 0 : (int)((phase - SCROLL_REST_MS) * SCROLL_PX_S / 1000);
  if (off >= w + SCROLL_GAP) off = 0;  // round already; wait for the longest
  canvas.setClipRect(x, y, maxW, canvas.fontHeight());
  canvas.drawString(s, x - off, y);
  canvas.drawString(s, x - off + w + SCROLL_GAP, y);
  canvas.clearClipRect();
}

// Durations for the today/usage screens: 45s, 14m, 2h 05m.
static void fmtDur(long s, char* out, size_t n) {
  if (s < 60) snprintf(out, n, "%lds", s);
  else if (s < 3600) snprintf(out, n, "%ldm", s / 60);
  else snprintf(out, n, "%ldh %02ldm", s / 3600, (s / 60) % 60);
}

static int perPage() { return g_nRows > ROWS ? ROWS - 1 : ROWS; }
static int boardPages() { return g_nRows ? (g_nRows + perPage() - 1) / perPage() : 1; }
static int usagePages() { return g_nUsage ? (g_nUsage + USAGE_PER_PAGE - 1) / USAGE_PER_PAGE : 1; }

static bool screenAvailable(int s) {
  if (s == SCR_DETAIL) return g_nRows > 0;
  if (s == SCR_USAGE) return g_nUsage > 0;
  return true;
}

// A: next board page, then the next screen that has something to show, then back to the board.
static void nextView() {
  if (g_screen == SCR_BOARD && g_page + 1 < boardPages()) { g_page++; return; }
  if (g_screen == SCR_USAGE && g_page + 1 < usagePages()) { g_page++; return; }
  g_page = 0;
  do { g_screen = (g_screen + 1) % SCR_COUNT; } while (!screenAvailable(g_screen));
}

static void toast(const char* msg) {
  snprintf(g_toast, sizeof(g_toast), "%s", msg);
  g_toastUntil = millis() + 1800;
}

static bool wasWaiting(const char* id) {
  for (int i = 0; i < g_nWaitIds; i++) if (!strcmp(g_waitIds[i], id)) return true;
  return false;
}

// Buzz and chirp are off by default (the KEY LED and screen still flag a wait); hold B to turn on.
static void pulse() {
  digitalWrite(VIBE_PIN, HIGH);
  g_vibeUntil = millis() + 160;
  M5.Speaker.tone(2600, 60);
}

static void alert() {
  if (g_sound) pulse();
}

static void wake() { g_lastActivity = millis(); }

// --------------------------------------------------------------------------
// networking
// --------------------------------------------------------------------------
static void wifiConnect() {
  WiFi.mode(WIFI_STA);
  WiFi.setHostname(("cc-tally-" + g_account).c_str());
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  uint32_t t0 = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - t0 < 15000) delay(200);
}

static bool poll() {
  if (WiFi.status() != WL_CONNECTED) { wifiConnect(); if (WiFi.status() != WL_CONNECTED) return false; }
  HTTPClient http;
  String url = String("http://") + TALLY_HOST + ":" + TALLY_PORT + "/board/" + g_account + "?token=" + TALLY_TOKEN;
  http.begin(url);
  http.setTimeout(1500);
  if (http.GET() != 200) { http.end(); return false; }
  JsonDocument doc;
  DeserializationError err = deserializeJson(doc, http.getString());
  http.end();
  if (err) return false;

  snprintf(g_label, sizeof(g_label), "%s", (const char*)(doc["label"] | "?"));
  C_ACCT = hex565(doc["color"] | "#ffffff");
  g_waiting = doc["counts"]["waiting"] | 0;
  g_live = doc["counts"]["live"] | 0;
  g_lim5 = doc["limits"]["5h"].isNull() ? -1 : (int)doc["limits"]["5h"];
  g_lim7 = doc["limits"]["7d"].isNull() ? -1 : (int)doc["limits"]["7d"];
  g_nUsage = 0;
  for (JsonObject u : doc["usage"].as<JsonArray>()) {
    if (g_nUsage >= MAX_USAGE) break;
    Usage& x = g_usage[g_nUsage++];
    snprintf(x.name, sizeof(x.name), "%s", (const char*)(u["name"] | "?"));
    snprintf(x.note, sizeof(x.note), "%s", (const char*)(u["note"] | ""));
    x.pct = u["pct"] | 0;
    x.reset = u["reset"].isNull() ? -1 : (long)u["reset"];
    const char* sev = u["sev"] | "normal";
    x.sev = !strcmp(sev, "normal") ? 'n' : !strcmp(sev, "warning") ? 'w' : 'c';
  }
  JsonObject t = doc["today"];
  g_tSessions = t["sessions"] | 0;
  g_tPrompts = t["prompts"] | 0;
  g_tWait = t["wait_s"] | 0;
  g_tLongest = t["longest_wait_s"] | 0;
  g_tErrors = t["errors"] | 0;
  g_serverNow = doc["now"] | 0;
  g_utcOff = doc["utc_offset"] | 0;

  // New waiting sessions alert once; the acknowledged flag clears when nothing waits.
  char nowWaiting[MAX_SESSIONS][9];
  int nNow = 0;
  bool fresh = false;
  g_nRows = 0;
  for (JsonObject s : doc["sessions"].as<JsonArray>()) {
    if (g_nRows >= MAX_SESSIONS) break;
    Row& r = g_rows[g_nRows++];
    snprintf(r.id, sizeof(r.id), "%s", (const char*)(s["id"] | ""));
    snprintf(r.label, sizeof(r.label), "%s", (const char*)(s["label"] | "?"));
    const char* st = s["state"] | "turn";
    r.state = !strcmp(st, "waiting") ? 'w' : !strcmp(st, "working") ? 'k' : !strcmp(st, "error") ? 'e' : 't';
    r.age = s["age"] | 0;
    snprintf(r.detail, sizeof(r.detail), "%s", (const char*)(s["detail"] | ""));
    snprintf(r.surface, sizeof(r.surface), "%s", (const char*)(s["surface"] | ""));
    snprintf(r.model, sizeof(r.model), "%s", (const char*)(s["model"] | ""));
    r.ctx = s["ctx"].isNull() ? -1 : (int)s["ctx"];
    if (r.state == 'w') {
      if (g_haveData && !wasWaiting(r.id)) fresh = true;
      snprintf(nowWaiting[nNow++], 9, "%s", r.id);
    }
  }
  memcpy(g_waitIds, nowWaiting, sizeof(nowWaiting));
  g_nWaitIds = nNow;
  if (fresh) { g_acked = false; g_screen = SCR_BOARD; g_page = 0; alert(); wake(); }
  if (nNow == 0) g_acked = false;
  g_haveData = true;
  return true;
}

static void draw();

// GET /buzz?token=...[&set=on|off][&test=1]: switch buzz (same as holding B 1 s, remembered) and/or
// fire one pulse whatever the setting, so the HAT and buzzer can be checked remotely.
static void serveBuzz() {
  if (web.arg("token") != TALLY_TOKEN) { web.send(403, "text/plain", "forbidden"); return; }
  if (web.hasArg("set")) {
    g_sound = web.arg("set") == "on";
    prefs.putBool("sound", g_sound);
    toast(g_sound ? "buzz on" : "buzz off");
    wake();
  }
  if (web.hasArg("test")) pulse();
  web.send(200, "application/json", String("{\"buzz\":\"") + (g_sound ? "on" : "off") + "\"}");
}

static void serveScreen() {
  if (web.arg("token") != TALLY_TOKEN) { web.send(403, "text/plain", "forbidden"); return; }
  if (web.hasArg("show")) {  // render a given screen first, for remote checks
    for (int i = 0; i < SCR_COUNT; i++)
      if (web.arg("show") == SCREEN_NAMES[i]) { g_screen = i; g_page = 0; g_lastButton = millis(); }
    draw();
  }
  const uint32_t rowBytes = W * 3, dataSize = rowBytes * H, fileSize = 54 + dataSize;
  uint8_t hdr[54] = {'B', 'M'};
  auto put32 = [&](int at, uint32_t v) { for (int i = 0; i < 4; i++) hdr[at + i] = v >> (8 * i); };
  put32(2, fileSize); put32(10, 54); put32(14, 40); put32(18, W); put32(22, H);
  hdr[26] = 1; hdr[28] = 24; put32(34, dataSize);
  web.setContentLength(fileSize);
  web.sendHeader("X-Backlight", String(g_curBright));  // 0 = dark; lets a remote check see auto-off
  web.send(200, "image/bmp", "");
  web.sendContent((const char*)hdr, 54);
  static uint8_t line[W * 3];
  for (int y = H - 1; y >= 0; y--) {  // BMP rows run bottom-up, BGR
    for (int x = 0; x < W; x++) {
      uint16_t c = canvas.readPixel(x, y);
      line[x * 3 + 0] = (c & 0x1f) << 3;
      line[x * 3 + 1] = ((c >> 5) & 0x3f) << 2;
      line[x * 3 + 2] = (c >> 11) << 3;
    }
    web.sendContent((const char*)line, sizeof(line));
  }
}

// --------------------------------------------------------------------------
// drawing
// --------------------------------------------------------------------------
static uint16_t stateColor(char s) {
  return s == 'w' ? C_WAIT : s == 'k' ? C_WORK : s == 'e' ? C_ERR : C_TURN;
}

static uint16_t limitColor(int p) { return p >= 85 ? C_ERR : p >= 60 ? C_WAIT : C_DIM; }

// Account label on the left; the board adds counts and plan usage, other screens their name
// and a dot per available screen.
static void drawHeader() {
  canvas.setFont(&fonts::Font2);
  canvas.setTextDatum(top_left);
  canvas.setTextColor(C_ACCT);
  canvas.drawString(g_label, 4, 1);
  int x = 4 + canvas.textWidth(g_label) + 8;
  char buf[32];
  snprintf(buf, sizeof(buf), "%d wait  %d live", g_waiting, g_live);
  if (g_screen != SCR_BOARD) snprintf(buf, sizeof(buf), "%s", SCREEN_NAMES[g_screen]);
  canvas.setTextColor(g_screen == SCR_BOARD && g_waiting ? C_WAIT : C_DIM);
  canvas.drawString(buf, x, 1);
  int leftEnd = x + canvas.textWidth(buf) + 6;
  canvas.setTextDatum(top_right);
  if (g_fails >= 3) {
    canvas.setTextColor(C_ERR);
    canvas.drawString("offline", RIGHT, 1);
  } else if (g_screen == SCR_BOARD) {
    int rx = RIGHT;
    for (int k = 0; k < 2; k++) {  // 7d sits rightmost, 5h to its left; drop what doesn't fit
      int p = k == 0 ? g_lim7 : g_lim5;
      if (p < 0) continue;
      snprintf(buf, sizeof(buf), "%s %d%%", k == 0 ? "7d" : "5h", p);
      if (rx - canvas.textWidth(buf) < leftEnd) break;
      canvas.setTextColor(limitColor(p));
      canvas.drawString(buf, rx, 1);
      rx -= canvas.textWidth(buf) + 8;
    }
  } else {
    int dx = RIGHT - 3;
    for (int i = SCR_COUNT - 1; i >= 0; i--) {
      if (!screenAvailable(i)) continue;
      if (i == g_screen) canvas.fillCircle(dx, 9, 3, C_INK);
      else canvas.drawCircle(dx, 9, 3, C_DIM);
      dx -= 10;
    }
  }
  canvas.drawFastHLine(0, HEADER + 1, W, C_RULE);
}

// Nothing live: a dim 12-hour clock from the daemon's time, ticking locally between polls.
static void drawClock() {
  long t = g_serverNow + g_utcOff + (long)((millis() - g_pollAt) / 1000);
  int h = (t / 3600) % 24, m = (t / 60) % 60;
  char buf[8];
  snprintf(buf, sizeof(buf), "%d:%02d", h % 12 == 0 ? 12 : h % 12, m);
  canvas.setFont(&fonts::Font7);
  canvas.setTextDatum(middle_center);
  canvas.setTextColor(C_TURN);
  canvas.drawString(buf, W / 2, 66);
  canvas.setFont(&fonts::Font2);
  canvas.setTextColor(C_DIM);
  canvas.drawString("no live sessions", W / 2, 116);
}

static void drawBoard() {
  if (!g_haveData) {
    canvas.setTextDatum(middle_center);
    canvas.setTextColor(C_DIM);
    canvas.drawString("connecting...", W / 2, H / 2);
    return;
  }
  if (g_nRows == 0) { drawClock(); return; }
  // Overflow: four rows per page plus a "+N more" / page line (A pages).
  int per = perPage(), pages = boardPages();
  if (g_page >= pages) g_page = 0;
  long elapsed = (millis() - g_pollAt) / 1000;
  bool blink = (millis() / 500) % 2;
  for (int i = 0; i < per; i++) {
    int idx = g_page * per + i;
    if (idx >= g_nRows) break;
    const Row& r = g_rows[idx];
    int y = ROW_Y + i * ROW_H;
    uint16_t c = stateColor(r.state);
    if (r.state == 'k' && blink) canvas.drawCircle(9, y + 8, 4, c);
    else canvas.fillCircle(9, y + 8, 4, c);
    char age[8];
    fmtAge(r.age + elapsed, age, sizeof(age));
    canvas.setTextDatum(top_right);
    canvas.setTextColor(r.state == 'w' ? c : C_DIM);
    canvas.drawString(age, RIGHT, y + 1);
    int aw = canvas.textWidth(age);
    canvas.setTextDatum(top_left);
    canvas.setTextColor(r.state == 'w' ? c : r.state == 't' ? C_DIM : C_INK);
    printScrolled(r.label, LABEL_X, y, RIGHT - aw - 8 - LABEL_X);
  }
  if (pages > 1) {
    char buf[20];
    canvas.setTextDatum(top_left);
    canvas.setTextColor(C_DIM);
    if (g_page == 0) snprintf(buf, sizeof(buf), "+%d more", g_nRows - per);
    else snprintf(buf, sizeof(buf), "page %d/%d", g_page + 1, pages);
    canvas.drawString(buf, LABEL_X, ROW_Y + per * ROW_H + 1);
  }
}

// The top board row: the longest-waiting session, else the most recent change.
static void drawDetail() {
  const Row& r = g_rows[0];
  uint16_t c = stateColor(r.state);
  char buf[48], age[12];
  canvas.fillCircle(10, 37, 5, c);
  canvas.setFont(&fonts::Font4);
  canvas.setTextDatum(top_left);
  canvas.setTextColor(r.state == 't' ? C_DIM : C_INK);
  printScrolled(r.label, 22, 25, RIGHT - 22);

  canvas.setFont(&fonts::Font2);
  const char* word = r.state == 'w' ? "waiting" : r.state == 'k' ? "working" : r.state == 'e' ? "error" : "your turn";
  if (r.detail[0]) snprintf(buf, sizeof(buf), "%s: %s", word, r.detail);
  else snprintf(buf, sizeof(buf), "%s", word);
  canvas.setTextColor(c == C_TURN ? C_DIM : c);
  printClipped(buf, 6, 56, RIGHT - 6);

  fmtDur(r.age + (long)((millis() - g_pollAt) / 1000), age, sizeof(age));
  snprintf(buf, sizeof(buf), "%s  for %s",
           !strcmp(r.surface, "vscode") ? "VS Code" : r.surface[0] ? r.surface : "?", age);
  canvas.setTextColor(C_DIM);
  canvas.drawString(buf, 6, 78);

  if (r.ctx >= 0) {
    snprintf(buf, sizeof(buf), "context %d%%", r.ctx);
    canvas.drawString(buf, 6, 100);
    int bx = 6 + canvas.textWidth(buf) + 8, bw = RIGHT - bx;
    canvas.drawRect(bx, 104, bw, 8, C_RULE);
    canvas.fillRect(bx + 1, 105, (bw - 2) * min(r.ctx, 100) / 100, 6, r.ctx >= 80 ? C_WAIT : C_TURN);
  }
  if (r.model[0]) {
    canvas.setTextDatum(top_right);
    canvas.drawString(r.model, RIGHT, r.ctx >= 0 ? 116 : 100);
  }
}

static void kvRow(const char* key, const char* val, int y, uint16_t valColor) {
  canvas.setTextDatum(top_left);
  canvas.setTextColor(C_DIM);
  canvas.drawString(key, 6, y);
  canvas.setTextDatum(top_right);
  canvas.setTextColor(valColor);
  canvas.drawString(val, RIGHT, y);
}

static void drawToday() {
  char buf[16];
  snprintf(buf, sizeof(buf), "%ld", g_tSessions);
  kvRow("sessions", buf, 23, C_INK);
  snprintf(buf, sizeof(buf), "%ld", g_tPrompts);
  kvRow("prompts", buf, 45, C_INK);
  // The daemon's wait totals already include waits still open; they refresh every poll.
  fmtDur(g_tWait, buf, sizeof(buf));
  kvRow("waited on you", buf, 67, g_tWait ? C_WAIT : C_INK);
  fmtDur(g_tLongest, buf, sizeof(buf));
  kvRow("longest wait", buf, 89, C_INK);
  snprintf(buf, sizeof(buf), "%ld", g_tErrors);
  kvRow("errors", buf, 111, g_tErrors ? C_ERR : C_INK);
}

// Usage: one bar per item the daemon sends, four to a page (A pages). Name, then the reset time
// or a note (credits), percent on the right; the endpoint's severity or the percent sets the color.
static void drawUsage() {
  if (g_page >= usagePages()) g_page = 0;
  long elapsed = (millis() - g_pollAt) / 1000;
  for (int i = 0; i < USAGE_PER_PAGE; i++) {
    int idx = g_page * USAGE_PER_PAGE + i;
    if (idx >= g_nUsage) break;
    const Usage& u = g_usage[idx];
    int y = ROW_Y + i * USAGE_H;
    uint16_t c = u.sev == 'c' || u.pct >= 85 ? C_ERR : u.sev == 'w' || u.pct >= 60 ? C_WAIT : C_WORK;
    char buf[24];
    canvas.setTextDatum(top_left);
    canvas.setTextColor(C_INK);
    canvas.drawString(u.name, 6, y);
    int x = 6 + canvas.textWidth(u.name) + 8;
    if (u.note[0]) snprintf(buf, sizeof(buf), "%s", u.note);
    else if (u.reset >= 0) fmtDur(max(0L, u.reset - elapsed), buf, sizeof(buf));
    else buf[0] = 0;
    canvas.setTextDatum(top_right);
    char pct[8];
    snprintf(pct, sizeof(pct), "%d%%", u.pct);
    canvas.setTextColor(c == C_WORK ? C_INK : c);
    canvas.drawString(pct, RIGHT, y);
    canvas.setTextDatum(top_left);
    canvas.setTextColor(C_DIM);
    printClipped(buf, x, y, RIGHT - canvas.textWidth(pct) - 8 - x);
    canvas.drawRect(6, y + 17, RIGHT - 6, 6, C_RULE);
    canvas.fillRect(7, y + 18, (RIGHT - 8) * min(u.pct, 100) / 100, 4, c);
  }
}

static void draw() {
  g_scrolling = false;
  g_travelNext = 0;
  canvas.fillSprite(TFT_BLACK);
  if (!screenAvailable(g_screen)) { g_screen = SCR_BOARD; g_page = 0; }
  drawHeader();
  canvas.setFont(&fonts::Font2);
  switch (g_screen) {
    case SCR_DETAIL: drawDetail(); break;
    case SCR_TODAY: drawToday(); break;
    case SCR_USAGE: drawUsage(); break;
    default: drawBoard(); break;
  }
  if (millis() < g_toastUntil) {
    canvas.setFont(&fonts::Font2);
    canvas.fillRoundRect(30, 48, 180, 38, 6, C_RULE);
    canvas.setTextDatum(middle_center);
    canvas.setTextColor(C_INK);
    canvas.drawString(g_toast, W / 2, 67);
  }
  canvas.pushSprite(0, 0);
  g_travelMs = g_travelNext;
}

// --------------------------------------------------------------------------
// main
// --------------------------------------------------------------------------
void setup() {
  auto cfg = M5.config();
  M5.begin(cfg);
  M5.Display.setRotation(1);
  M5.Speaker.begin();
  M5.Speaker.setVolume(90);

  C_WAIT = lgfx::color565(0xff, 0xb0, 0x20);
  C_WORK = lgfx::color565(0x3c, 0xcf, 0x6e);
  C_ERR  = lgfx::color565(0xff, 0x4d, 0x4d);
  C_TURN = lgfx::color565(0x6b, 0x6b, 0x6b);
  C_INK  = lgfx::color565(0xe8, 0xe8, 0xe8);
  C_DIM  = lgfx::color565(0x8a, 0x8a, 0x8a);
  C_RULE = lgfx::color565(0x26, 0x26, 0x26);
  C_ACCT = C_INK;

  pinMode(VIBE_PIN, OUTPUT);
  digitalWrite(VIBE_PIN, LOW);
  pinMode(KEY_PIN, INPUT_PULLUP);
  rgbLedWrite(KEY_LED_PIN, 0, 0, 0);

  canvas.setColorDepth(16);
  canvas.createSprite(W, H);
  // The Plus 1.1 backlight runs through its power chip and goes near-black at low levels.
  if (M5.getBoard() == m5::board_t::board_M5StickCPlus) {
    g_brightLevel = BRIGHT_PLUS1;
    g_dimLevel = DIM_BRIGHT_PLUS1;
  }

  prefs.begin("cc-tally", false);
  g_account = prefs.getString("account", DEFAULT_ACCOUNT);
  g_sound = prefs.getBool("sound", false);
  M5.update();
  if (M5.BtnB.isPressed()) {
    g_account = g_account == ACCOUNT_A ? ACCOUNT_B : ACCOUNT_A;
    prefs.putString("account", g_account);
  }
  snprintf(g_toast, sizeof(g_toast), "account: %s", g_account.c_str());
  g_toastUntil = millis() + 2500;
  draw();

  wifiConnect();
  web.on("/screen.bmp", serveScreen);
  web.on("/buzz", serveBuzz);
  web.begin();
  wake();
}

void loop() {
  M5.update();
  web.handleClient();
  uint32_t now = millis();

  // The KEY is a bare mechanical switch, so it bounces. Run it through the same button class
  // (and 10 ms debounce) M5.update() uses for A, so one press is one action, exactly as on A.
  static m5::Button_Class key;
  key.setRawState(now, digitalRead(KEY_PIN) == LOW);

  if (M5.BtnA.wasPressed() || key.wasPressed()) {
    // On a dark screen a press only lights it, so you see where you are before anything changes.
    if (g_curBright == 0) {}
    else if (g_nWaitIds > 0 && !g_acked) g_acked = true;
    else nextView();
    g_screenOff = false;
    g_lastButton = now;
    wake();
  }
  if (g_screen != SCR_BOARD && now - g_lastButton > SCREEN_IDLE_MS) { g_screen = SCR_BOARD; g_page = 0; }
  if (M5.BtnB.wasReleaseFor(1000)) {
    g_sound = !g_sound;
    prefs.putBool("sound", g_sound);
    toast(g_sound ? "buzz on" : "buzz off");
    wake();
  } else if (M5.BtnB.wasClicked()) {
    g_screenOff = !g_screenOff;
    wake();
  }

  if (now - g_lastPoll >= POLL_MS) {
    g_lastPoll = now;
    if (poll()) { g_fails = 0; g_pollAt = millis(); }
    else g_fails++;
  }

  if (g_vibeUntil && now >= g_vibeUntil) { digitalWrite(VIBE_PIN, LOW); g_vibeUntil = 0; }

  // KEY LED: amber breathing while something waits unacknowledged.
  if (g_nWaitIds > 0 && !g_acked) {
    float phase = (now % 2000) / 2000.0f;
    uint8_t v = 20 + (uint8_t)(100 * (0.5f - 0.5f * cosf(phase * 2 * PI)));
    rgbLedWrite(KEY_LED_PIN, v, v * 6 / 10, 0);
  } else {
    rgbLedWrite(KEY_LED_PIN, 0, 0, 0);
  }

  bool urgent = g_nWaitIds > 0 && !g_acked;
  if (urgent) g_screenOff = false;
  // Lit, then dim after DIM_AFTER_MS idle, then off after OFF_AFTER_MS. A press or a new wait wakes it;
  // while anything waits unacknowledged it stays lit.
  uint32_t idle = now - g_lastActivity;
  bool autoOff = !urgent && OFF_AFTER_MS > 0 && idle >= OFF_AFTER_MS;
  uint8_t bright = (g_screenOff || autoOff) ? 0 : (urgent || idle < DIM_AFTER_MS) ? g_brightLevel : g_dimLevel;
  if (bright != g_curBright) {  // on the Plus 1.1 every set is a power-chip write, so only on change
    M5.Display.setBrightness(bright);
    g_curBright = bright;
  }

  static uint32_t lastDraw = 0;
  // ~30 fps while a title scrolls on a lit screen, else 4 fps for the clock and ages.
  uint32_t frameMs = g_scrolling && g_curBright > 0 ? 33 : 250;
  if (now - lastDraw >= frameMs) { lastDraw = now; draw(); }
  delay(5);
}
