#pragma once

// ---- Display driver -------------------------------------------------------
#define OLED_SSD1306 1
#define OLED_SH1106  2   // common on 1.3" modules (uses the Adafruit SH110X library)

#ifndef OLED_DRIVER
#define OLED_DRIVER OLED_SSD1306
#endif

// ---- Display size (128x64 or 128x32) --------------------------------------
#ifndef OLED_WIDTH
#define OLED_WIDTH 128
#endif
#ifndef OLED_HEIGHT
#define OLED_HEIGHT 64
#endif

// Rotation: 0 = normal, 2 = upside down (180 degrees)
#ifndef OLED_ROTATION
#define OLED_ROTATION 2
#endif

#ifndef OLED_ADDR
#define OLED_ADDR 0x3C
#endif

// I2C pins: SDA = D2/GPIO4, SCL = D5/GPIO14. Change them to match your wiring
// (the usual D1 Mini default for SCL is D1/GPIO5).
#define PIN_SDA 4
#define PIN_SCL 14

// ---- Behaviour -------------------------------------------------------------
#define SERIAL_BAUD     115200
#define DATA_TIMEOUT_MS 10000   // show "waiting for PC..." after this long without a line
#define PAGE_MS         4000    // time each screen is shown before alternating
#define BLINK_MS        250     // activity indicator on-time after new data
#define FRAME_MS        50      // minimum time between redraws
