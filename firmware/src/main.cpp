// Claude Code token usage display for Wemos D1 Mini + I2C OLED.
//
// Reads lines from USB serial (115200 baud):
//   S,<in>,<out>,<cache_read>,<cache_write>,<cost>|D,<in>,<out>,<cost>|L,<tokens>
// The L segment is optional. Everything is non-blocking: no delay() in loop().

#include <Arduino.h>
#include <Wire.h>
#include <Adafruit_GFX.h>
#include "config.h"

#if OLED_DRIVER == OLED_SSD1306
  #include <Adafruit_SSD1306.h>
  static Adafruit_SSD1306 display(OLED_WIDTH, OLED_HEIGHT, &Wire, -1);
  #define OLED_WHITE SSD1306_WHITE
  static bool oledBegin() { return display.begin(SSD1306_SWITCHCAPVCC, OLED_ADDR); }
#elif OLED_DRIVER == OLED_SH1106
  #include <Adafruit_SH110X.h>
  static Adafruit_SH1106G display(OLED_WIDTH, OLED_HEIGHT, &Wire, -1);
  #define OLED_WHITE SH110X_WHITE
  static bool oledBegin() { return display.begin(OLED_ADDR, true); }
#else
  #error "Unknown OLED_DRIVER (use OLED_SSD1306 or OLED_SH1106)"
#endif

#if OLED_HEIGHT != 64 && OLED_HEIGHT != 32
  #error "OLED_HEIGHT must be 64 or 32"
#endif

// --------------------------------------------------------------------------- data
struct Usage {
  uint64_t sIn = 0, sOut = 0, sCacheRead = 0, sCacheWrite = 0;
  double   sCost = 0;
  uint64_t dIn = 0, dOut = 0;
  double   dCost = 0;
  uint64_t lastMsg = 0;
};

static Usage    usage;
static bool     haveData = false;
static uint32_t lastLineMs = 0;
static uint32_t blinkUntil = 0;
static bool     dirty = true;

static char    lineBuf[160];
static size_t  lineLen = 0;
static bool    lineOverflow = false;

// --------------------------------------------------------------------------- parsing
// Parse an unsigned integer field, then expect ',' or end-of-segment.
static bool parseU64(const char *&p, uint64_t &out) {
  char *end;
  if (*p < '0' || *p > '9') return false;
  out = strtoull(p, &end, 10);
  p = end;
  if (*p == ',') { p++; return true; }
  return *p == '\0' || *p == '|';
}

static bool parseCost(const char *&p, double &out) {
  char *end;
  out = strtod(p, &end);
  if (end == p) return false;
  p = end;
  if (*p == ',') { p++; return true; }
  return *p == '\0' || *p == '|';
}

static bool parseLine(const char *p, Usage &u) {
  bool gotS = false, gotD = false;
  while (*p) {
    char tag = *p++;
    if (*p++ != ',') return false;
    switch (tag) {
      case 'S':
        if (!(parseU64(p, u.sIn) && parseU64(p, u.sOut) && parseU64(p, u.sCacheRead) &&
              parseU64(p, u.sCacheWrite) && parseCost(p, u.sCost))) return false;
        gotS = true;
        break;
      case 'D':
        if (!(parseU64(p, u.dIn) && parseU64(p, u.dOut) && parseCost(p, u.dCost))) return false;
        gotD = true;
        break;
      case 'L':
        if (!parseU64(p, u.lastMsg)) return false;
        break;
      default:  // unknown segment from a newer PC script: skip it
        while (*p && *p != '|') p++;
        break;
    }
    if (*p == '|') p++;
    else if (*p) return false;
  }
  return gotS && gotD;
}

static void handleLine() {
  Usage next = usage;
  if (!parseLine(lineBuf, next)) return;  // ignore garbage (e.g. noise at connect)
  uint32_t now = millis();
  if (!haveData || memcmp(&next, &usage, sizeof(Usage)) != 0) {
    blinkUntil = now + BLINK_MS;  // numbers changed -> flash the activity dot
  }
  usage = next;
  haveData = true;
  lastLineMs = now;
  dirty = true;
}

