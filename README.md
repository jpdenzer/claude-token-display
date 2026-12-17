# Claude Code token display

Shows Claude Code token usage and estimated cost live on a Wemos D1 Mini (ESP8266) with a 0.96" SSD1306 OLED.

```
pc/claude_usage_monitor.py  --USB serial-->  D1 Mini  --I2C-->  OLED
(tails ~/.claude/projects/**/*.jsonl)
```

## Wiring

| OLED pin | D1 Mini pin |
|----------|-------------|
| VCC      | 3V3         |
| GND      | GND         |
| SDA      | D2 (GPIO4)  |
| SCL      | D5 (GPIO14) |

The I2C address is 0x3C. To change it, edit `OLED_ADDR` in `firmware/include/config.h`.

Many D1 Mini setups use D1 (GPIO5) for SCL instead. If your screen stays blank, set `PIN_SDA` and `PIN_SCL` in `config.h` to match your wiring. If the picture is upside down, change `OLED_ROTATION`.

## Firmware (PlatformIO)

Install the **PlatformIO IDE** extension in VS Code, open the `firmware/` folder, then:

```powershell
cd firmware
pio run -t upload          # build + flash (env d1_mini, SSD1306 128x64)
pio device monitor         # optional, 115200 baud
```

Close the serial monitor before you start the PC script, because only one program can hold the COM port.

**Other displays:** edit `firmware/include/config.h`:

```c
#define OLED_DRIVER OLED_SH1106   // 1.3" SH1106 modules
#define OLED_HEIGHT 32            // 0.91" 128x32 modules
#define OLED_ROTATION 0           // 0 or 2; use the other one if the picture is upside down
```

You can also build one of the ready-made environments, `pio run -e d1_mini_sh1106 -t upload` or `-e d1_mini_128x32`.

**Screens (128x64), alternating every 4 s:**

1. Session tokens **IN / OUT**, session cost, and a today row (`Day in/out  $cost`).
2. Session **cache read / write** and the size of the last message, plus the same today row.

The dot in the top-right corner flashes when the numbers change. If no line arrives for 10 s, the display shows `waiting for PC...`.

> "IN" counts only *uncached* input tokens. Claude Code sends nearly all of its context through the prompt cache, so IN stays small. Most of the volume (and cost) shows up as cache read/write on screen 2.

## PC script (Windows)

```powershell
py -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt

python pc\claude_usage_monitor.py               # auto-detects the CH340 port
python pc\claude_usage_monitor.py --port COM5   # or pick the port explicitly
python pc\claude_usage_monitor.py --once        # print totals and exit (no hardware needed)
python pc\claude_usage_monitor.py --dry-run     # print each changed line instead of sending
```

| Option | Meaning |
|---|---|
| `--port COMx` | Serial port. If you leave it out, the script looks for a CH340 (USB VID 1A86). |
| `--once` | Print session, today and last-message totals once, then exit. |
| `--dry-run` | Run the watch loop, but print the lines instead of sending them. |
| `--projects-dir DIR` | Transcript root. You can repeat it. Default: `%USERPROFILE%\.claude\projects` (or `%CLAUDE_CONFIG_DIR%\projects`). |
| `--prices FILE` | Price table. Default: `pc/prices.json`. |
| `--interval SEC` | Poll interval. Default: 1. |

If you also use Claude Code inside **WSL**, those transcripts are in WSL's own home folder, not under `%USERPROFILE%`. Add that folder too:
`--projects-dir %USERPROFILE%\.claude\projects --projects-dir \\wsl$\Ubuntu\home\<user>\.claude\projects`

If you unplug the board, the script keeps running and reconnects every 2 s.

### Prices

`pc/prices.json` holds standard API prices in USD per million tokens, taken from Anthropic's pricing page (https://platform.claude.com/docs/en/about-claude/pricing) on 2026-12-17. Prices change, so check them again from time to time, and restart the script after editing the file.

- Keys are model ids as they appear in the transcript (`message.model`), for example `claude-opus-5-5`. Any model that isn't listed uses `default`.
- `cache_write` is the price for 5-minute cache writes and `cache_write_1h` for 1-hour cache writes. Claude Code currently writes to the 1-hour cache.
- `fast_multiplier` (optional) multiplies all of a message's rates when it ran in fast mode (`usage.speed` is `fast` in the transcript).
- `long_prompt_over` and `long_prompt_multiplier` (optional) do the same when a message's prompt (input + cache read + cache write) is longer than that many tokens. Haiku 5.5 uses this: 5x over 100,000 tokens.
- The cost is an API-price estimate. On a Pro/Max subscription it is not what you are billed.

## How counting works

- Each assistant response is written to the transcript as **one line per content block** (thinking, text, tool_use), and each of those lines repeats the full `usage`. The script therefore deduplicates by `(message.id, requestId)`. On the transcripts checked while building this, skipping the dedupe would have overcounted about 2.8×.
- **Session** is the most recently modified `.jsonl` file. **Today** is every session, using the local date of each message's `timestamp`. **Last message** is input + cache read + cache write + output of the newest message.
- Files are tailed from a saved byte offset, and a half-written last line is left until it is complete. Malformed lines are skipped. Files last modified before today are not read at startup, because they can't affect today's totals. If one is resumed, it is read from the start.

## Serial protocol

115200 baud, ASCII, one `\n`-terminated line per poll (every ~1 s, which also acts as a heartbeat):

```
S,<in>,<out>,<cache_read>,<cache_write>,<cost>|D,<in>,<out>,<cost>|L,<tokens>
S,22,21629,799514,71298,1.6536|D,132,130666,12.5056|L,95327
```

| Segment | Fields |
|---|---|
| `S` | current session: input, output, cache read, cache write tokens, cost USD |
| `D` | today (local): input, output tokens, cost USD |
| `L` | last message total tokens (optional; the firmware accepts lines without it) |

Token counts are integers and costs have 4 decimals. The firmware skips segments it doesn't recognize, so you can add new fields later without breaking old firmware.

## Tests

```powershell
cd pc
python -m unittest discover -s tests -v
```

The fixture `pc/tests/fixtures/session_sample.jsonl` is synthetic. It copies the real transcript structure (duplicated content-block lines, a malformed line, an unknown model, two different days) but contains only placeholder text.
