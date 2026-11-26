"""``transport=rtt`` 接进 serialmon 的端到端用例（离线 RAM 镜像，无需探针）。

★ 这些用例要证明的**不是**"RTT 协议能读字节"（那在 ``test_rtt.py``），而是
  C38a 那句话：RTT 取到字节后**复用同一条 serialmon 链路** —— 行投影、字节环、
  解码、录制都不需要为 RTT 再写一遍。所以这里的断言全落在 serialmon 的公开
  产物上（``tail`` / ``status`` / ``capture``），不碰 rtt 模块内部。
"""

from __future__ import annotations

import base64
import json
import struct
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services"))

from elab import rtt                        # noqa: E402
from elab import serialmon as sm              # noqa: E402
from elab import serialtransport as tp        # noqa: E402
from elab.config import Config                # noqa: E402

RAM_BASE = 0x20000000
CB_ADDR = RAM_BASE + 0x1000          # 模拟"链接器把控制块放在 RAM 中间"
UP_BUF = RAM_BASE + 0x2000
UP_SIZE = 256
IMAGE_SIZE = 0x4000


def make_image(text: bytes, *, up_size: int = UP_SIZE) -> tuple[bytes, int]:
    """摆一份真的 SEGGER RTT 控制块（1 up / 1 down），把 ``text`` 写进环形缓冲。"""
    img = bytearray(IMAGE_SIZE)

    def w32(addr: int, value: int) -> None:
        img[addr - RAM_BASE:addr - RAM_BASE + 4] = struct.pack("<I", value)

    def raw(addr: int, data: bytes) -> None:
        img[addr - RAM_BASE:addr - RAM_BASE + len(data)] = data

    raw(CB_ADDR, b"SEGGER RTT".ljust(16, b"\x00"))
    w32(CB_ADDR + 16, 1)                 # MaxNumUpBuffers
    w32(CB_ADDR + 20, 1)                 # MaxNumDownBuffers
    # up[0]：sName/pBuffer/Size/WrOff/RdOff/Flags
    raw(CB_ADDR + 24, struct.pack("<IIIIII", 0, UP_BUF, up_size, len(text), 0, 0))
    # down[0]：全 0，表示未启用
    raw(CB_ADDR + 48, struct.pack("<IIIIII", 0, 0, 0, 0, 0, 0))
    want = min(len(text), up_size - 1)   # SEGGER 留一个空字节区分满/空
    raw(UP_BUF, text[:want])
    w32(CB_ADDR + 24 + 12, want % up_size)
    return bytes(img), CB_ADDR