static void pollSerial() {
  while (Serial.available()) {
    char c = (char)Serial.read();
    if (c == '\r') continue;
    if (c == '\n') {
      if (!lineOverflow && lineLen > 0) {
        lineBuf[lineLen] = '\0';
        handleLine();
      }
      lineLen = 0;
      lineOverflow = false;
    } else if (lineLen < sizeof(lineBuf) - 1) {
      lineBuf[lineLen++] = c;
    } else {
      lineOverflow = true;  // drop the rest of an over-long line
    }
  }
}

// --------------------------------------------------------------------------- formatting
// Tokens: 999, 12.3k, 999k, 1.2M, 12.3M, 123M, 1.2G  (max 5 characters)
static void fmtTokens(uint64_t n, char *buf, size_t len) {
  if (n < 1000ULL) {
    snprintf(buf, len, "%lu", (unsigned long)n);
  } else if (n < 99950ULL) {
    unsigned long t = (unsigned long)((n + 50) / 100);
    snprintf(buf, len, "%lu.%luk", t / 10, t % 10);
  } else if (n < 999500ULL) {
    snprintf(buf, len, "%luk", (unsigned long)((n + 500) / 1000));
  } else if (n < 99950000ULL) {
    unsigned long t = (unsigned long)((n + 50000) / 100000);
    snprintf(buf, len, "%lu.%luM", t / 10, t % 10);
  } else if (n < 999500000ULL) {
    snprintf(buf, len, "%luM", (unsigned long)((n + 500000) / 1000000));
  } else {
    unsigned long t = (unsigned long)((n + 50000000ULL) / 100000000ULL);
    snprintf(buf, len, "%lu.%luG", t / 10, t % 10);
  }
}

// Cost: $0.42, $12.34, $1234
static void fmtCost(double c, char *buf, size_t len) {
  if (c < 0) c = 0;
  if (c < 999.995) {
    unsigned long cents = (unsigned long)(c * 100.0 + 0.5);
    snprintf(buf, len, "$%lu.%02lu", cents / 100, cents % 100);
  } else {
    snprintf(buf, len, "$%lu", (unsigned long)(c + 0.5));
  }
}

// --------------------------------------------------------------------------- drawing
static void text(int16_t x, int16_t y, uint8_t size, const char *s) {
  display.setTextSize(size);
  display.setCursor(x, y);
  display.print(s);
}

static void textRight(int16_t xRight, int16_t y, uint8_t size, const char *s) {
  text(xRight - (int16_t)strlen(s) * 6 * size, y, size, s);
}

static void drawIndicator(uint32_t now) {
  const int16_t cx = OLED_WIDTH - 4, cy = 3;
  if ((int32_t)(blinkUntil - now) > 0) display.fillCircle(cx, cy, 3, OLED_WHITE);
  else display.drawCircle(cx, cy, 3, OLED_WHITE);
}

static void drawWaiting() {
  text(0, 0, 1, "Claude Code");
  display.drawFastHLine(0, 10, OLED_WIDTH, OLED_WHITE);
  const char *msg = "waiting for PC...";
  text((OLED_WIDTH - (int16_t)strlen(msg) * 6) / 2, OLED_HEIGHT == 64 ? 30 : 18, 1, msg);
}

#if OLED_HEIGHT == 64
// Two big numbers with small labels above them, in the left/right halves.
static void drawPair(const char *l1, uint64_t v1, const char *l2, uint64_t v2) {
  char buf[16];
  text(0, 13, 1, l1);
  text(66, 13, 1, l2);
  fmtTokens(v1, buf, sizeof buf); text(0, 22, 2, buf);
  fmtTokens(v2, buf, sizeof buf); text(66, 22, 2, buf);
}

