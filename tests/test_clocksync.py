"""clocksync（主机↔固件时钟对齐，B6）的离线单测。

    python -m unittest tests.test_clocksync

公式来自 xrdap ``watch.rs``（min-RTT 中点配对），这里验的是我们的移植：
中点偏移、min-filter 选样、误差=半往返、滑窗淘汰、collect 的成功/失败路径。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services"))

from elab import clocksync as cs_mod          # noqa: E402


class Sample(unittest.TestCase):
    def test_offset_uses_midpoint(self):
        # t1=0, t2=2ms，中点 1ms；固件戳 1000ms → offset = 999ms
        s = cs_mod.Sample(0, 2_000_000, 1000)
        self.assertAlmostEqual(s.rtt_ms, 2.0)
        self.assertAlmostEqual(s.offset_ms, 999.0)

    def test_offset_symmetric_cases(self):
        # 固件戳恰好等于中点 → offset 0
        s = cs_mod.Sample(1_000_000, 3_000_000, 2)
        self.assertAlmostEqual(s.offset_ms, 0.0)


class ClockSync(unittest.TestCase):
    def test_picks_min_rtt_sample(self):
        # 抖动样本 offset 受污染，最短 RTT 那次才是真值
        cs = cs_mod.ClockSync()
        cs.add(0, 200_000_000, 1000)          # rtt 200ms（排队抖动）
        cs.add(0, 2_000_000, 998)             # rtt 2ms（干净）→ offset 997
        cs.add(0, 20_000_000, 1200)           # rtt 20ms
        est = cs.estimate()
        self.assertIsNotNone(est)
        self.assertAlmostEqual(est["offset_ms"], 997.0)
        self.assertAlmostEqual(est["rtt_ms"], 2.0)
        self.assertAlmostEqual(est["error_ms"], 1.0)   # 误差 = 半个往返
        self.assertEqual(est["samples"], 3)
        self.assertEqual(est["window"], cs_mod.WINDOW)

    def test_window_evicts_oldest(self):
        cs = cs_mod.ClockSync(window=2)
        cs.add(0, 1_000_000, 10)
        cs.add(0, 2_000_000, 20)
        cs.add(0, 3_000_000, 30)
        self.assertEqual(len(cs.samples), 2)
        # 最老的第一个被挤掉 → 剩下的 RTT 是 2ms 与 3ms，最短 2ms
        est = cs.estimate()
        self.assertAlmostEqual(est["rtt_ms"], 2.0)

    def test_empty_estimate_is_none(self):
        self.assertIsNone(cs_mod.ClockSync().estimate())

    def test_rejects_backward_time(self):
        cs = cs_mod.ClockSync()
        with self.assertRaises(ValueError):
            cs.add(5_000_000, 1_000_000, 100)

    def test_rejects_bad_window(self):
        with self.assertRaises(ValueError):
            cs_mod.ClockSync(window=0)


class ParseUpMs(unittest.TestCase):
    def test_finds_value(self):
        self.assertEqual(cs_mod.parse_up_ms(
            "[info] app=411 fw=0.2.0 build=x y up_ms=123456\r\n"), 123456)

    def test_missing_returns_none(self):
        self.assertIsNone(cs_mod.parse_up_ms("[info] app=411\r\n"))


class _FakeReader:
    """collect() 的假 RTT Reader：write_down 后第一次 poll 吐出固件回包。"""

    def __init__(self, reply: str = "[info] app=411 fw=0.2.0 build=x up_ms=100\r\n",
                 *, fail_write: bool = False, silent: bool = False):
        self.reply = reply.encode()
        self.fail_write = fail_write
        self.silent = silent
        self.writes: list[bytes] = []
        self._pending = b""

    def discard(self) -> int:
        n = len(self._pending)
        self._pending = b""
        return n

    def write_down(self, payload: bytes) -> dict:
        self.writes.append(payload)
        if self.fail_write:
            return {"ok": False, "error": "down 通道满"}
        self._pending = self.reply
        return {"ok": True, "written": len(payload), "dropped": 0}

    def poll(self) -> bytes:
        if self.silent:
            return b""
        out, self._pending = self._pending, b""
        return out


class Collect(unittest.TestCase):
    def test_collect_pairs_and_estimates(self):
        reader = _FakeReader("[info] app=411 up_ms=500\r\n")
        cs, detail = cs_mod.collect(reader, samples=2, wait_s=1.0)
        self.assertEqual(len(reader.writes), 2)
        self.assertTrue(all(r["ok"] for r in detail))
        est = cs.estimate()
        self.assertIsNotNone(est)
        self.assertEqual(est["samples"], 2)
        # 误差必须如实报出（不许假装零误差）
        self.assertGreaterEqual(est["error_ms"], 0.0)

    def test_write_failure_recorded_honestly(self):
        reader = _FakeReader(fail_write=True)
        cs, detail = cs_mod.collect(reader, samples=2, wait_s=0.3)
        self.assertEqual(len(detail), 2)
        self.assertFalse(detail[0]["ok"])
        self.assertIn("下行写入失败", detail[0]["error"])
        self.assertIsNone(cs.estimate())       # 没有样本就不出估计

    def test_silent_target_recorded_honestly(self):
        reader = _FakeReader(silent=True)
        cs, detail = cs_mod.collect(reader, samples=1, wait_s=0.3)
        self.assertFalse(detail[0]["ok"])
        self.assertIn("没等到 up_ms", detail[0]["error"])
        self.assertIsNone(cs.estimate())

    def test_rejects_bad_samples(self):
        with self.assertRaises(ValueError):
            cs_mod.collect(_FakeReader(), samples=0)


if __name__ == "__main__":
    unittest.main()