class RttTransportTest(unittest.TestCase):
    def setUp(self) -> None:
        sm.close_session(log=lambda *a: None)
        self.cfg = Config(str(ROOT))
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self) -> None:
        sm.close_session(log=lambda *a: None)
        self.tmp.cleanup()

    def _image(self, text: bytes) -> Path:
        img, _ = make_image(text)
        p = self.dir / "ram.bin"
        p.write_bytes(img)
        return p

    def _open(self, image: Path, **kw):
        return sm.open_session(
            self.cfg, "", transport="rtt",
            rtt={"ram_image": str(image), "base": hex(RAM_BASE), **kw},
            log=lambda *a: None)

    def _wait(self, cond, timeout: float = 3.0) -> bool:
        t0 = time.time()
        while time.time() - t0 < timeout:
            if cond():
                return True
            time.sleep(0.02)
        return False

    # ── 解析层 ──────────────────────────────────────────────────
    def test_resolve_rtt_needs_project_or_image(self) -> None:
        t = tp.resolve(self.cfg, "", transport="rtt")
        self.assertEqual(t.kind, "rtt")
        self.assertTrue(t.errors, "既没工程也没镜像时必须在解析期就报错，不能等 open")
        t2 = tp.resolve(self.cfg, "", transport="rtt",
                        rtt={"ram_image": "x.bin", "base": "0x20000000"})
        self.assertEqual(t2.errors, ())
        self.assertEqual(t2.label, "rtt:0")
        self.assertEqual(t2.baud, 0)

    def test_resolve_rtt_from_project_yaml(self) -> None:
        t = tp.resolve(self.cfg, "stm32f411ceu6", transport="rtt",
                        rtt={"channel": "1"})
        self.assertEqual(t.rtt["channel"], 1)
        self.assertEqual(t.rtt["project"], "stm32f411ceu6")

    # ── 会话层：字节原样进既有链路 ──────────────────────────────
    def test_offline_image_flows_into_lines_and_chunks(self) -> None:
        payload = b"[alive] tick=1 rtt\n[boot] hello rtt\n"
        image = self._image(payload)
        r = self._open(image)
        self.assertTrue(r.get("ok"), r)
        self.assertEqual(r["kind"], "rtt")
        self.assertEqual(r["backend"], "rtt")

        self.assertTrue(self._wait(lambda: sm.current() is not None
                                   and sm.current().seq >= 2), "两行应被投影出来")
        tail = sm.tail(0)
        texts = [ln["text"] for ln in tail["lines"]]
        self.assertIn("[alive] tick=1 rtt", texts)
        self.assertIn("[boot] hello rtt", texts)

        got = sm.tail_bytes(0, limit=64)["chunks"]
        self.assertEqual(b"".join(base64.b64decode(c["data_b64"]) for c in got),
                         payload)

    def test_status_reports_located_control_block(self) -> None:
        image = self._image(b"x\n")
        self._open(image)
        st = sm.status()
        self.assertEqual(st["kind"], "rtt")
        self.assertEqual(st["rtt"]["located"]["addr"], hex(CB_ADDR))
        self.assertIn(st["rtt"]["located"]["strategy"], ("scan", "addr", "elf"))
        self.assertFalse(st["rtt"]["needs_halt"], "离线镜像不该声称需要停核")

    def test_capture_and_trigger_available_on_rtt(self) -> None:
        """录制/触发是会话能力，不是串口能力 —— 换 rtt 源必须原样可用。"""
        image = self._image(b"[alive] tick=1\n")
        self._open(image)
        r = sm.capture_start(self.cfg, trigger={"pattern": "5b616c6976655d"})
        self.assertTrue(r.get("ok"), r)
        st = sm.status()
        self.assertIsNotNone(st["capture"], "录制布防状态必须能在会话里看到")
        self.assertTrue(st["capture"]["armed"], "布防标记丢了 = 面板会显示成在录")
        r2 = sm.capture_stop()
        self.assertTrue(r2.get("ok") or r2.get("note"), r2)

    def test_no_probe_no_image_is_reported(self) -> None:
        r = sm.open_session(self.cfg, "", transport="rtt", log=lambda *a: None)
        self.assertFalse(r.get("ok"))
        self.assertIn("工程", r.get("error", ""))


# ══════════════════════════════════════════════════════════════════
# 活源：固件"还在跑"的 RTT（录制/触发/波形必须真的动起来）
# ══════════════════════════════════════════════════════════════════

class LiveTarget:
    """一块可写的 RAM + SEGGER 写法规约，模拟固件持续 ``SEGGER_RTT_Write``。"""

    def __init__(self) -> None:
        self.mem = rtt.RamMem(bytes(IMAGE_SIZE), RAM_BASE)
        self.mem.write(CB_ADDR, b"SEGGER RTT".ljust(16, b"\x00"))
        self.w32(CB_ADDR + 16, 1)
        self.w32(CB_ADDR + 20, 1)
        self.mem.write(CB_ADDR + 24, struct.pack("<IIIIII", 0, UP_BUF, UP_SIZE, 0, 0, 0))
        self.mem.write(CB_ADDR + 48, struct.pack("<IIIIII", 0, 0, 0, 0, 0, 0))

    def w32(self, addr: int, value: int) -> None:
        self.mem.write(addr, struct.pack("<I", value))

    def r32(self, addr: int) -> int:
        return struct.unpack("<I", self.mem.read(addr, 4))[0]

    def write(self, data: bytes) -> int:
        wr, rd = self.r32(CB_ADDR + 36), self.r32(CB_ADDR + 40)
        free = UP_SIZE - ((wr - rd) % UP_SIZE) - 1
        take = min(len(data), free)
        for i in range(take):
            self.mem.write(UP_BUF + (wr + i) % UP_SIZE, data[i:i + 1])
        self.w32(CB_ADDR + 36, (wr + take) % UP_SIZE)
        return take

    def located(self):
        cb = rtt.parse_cb(self.mem.read(CB_ADDR, rtt.cb_size(1, 1)), CB_ADDR)
        return rtt.Located(strategy="addr", addr=CB_ADDR, cb=cb)