static void drawTodayRow() {
  char a[16], b[16], row[40];
  fmtTokens(usage.dIn, a, sizeof a);
  fmtTokens(usage.dOut, b, sizeof b);
  snprintf(row, sizeof row, "Day %s/%s", a, b);
  text(0, 56, 1, row);
  fmtCost(usage.dCost, a, sizeof a);
  textRight(OLED_WIDTH, 56, 1, a);
}

static void drawPage(uint8_t page) {
  char buf[16];
  text(0, 0, 1, "Claude Code");
  text(72, 0, 1, page == 0 ? "1/2" : "2/2");
  display.drawFastHLine(0, 10, OLED_WIDTH, OLED_WHITE);
  if (page == 0) {
    drawPair("IN", usage.sIn, "OUT", usage.sOut);
    fmtCost(usage.sCost, buf, sizeof buf);
    text(0, 39, 2, buf);
    textRight(OLED_WIDTH, 43, 1, "sess");
  } else {
    drawPair("CACHE RD", usage.sCacheRead, "CACHE WR", usage.sCacheWrite);
    fmtTokens(usage.lastMsg, buf, sizeof buf);
    text(0, 39, 2, buf);
    textRight(OLED_WIDTH, 43, 1, "last msg");
  }
  drawTodayRow();
}
static const uint8_t PAGE_COUNT = 2;

#else  // 128x32: a title line plus one or two big values per page
static void drawPage(uint8_t page) {
  char a[16], b[16];
  const char *title = "";
  switch (page) {
    case 0: title = "Session in / out";  fmtTokens(usage.sIn, a, 16);  fmtTokens(usage.sOut, b, 16); break;
    case 1: title = "Cost sess / day";   fmtCost(usage.sCost, a, 16);  fmtCost(usage.dCost, b, 16);  break;
    case 2: title = "Cache rd / wr";     fmtTokens(usage.sCacheRead, a, 16); fmtTokens(usage.sCacheWrite, b, 16); break;
    default: title = "Last msg / day out"; fmtTokens(usage.lastMsg, a, 16); fmtTokens(usage.dOut, b, 16); break;
  }
  text(0, 0, 1, title);
  text(0, 14, 2, a);
  textRight(OLED_WIDTH, 14, 2, b);
}
static const uint8_t PAGE_COUNT = 4;
#endif

static void render(uint32_t now) {
  display.clearDisplay();
  display.setTextColor(OLED_WHITE);
  display.setTextWrap(false);
  bool fresh = haveData && (now - lastLineMs) < DATA_TIMEOUT_MS;
  if (fresh) drawPage((now / PAGE_MS) % PAGE_COUNT);
  else drawWaiting();
  if (fresh) drawIndicator(now);
  display.display();
}

// --------------------------------------------------------------------------- main
static bool oledOk = false;

void setup() {
  Serial.begin(SERIAL_BAUD);
  Wire.begin(PIN_SDA, PIN_SCL);
  Wire.setClock(400000);
  oledOk = oledBegin();
  if (!oledOk) Serial.println(F("OLED init failed - check wiring/address"));
  display.setRotation(OLED_ROTATION);
}

void loop() {
  static uint32_t lastFrame = 0;
  static uint8_t  lastState = 0xFF;

  pollSerial();
  if (!oledOk) return;

  uint32_t now = millis();
  // Redraw when data changed, the page flips, the blink ends, or the link times out.
  bool fresh = haveData && (now - lastLineMs) < DATA_TIMEOUT_MS;
  bool blinking = (int32_t)(blinkUntil - now) > 0;
  uint8_t state = (fresh ? 1 : 0) | (blinking ? 2 : 0) | (uint8_t)(((now / PAGE_MS) % PAGE_COUNT) << 2);
  if (state != lastState) { dirty = true; lastState = state; }

  if (dirty && now - lastFrame >= FRAME_MS) {
    render(now);
    lastFrame = now;
    dirty = false;
  }
}
