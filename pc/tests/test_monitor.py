"""Unit tests for parsing, dedupe, cost and incremental tailing.

Run from the pc/ folder:  python -m unittest discover -s tests -v
"""
import os
import shutil
import sys
import tempfile
import time
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import claude_usage_monitor as m  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "session_sample.jsonl"

# Test-only prices (USD / million tokens), chosen to make the arithmetic easy to check.
PRICES = m.Prices({
    "claude-opus-5-5": {"input": 10, "output": 20, "cache_write": 1, "cache_write_1h": 2, "cache_read": 0.5},
    "claude-sonnet-5-5": {"input": 1, "output": 2, "cache_write": 3, "cache_write_1h": 4, "cache_read": 0.1},
    "default": {"input": 1, "output": 1, "cache_write": 1, "cache_read": 1},
})
COST_A = (2 * 10 + 100 * 20 + 5000 * 0.5 + 1000 * 2) / 1e6            # opus, all-1h cache write
COST_B = (4 * 1 + 200 * 2 + 10000 * 0.1 + 500 * 3 + 1500 * 4) / 1e6  # sonnet, mixed 5m/1h
COST_C = (10 + 50) / 1e6                                              # unknown model -> default
DAY1, DAY2 = date(2026, 1, 14), date(2026, 1, 15)


def load_fixture():
    t = m.UsageTracker(PRICES)
    for line in FIXTURE.read_text(encoding="utf-8").splitlines():
        t.ingest("s1", line)
    return t


class ParseTests(unittest.TestCase):
    def test_ignores_non_usage_and_malformed(self):
        for bad in ["", "   ", "{not json", '{"type":"assistant","message":{', "[1,2]", "42",
                    '{"type":"user","message":{"content":"x"}}', '{"message":{"usage":"nope"}}']:
            self.assertIsNone(m.parse_line(bad), bad)

    def test_extracts_fields(self):
        first_asst = FIXTURE.read_text(encoding="utf-8").splitlines()[1]
        key, model, u, ts = m.parse_line(first_asst)
        self.assertEqual(key, ("msg_fixtureA", "req_fixtureA"))
        self.assertEqual(model, "claude-opus-5-5")
        self.assertEqual((u.input, u.output, u.cache_read, u.cache_write_5m, u.cache_write_1h), (2, 100, 5000, 0, 1000))
        self.assertIsNotNone(ts.tzinfo)

    def test_cache_write_without_breakdown_counts_as_5m(self):
        u = m.Usage.from_dict({"cache_creation_input_tokens": 700})
        self.assertEqual((u.cache_write_5m, u.cache_write_1h), (700, 0))


class DedupeAndTotalsTests(unittest.TestCase):
    def test_duplicate_blocks_counted_once(self):
        t = load_fixture()
        s = t.session("s1")
        self.assertEqual(s.messages, 3)  # 7 usage lines in the fixture -> 3 unique messages
        self.assertEqual((s.input, s.output, s.cache_read, s.cache_write), (16, 350, 15000, 3000))

    def test_cost(self):
        t = load_fixture()
        self.assertAlmostEqual(t.session("s1").cost, COST_A + COST_B + COST_C, places=12)

    def test_daily_split_and_last_message(self):
        t = load_fixture()
        self.assertEqual(t.today(DAY2).messages, 2)
        self.assertAlmostEqual(t.today(DAY2).cost, COST_A + COST_B, places=12)
        self.assertEqual(t.today(DAY1).messages, 1)
        self.assertEqual(t.last.key, ("msg_fixtureB", "req_fixtureB"))  # latest timestamp, not last line
        self.assertEqual(t.last.usage.total, 4 + 200 + 10000 + 2000)

    def test_copied_history_in_second_session_not_double_counted_for_today(self):
        t = load_fixture()
        for line in FIXTURE.read_text(encoding="utf-8").splitlines():
            t.ingest("s2", line)  # e.g. a resumed session that replays earlier messages
        self.assertEqual(t.session("s2").messages, 3)
        self.assertEqual(t.today(DAY2).messages, 2)

    def test_format_line(self):
        s = m.Totals(input=1, output=2, cache_read=3, cache_write=4, cost=0.5)
        d = m.Totals(input=10, output=20, cost=1.23456)
        self.assertEqual(m.format_line(s, d, 99), "S,1,2,3,4,0.5000|D,10,20,1.2346|L,99")