class RttLiveSessionTest(unittest.TestCase):
    """真源 + 真链路：波形/触发/录制在 RTT 上与串口同一条实现。"""

    def setUp(self) -> None:
        sm.close_session(log=lambda *a: None)
        self.cfg = Config(str(ROOT))
        self.tgt = LiveTarget()
        self.io = rtt.RttIO(rtt.Source(self.tgt.mem, self.tgt.located(), channel=0),
                            label="rtt:0", poll_s=0.01)
        self._orig_tp, self._orig_sp = sm.tp, sm.sp
        from elab import serialport as real_sp
        sm.sp = types.SimpleNamespace(
            LineConfig=real_sp.LineConfig,
            capabilities=lambda: {"available": True, "layer": "L1", "hint": ""})
        sm.tp = types.SimpleNamespace(
            resolve=lambda cfg, name, **kw: types.SimpleNamespace(
                kind="rtt", label="rtt:0", port_spec="rtt:0", baud=0,
                line=real_sp.LineConfig(), net={}, rtt={"channel": 0},
                reason="", errors=(), ports=(), backend="rtt"),
            open=lambda t, for_write=False, **kw: self.io)

    def tearDown(self) -> None:
        sm.close_session(log=lambda *a: None)
        sm.tp, sm.sp = self._orig_tp, self._orig_sp

    def _wait(self, cond, timeout: float = 3.0) -> bool:
        t0 = time.time()
        while time.time() - t0 < timeout:
            if cond():
                return True
            time.sleep(0.02)
        return False

    def test_stream_lines_arrive(self) -> None:
        r = sm.open_session(self.cfg, "", transport="rtt", log=lambda *a: None)
        self.assertTrue(r.get("ok"), r)
        self.tgt.write(b"[alive] tick=1\n")
        self.assertTrue(self._wait(lambda: sm.status()["seq"] >= 1), "行没到")
        self.assertIn("[alive] tick=1", [ln["text"] for ln in sm.tail(0)["lines"]])

    def test_capture_writes_hit_and_pre_bytes(self) -> None:
        sm.open_session(self.cfg, "", transport="rtt", log=lambda *a: None)
        r = sm.capture_start(self.cfg, trigger={"pattern": "5b616c6976655d"})  # "[alive]"
        self.assertTrue(r.get("ok"), r)
        for i in range(6):
            self.tgt.write(b"[alive] tick=%d\n" % i)
            time.sleep(0.03)
        self.assertTrue(
            self._wait(lambda: (sm.status()["capture"] or {}).get("triggered")),
            f"触发未命中：{sm.status()['capture']}")
        out = sm.capture_stop()
        self.assertTrue(out.get("ok") or out.get("note"), out)
        cap = sm.status()["capture"] or out.get("capture") or {}
        data = b""
        path = cap.get("path") or out.get("path")
        if path and Path(path).exists():
            for line in Path(path).read_text(encoding="utf-8").splitlines():
                rec = json.loads(line)
                if rec.get("bytes_b64"):
                    data += base64.b64decode(rec["bytes_b64"])
        self.assertIn(b"[alive]", data, f"录制文件里没有命中现场：{cap}")

    def test_authored_bytes_reach_wave_pipeline(self) -> None:
        """波形页吃的就是 tail_bytes 的字节批次 —— RTT 源必须一字节不差。"""
        sm.open_session(self.cfg, "", transport="rtt", log=lambda *a: None)
        payload = b"\x00\x01\x02\x03" + b"\xff\xfe"
        self.tgt.write(payload)
        self.assertTrue(self._wait(lambda: sm.status()["bytes_total"] >= len(payload)))
        chunks = sm.tail_bytes(0, limit=64)["chunks"]
        self.assertEqual(b"".join(base64.b64decode(c["data_b64"]) for c in chunks),
                         payload)


if __name__ == "__main__":
    unittest.main()
