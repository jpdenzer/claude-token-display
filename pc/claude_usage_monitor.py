#!/usr/bin/env python3
"""Watch Claude Code transcripts and stream token usage / cost to a serial display.

Transcripts live in <config>/.claude/projects/<project>/<session>.jsonl. Each
assistant API response is written as one line *per content block* (thinking,
text, tool_use ...), and every one of those lines repeats the full `usage`
object. Usage is therefore deduplicated by (message.id, requestId).

Serial protocol (115200 baud, one line per update, '\n' terminated):

    S,<in>,<out>,<cache_read>,<cache_write>,<cost>|D,<in>,<out>,<cost>|L,<tokens>

    S = current session (most recently modified transcript file)
    D = today, local time, across all sessions
    L = last message: input + cache_read + cache_write + output tokens
    token fields are integers, cost fields are USD with 4 decimals.

Only the standard library and pyserial are used.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_PRICES = HERE / "prices.json"
BAUD = 115200
CH340_IDS = {(0x1A86, 0x7523), (0x1A86, 0x5523)}  # Wemos D1 Mini USB-serial chip


# --------------------------------------------------------------------------- prices
class Prices:
    """USD per million tokens, keyed by model id, with a `default` fallback.

    Optional per-model multipliers, applied to every rate of a message:
      long_prompt_over / long_prompt_multiplier: prompt (input + cache read +
          cache write tokens) longer than this many tokens
      fast_multiplier: message served in fast mode
    """

    def __init__(self, table: dict):
        self.table = {k: v for k, v in table.items() if not k.startswith("_")}
        if "default" not in self.table:
            raise ValueError("prices table needs a 'default' entry")

    @classmethod
    def load(cls, path: Path) -> "Prices":
        with open(path, encoding="utf-8") as f:
            return cls(json.load(f))

    def for_model(self, model: str | None) -> dict:
        if model and model in self.table:
            return self.table[model]
        # tolerate dated suffixes, e.g. "claude-x-1-20250101" -> "claude-x-1"
        if model:
            for key in sorted(self.table, key=len, reverse=True):
                if key != "default" and model.startswith(key):
                    return self.table[key]
        return self.table["default"]

    def cost(self, model: str | None, u: "Usage") -> float:
        p = self.for_model(model)
        w5 = p.get("cache_write", 0.0)
        w1h = p.get("cache_write_1h", w5)
        factor = 1.0
        if "long_prompt_over" in p and u.prompt > p["long_prompt_over"]:
            factor *= p.get("long_prompt_multiplier", 1.0)
        if u.fast:
            factor *= p.get("fast_multiplier", 1.0)
        return factor * (
            u.input * p.get("input", 0.0)
            + u.output * p.get("output", 0.0)
            + u.cache_read * p.get("cache_read", 0.0)
            + u.cache_write_5m * w5
            + u.cache_write_1h * w1h
        ) / 1_000_000


# --------------------------------------------------------------------------- usage
@dataclass
class Usage:
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write_5m: int = 0
    cache_write_1h: int = 0
    fast: bool = False  # served in fast mode (usage.speed == "fast")

    @property
    def cache_write(self) -> int:
        return self.cache_write_5m + self.cache_write_1h

    @property
    def prompt(self) -> int:
        return self.input + self.cache_read + self.cache_write

    @property
    def total(self) -> int:
        return self.prompt + self.output

    @classmethod
    def from_dict(cls, u: dict) -> "Usage":
        def n(v) -> int:
            return v if isinstance(v, int) and v > 0 else 0

        write_total = n(u.get("cache_creation_input_tokens"))
        detail = u.get("cache_creation") if isinstance(u.get("cache_creation"), dict) else {}
        w1h = min(n(detail.get("ephemeral_1h_input_tokens")), write_total)
        return cls(
            input=n(u.get("input_tokens")),
            output=n(u.get("output_tokens")),
            cache_read=n(u.get("cache_read_input_tokens")),
            cache_write_5m=write_total - w1h,  # unknown split counts as 5m writes
            cache_write_1h=w1h,
            fast=u.get("speed") == "fast",
        )


@dataclass
class Totals:
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    cost: float = 0.0
    messages: int = 0

    def add(self, u: Usage, cost: float) -> None:
        self.input += u.input
        self.output += u.output
        self.cache_read += u.cache_read
        self.cache_write += u.cache_write
        self.cost += cost
        self.messages += 1


@dataclass
class Message:
    key: tuple
    model: str | None
    usage: Usage
    cost: float
    when: datetime  # local, timezone-aware


def parse_line(line: str) -> tuple | None:
    """Return (dedupe_key, model, Usage, timestamp|None) or None if not a usage entry."""
    line = line.strip()
    if not line:
        return None
    try:
        entry = json.loads(line)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(entry, dict):
        return None
    msg = entry.get("message")
    if not isinstance(msg, dict) or not isinstance(msg.get("usage"), dict):
        return None
    msg_id = msg.get("id")
    req_id = entry.get("requestId")
    if msg_id is None and req_id is None:
        # no identity: fall back to the line's own uuid so it is counted once
        key = ("uuid", entry.get("uuid") or line)
    else:
        key = (msg_id, req_id)
    ts = None
    raw_ts = entry.get("timestamp")
    if isinstance(raw_ts, str):
        try:
            ts = datetime.fromisoformat(raw_ts.replace("Z", "+00:00")).astimezone()
        except ValueError:
            ts = None
    model = msg.get("model") if isinstance(msg.get("model"), str) else None
    return key, model, Usage.from_dict(msg["usage"]), ts


# --------------------------------------------------------------------------- tracker
class UsageTracker:
    """Aggregates deduplicated messages into per-session and per-day totals.

    Dedupe is done per session file (so a resumed session that copies earlier
    history still shows full session totals) and globally for the per-day totals
    (so copied history is not counted twice in "today").
    """

    def __init__(self, prices: Prices):
        self.prices = prices
        self.sessions: dict[str, Totals] = {}
        self._session_seen: dict[str, set] = {}
        self._global_seen: set = set()
        self.days: dict[date, Totals] = {}
        self.last: Message | None = None

    def ingest(self, session: str, line: str, fallback_time: datetime | None = None) -> bool:
        parsed = parse_line(line)
        if parsed is None:
            return False
        key, model, usage, ts = parsed
        when = ts or fallback_time or datetime.now().astimezone()
        seen = self._session_seen.setdefault(session, set())
        if key in seen:
            return False
        seen.add(key)
        cost = self.prices.cost(model, usage)
        self.sessions.setdefault(session, Totals()).add(usage, cost)
        if key not in self._global_seen:
            self._global_seen.add(key)
            self.days.setdefault(when.date(), Totals()).add(usage, cost)
        if self.last is None or when >= self.last.when:
            self.last = Message(key, model, usage, cost, when)
        return True

    def session(self, session: str | None) -> Totals:
        return self.sessions.get(session, Totals()) if session else Totals()

    def today(self, today: date | None = None) -> Totals:
        return self.days.get(today or datetime.now().astimezone().date(), Totals())


def format_line(s: Totals, d: Totals, last_tokens: int) -> str:
    return (
        f"S,{s.input},{s.output},{s.cache_read},{s.cache_write},{s.cost:.4f}"
        f"|D,{d.input},{d.output},{d.cost:.4f}"
        f"|L,{last_tokens}"
    )


# --------------------------------------------------------------------------- tailer
class TranscriptWatcher:
    """Incrementally tails every *.jsonl below the given roots.

    Only complete lines (ending in '\\n') are consumed; a partially written last
    line is left for the next poll. Files last modified before today are skipped
    on startup (they cannot affect today's totals) unless they are, or become,
    the current session, in which case they are read from the start.
    """

    def __init__(self, roots: list[Path], tracker: UsageTracker):
        self.roots = roots
        self.tracker = tracker
        self.offsets: dict[Path, int] = {}
        self.skipped: dict[Path, int] = {}  # path -> size when skipped
        self.current: Path | None = None

    def _files(self) -> dict[Path, os.stat_result]:
        out = {}
        for root in self.roots:
            if not root.is_dir():
                continue
            for p in root.rglob("*.jsonl"):
                try:
                    out[p] = p.stat()
                except OSError:
                    pass  # vanished between listing and stat
        return out

    def poll(self) -> bool:
        """Read new data. Returns True if any new usage was counted."""
        files = self._files()
        if not files:
            return False
        self.current = max(files, key=lambda p: files[p].st_mtime)
        midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        changed = False
        for path, st in files.items():
            if path not in self.offsets:
                if path != self.current and st.st_mtime < midnight and self.skipped.get(path) in (None, st.st_size):
                    self.skipped[path] = st.st_size
                    continue
                self.skipped.pop(path, None)
                self.offsets[path] = 0
            if st.st_size < self.offsets[path]:  # truncated / rewritten
                self.offsets[path] = 0
            if st.st_size > self.offsets[path]:
                changed |= self._read(path, st)
        return changed

    def _read(self, path: Path, st: os.stat_result) -> bool:
        changed = False
        fallback = datetime.fromtimestamp(st.st_mtime).astimezone()
        try:
            with open(path, "rb") as f:
                f.seek(self.offsets[path])
                data = f.read()
        except OSError:
            return False
        end = data.rfind(b"\n")
        if end < 0:
            return False  # only a partial line so far
        session = str(path)
        for raw in data[: end + 1].split(b"\n"):
            if raw.strip():
                changed |= self.tracker.ingest(session, raw.decode("utf-8", "replace"), fallback)
        self.offsets[path] += end + 1
        return changed

    def snapshot(self) -> tuple[Totals, Totals, int]:
        s = self.tracker.session(str(self.current) if self.current else None)
        last = self.tracker.last.usage.total if self.tracker.last else 0
        return s, self.tracker.today(), last


# --------------------------------------------------------------------------- serial
def find_port() -> str | None:
    from serial.tools import list_ports

    ports = list(list_ports.comports())
    for p in ports:
        if (p.vid, p.pid) in CH340_IDS:
            return p.device
    for p in ports:
        if "CH340" in (p.description or "") or "CH340" in (p.hwid or ""):
            return p.device
    return None


class SerialLink:
    def __init__(self, port: str | None):
        self.port_arg = port
        self.ser = None
        self._next_try = 0.0
        self._warned = False

    def _connect(self) -> None:
        import serial

        port = self.port_arg or find_port()
        if not port:
            if not self._warned:
                print("No CH340 serial port found; waiting (use --port COMx to choose one).", file=sys.stderr)
                self._warned = True
            return
        ser = serial.Serial()
        ser.port, ser.baudrate, ser.timeout, ser.write_timeout = port, BAUD, 0, 1
        ser.dtr = ser.rts = False  # avoid holding the D1 Mini in reset
        ser.open()
        self.ser = ser
        self._warned = False
        print(f"Connected to {port}", file=sys.stderr)

    def send(self, line: str) -> None:
        import serial

        if self.ser is None:
            if time.monotonic() < self._next_try:
                return
            self._next_try = time.monotonic() + 2
            try:
                self._connect()
            except (serial.SerialException, OSError) as e:
                print(f"Serial open failed: {e}", file=sys.stderr)
                self.ser = None
            if self.ser is None:
                return
        try:
            self.ser.write((line + "\n").encode("ascii"))
            if self.ser.in_waiting:  # drain board chatter (boot messages etc.)
                self.ser.reset_input_buffer()
        except (serial.SerialException, OSError) as e:
            print(f"Serial error ({e}); reconnecting...", file=sys.stderr)
            try:
                self.ser.close()
            except Exception:
                pass
            self.ser = None


# --------------------------------------------------------------------------- cli
def default_roots() -> list[Path]:
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    if base:
        return [Path(base) / "projects"]
    home = os.environ.get("USERPROFILE") or str(Path.home())
    return [Path(home) / ".claude" / "projects"]


def human(n: int) -> str:
    for div, suf in ((1_000_000_000, "G"), (1_000_000, "M"), (1_000, "k")):
        if n >= div:
            return f"{n / div:.1f}{suf}"
    return str(n)


def print_report(w: TranscriptWatcher) -> None:
    s, d, last = w.snapshot()
    print(f"Session file : {w.current}")
    print(f"  session    : in {human(s.input)}  out {human(s.output)}  cache read {human(s.cache_read)}"
          f"  cache write {human(s.cache_write)}  ${s.cost:.4f}  ({s.messages} msgs)")
    print(f"  today      : in {human(d.input)}  out {human(d.output)}  cache read {human(d.cache_read)}"
          f"  cache write {human(d.cache_write)}  ${d.cost:.4f}  ({d.messages} msgs)")
    print(f"  last msg   : {human(last)} tokens"
          + (f" ({w.tracker.last.model})" if w.tracker.last else ""))
    print(f"Serial line  : {format_line(s, d, last)}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--port", help="serial port, e.g. COM5 (default: auto-detect CH340)")
    ap.add_argument("--once", action="store_true", help="print totals and exit (no serial)")
    ap.add_argument("--dry-run", action="store_true", help="print lines instead of sending them")
    ap.add_argument("--projects-dir", action="append", type=Path,
                    help="transcript root(s); repeatable (default: %%USERPROFILE%%\\.claude\\projects)")
    ap.add_argument("--prices", type=Path, default=DEFAULT_PRICES, help="price table JSON")
    ap.add_argument("--interval", type=float, default=1.0, help="poll interval in seconds")
    args = ap.parse_args(argv)

    roots = args.projects_dir or default_roots()
    missing = [r for r in roots if not r.is_dir()]
    if missing:
        print(f"Warning: not a directory: {', '.join(map(str, missing))}", file=sys.stderr)
    watcher = TranscriptWatcher(roots, UsageTracker(Prices.load(args.prices)))
    watcher.poll()

    if args.once:
        print_report(watcher)
        return 0

    link = None if args.dry_run else SerialLink(args.port)
    last_line = None
    try:
        while True:
            watcher.poll()
            line = format_line(*watcher.snapshot())
            if link is None:
                if line != last_line:  # dry run: only show changes
                    print(line, flush=True)
            else:
                link.send(line)  # sent every poll: doubles as a heartbeat
            last_line = line
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