class PricesTests(unittest.TestCase):
    def test_fallback_and_prefix(self):
        self.assertIs(PRICES.for_model("nope"), PRICES.table["default"])
        self.assertIs(PRICES.for_model(None), PRICES.table["default"])
        self.assertIs(PRICES.for_model("claude-opus-5-5-20990101"), PRICES.table["claude-opus-5-5"])

    def test_shipped_fast_mode_rates(self):
        p = m.Prices.load(m.DEFAULT_PRICES)
        raw = {"input_tokens": 1_000_000, "output_tokens": 1_000_000, "cache_read_input_tokens": 1_000_000}
        std = m.Usage.from_dict({**raw, "speed": "standard"})
        fast = m.Usage.from_dict({**raw, "speed": "fast"})
        self.assertAlmostEqual(p.cost("claude-opus-5-5", std), 4 + 20 + 0.20)
        self.assertAlmostEqual(p.cost("claude-opus-5-5", fast), 8 + 40 + 0.40)
        self.assertAlmostEqual(p.cost("claude-opus-5", fast), 10 + 50 + 1.00)
        self.assertAlmostEqual(p.cost("claude-fable-5-2", fast), 16 + 80 + 0.40)
        self.assertEqual(p.cost("claude-sonnet-5", fast), p.cost("claude-sonnet-5", std))  # no fast rate

    def test_shipped_haiku_long_prompt_rates(self):
        p = m.Prices.load(m.DEFAULT_PRICES)
        at = m.Usage(input=10_000, cache_read=60_000, cache_write_5m=20_000, cache_write_1h=10_000, output=1_000_000)
        over = m.Usage(input=10_001, cache_read=60_000, cache_write_5m=20_000, cache_write_1h=10_000, output=1_000_000)
        self.assertAlmostEqual(
            p.cost("claude-haiku-5-5", at),
            (10_000 * 0.10 + 60_000 * 0.01 + 20_000 * 0.125 + 10_000 * 0.20 + 1_000_000 * 0.50) / 1e6)
        self.assertAlmostEqual(
            p.cost("claude-haiku-5-5", over),
            (10_001 * 0.50 + 60_000 * 0.05 + 20_000 * 0.625 + 10_000 * 1.00 + 1_000_000 * 2.50) / 1e6)

    def test_shipped_price_file_loads(self):
        p = m.Prices.load(m.DEFAULT_PRICES)
        self.assertIn("default", p.table)
        for entry in p.table.values():
            for k in ("input", "output", "cache_write", "cache_read"):
                self.assertIn(k, entry)


class WatcherTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        (self.dir / "proj").mkdir()
        self.path = self.dir / "proj" / "sess.jsonl"
        self.w = m.TranscriptWatcher([self.dir], m.UsageTracker(PRICES))

    def tearDown(self):
        shutil.rmtree(self.dir)

    def test_partial_line_is_completed_later(self):
        lines = FIXTURE.read_text(encoding="utf-8").splitlines(keepends=True)
        b_line = lines[5]  # first msg B block
        with open(self.path, "w", encoding="utf-8", newline="") as f:
            f.writelines(lines[:4])
            f.write(b_line[:40])  # half-written line, no newline yet
        self.w.poll()
        self.assertEqual(self.w.tracker.session(str(self.path)).messages, 1)
        offset = self.w.offsets[self.path]
        with open(self.path, "a", encoding="utf-8", newline="") as f:
            f.write(b_line[40:])
        self.assertTrue(self.w.poll())
        self.assertEqual(self.w.tracker.session(str(self.path)).messages, 2)
        self.assertGreater(self.w.offsets[self.path], offset)
        self.assertFalse(self.w.poll())  # nothing new: no reread, no change

    def test_current_session_is_newest_file_and_old_files_skipped(self):
        old = self.dir / "proj" / "old.jsonl"
        shutil.copy(FIXTURE, old)
        os.utime(old, (time.time() - 3 * 86400,) * 2)
        shutil.copy(FIXTURE, self.path)
        self.w.poll()
        self.assertEqual(self.w.current, self.path)
        self.assertIn(old, self.w.skipped)
        s, _, _ = self.w.snapshot()
        self.assertEqual(s.messages, 3)
        # the old session gets resumed -> becomes current and is read from the start
        with open(old, "a", encoding="utf-8") as f:
            f.write("\n")
        os.utime(old, (time.time() + 5,) * 2)
        self.w.poll()
        self.assertEqual(self.w.current, old)
        self.assertEqual(self.w.snapshot()[0].messages, 3)


if __name__ == "__main__":
    unittest.main()
