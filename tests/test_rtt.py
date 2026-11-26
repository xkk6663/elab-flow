"""``elab.rtt`` 的单测：ELF 符号 / 控制块 / 环形缓冲 / 定位 / 停核策略 / CLI。

★ 为什么这些用例能当"没有板子也能验收"的证据：

* **ELF**：现场合成 ELF32 与 ELF64（含符号表与字符串表），再拿本机真实
  ARM ELF 与 ``arm-none-eabi-nm`` 交叉核对（有工具链才跑，没有就 skip）。
* **协议**：RAM 里摆一份真的控制块 + 环形缓冲，用 SEGGER 的"留一个空字节"
  写法规避满/空歧义，再用被测 Reader 读回来比字节 —— 包括**跨回绕点**。
* **停核**：假会话记录 ``pause``/``continue`` 的调用，验证 ``auto`` 被拒后
  只降级一次、``running`` 策略**绝不停核**（C38f）。
"""

from __future__ import annotations

import json
import os
import struct
import subprocess
import tempfile
import types
import unittest
from pathlib import Path

from elab import rtt

RAM_BASE = 0x20000000


# ══════════════════════════════════════════════════════════════════
# 合成 ELF（32/64 位各一条路径）
# ══════════════════════════════════════════════════════════════════

def make_elf(symbols: list[tuple[str, int, int]], *, cls: int = 1,
             little: bool = True) -> bytes:
    """``symbols = [(name, value, type)]``，type: 1=object 2=func。"""
    end = "<" if little else ">"
    ehsize = 52 if cls == 1 else 64
    syment = 16 if cls == 1 else 24
    shdr_sz = 40 if cls == 1 else 64

    strtab = b"\x00"
    offsets = []
    for name, _v, _t in symbols:
        offsets.append(len(strtab))
        strtab += name.encode() + b"\x00"
    shstr = b"\x00.symtab\x00.strtab\x00.shstrtab\x00"
    i_sym, i_str, i_shstr = 1, 9, 17

    sym_off = 0x100
    sym_entries = bytearray(syment)                    # 索引 0 = 全 0
    for (name, value, typ), name_off in zip(symbols, offsets):
        info = (1 << 4) | typ                           # GLOBAL
        if cls == 1:
            sym_entries += struct.pack(end + "IIIBBH", name_off, value, 4, info, 0, 1)
        else:
            sym_entries += struct.pack(end + "IBBHQQ", name_off, info, 0, 1, value, 4)
    str_off = sym_off + len(sym_entries)
    shstr_off = str_off + len(strtab)
    shoff = (shstr_off + len(shstr) + 7) & ~7

    out = bytearray(shoff + shdr_sz * 4)
    out[:4] = b"\x7fELF"
    out[4] = cls
    out[5] = 1 if little else 2
    out[6] = 1
    if cls == 1:
        struct.pack_into(end + "HHIIIIIHHHHHH", out, 16,
                         2, 40, 1, 0, 0, shoff, 0, ehsize, 0, 0, shdr_sz, 4, 3)
    else:
        struct.pack_into(end + "HHIQQQIHHHHHH", out, 16,
                         2, 40, 1, 0, 0, shoff, 0, ehsize, 0, 0, shdr_sz, 4, 3)
    out[sym_off:sym_off + len(sym_entries)] = sym_entries
    out[str_off:str_off + len(strtab)] = strtab
    out[shstr_off:shstr_off + len(shstr)] = shstr

    def shdr(i, name, typ, off, size, link=0, entsize=0, info=0):
        if cls == 1:
            struct.pack_into(end + "IIIIIIIIII", out, shoff + i * shdr_sz,
                             name, typ, 0, 0, off, size, link, info, 4, entsize)
        else:
            struct.pack_into(end + "IIQQQQIIQQ", out, shoff + i * shdr_sz,
                             name, typ, 0, 0, off, size, link, info, 8, entsize)

    shdr(0, 0, 0, 0, 0)
    shdr(1, i_sym, 2, sym_off, len(sym_entries), link=2, entsize=syment, info=1)
    shdr(2, i_str, 3, str_off, len(strtab))
    shdr(3, i_shstr, 3, shstr_off, len(shstr))
    return bytes(out)


class TestElf(unittest.TestCase):
    def test_elf32_symbol(self):
        blob = make_elf([("_SEGGER_RTT", 0x20000010, 1), ("main", 0x08000101, 2)])
        sym = rtt.elf_symbol(_write_tmp(blob), "_SEGGER_RTT")
        self.assertEqual(sym.value, 0x20000010)
        self.assertEqual(sym.kind, "object")

    def test_elf64_symbol(self):
        blob = make_elf([("_SEGGER_RTT", 0x0000000020000020, 1)], cls=2)
        sym = rtt.elf_symbol(_write_tmp(blob), "_SEGGER_RTT")
        self.assertEqual(sym.value, 0x20000020)

    def test_elf_missing_symbol(self):
        path = _write_tmp(make_elf([("main", 0x100, 2)]))
        with self.assertRaises(rtt.RttError) as ctx:
            rtt.elf_symbol(path, "_SEGGER_RTT")
        self.assertEqual(ctx.exception.code, "rtt-no-symbol")
        self.assertIn("--addr", ctx.exception.hint)

    def test_not_elf(self):
        with self.assertRaises(rtt.RttError) as ctx:
            rtt.elf_symbols(_write_tmp(b"NOTELF" * 32))
        self.assertEqual(ctx.exception.code, "rtt-bad-elf")

    def test_real_arm_elf_matches_nm(self):
        """真实交叉核对：本机 ARM 工程 ELF vs arm-none-eabi-nm（缺工具就 skip）。"""
        nm = shutil_which("arm-none-eabi-nm")
        elf = Path(".work/f411_boot/f411_boot.elf")
        if not elf.exists():
            self.skipTest("没有真实 ELF 样本")
        syms = rtt.elf_symbols(elf)
        self.assertGreater(len(syms), 100)
        if not nm:
            self.skipTest("没有 arm-none-eabi-nm，只验解析不验基准")
        out = subprocess.run([nm, "--defined-only", str(elf)],
                             capture_output=True, text=True, timeout=60).stdout
        mine: dict[str, list[int]] = {}
        for s in syms:
            mine.setdefault(s.name, []).append(s.value)
        missing = 0
        for line in out.splitlines():
            f = line.split()
            if len(f) < 3:
                continue
            name, value = f[2], int(f[0], 16)
            # nm 会清掉 Thumb 位（bit0），故按"原值或清位值"匹配
            if not any(v == value or (v & ~1) == value for v in mine.get(name, [])):
                missing += 1
        self.assertEqual(missing, 0, f"{missing} 条 nm 符号在解析结果里找不到")


def shutil_which(name: str) -> str:
    from shutil import which
    return which(name) or ""


def _write_tmp(blob: bytes, suffix: str = ".elf") -> str:
    fd, path = tempfile.mkstemp(suffix=suffix)
    with os.fdopen(fd, "wb") as fh:
        fh.write(blob)
    return path


# ══════════════════════════════════════════════════════════════════
# 模拟目标：一份真的控制块 + 环形缓冲
# ══════════════════════════════════════════════════════════════════

class SimTarget:
    """在 RAM 镜像里摆出 RTT 控制块，并按 SEGGER 的写法追加"固件输出"。"""

    def __init__(self, *, cb_addr: int = RAM_BASE, up_size: int = 8,
                 down_size: int = 8, up_buf: int = RAM_BASE + 0x200,
                 down_buf: int = RAM_BASE + 0x300, max_up: int = 3,
                 max_down: int = 3, name: str = "Terminal", total: int = 0x1000,
                 mem: "rtt.RamMem | None" = None):
        # ★ 共享一块 RAM：boot 与 app 的控制块在真实芯片里也是同一片内存，
        #   两个 SimTarget 各自一块的话"切换控制块"根本读不到对方。
        self.mem = mem or rtt.RamMem(bytes(total), RAM_BASE)
        self.cb_addr = cb_addr
        self.up_size, self.down_size = up_size, down_size
        self.up_buf, self.down_buf = up_buf, down_buf
        self.max_up, self.max_down = max_up, max_down
        self._name_ptr = cb_addr + 0x400
        self._w32(self._name_ptr, None, raw=name.encode() + b"\x00")
        self._write_cb()

    # ── 底层 ────────────────────────────────────────────────────
    def _w32(self, addr: int, value: int | None, *, raw: bytes | None = None) -> None:
        if raw is None:
            raw = struct.pack("<I", value or 0)
        self.mem.write(addr, raw)

    def _r32(self, addr: int) -> int:
        return struct.unpack("<I", self.mem.read(addr, 4))[0]

    def _desc(self, base: int, buf: int, size: int, name_ptr: int = 0,
              wr: int = 0, rd: int = 0, flags: int = 0) -> bytes:
        return struct.pack("<IIIIII", name_ptr, buf, size, wr, rd, flags)

    def _write_cb(self) -> None:
        self._w32(self.cb_addr, None, raw=b"SEGGER RTT".ljust(16, b"\x00"))
        self._w32(self.cb_addr + 16, self.max_up)
        self._w32(self.cb_addr + 20, self.max_down)
        for i in range(self.max_up):
            size = self.up_size if i == 0 else 0
            self._w32(self.cb_addr + 24 + i * 24, None,
                      raw=self._desc(self.cb_addr + 24 + i * 24,
                                     self.up_buf if i == 0 else 0, size,
                                     self._name_ptr if i == 0 else 0))
        down_base = self.cb_addr + 24 + self.max_up * 24
        for i in range(self.max_down):
            size = self.down_size if i == 0 else 0
            self._w32(down_base + i * 24, None,
                      raw=self._desc(down_base + i * 24,
                                     self.down_buf if i == 0 else 0, size))

    # ── 观察 / 驱动 ─────────────────────────────────────────────
    def up_desc(self) -> int:
        return self.cb_addr + 24

    def wr(self) -> int:
        return self._r32(self.up_desc() + 12)

    def rd(self) -> int:
        return self._r32(self.up_desc() + 16)

    def fw_write(self, data: bytes) -> int:
        """固件侧 ``SEGGER_RTT_Write`` 的 SKIP 模式：满了就丢，**永远留一个空字节**。"""
        size = self.up_size
        wr, rd = self.wr(), self.rd()
        free = size - ((wr - rd) % size) - 1
        take = min(len(data), free)
        pos = wr
        for i in range(take):
            self.mem.write(self.up_buf + pos, data[i:i + 1])
            pos = (pos + 1) % size
        self._w32(self.up_desc() + 12, pos)
        return take

    def located(self, strategy: str = "addr") -> rtt.Located:
        cb = rtt.parse_cb(self.mem.read(self.cb_addr, rtt.cb_size(self.max_up, self.max_down)),
                          self.cb_addr)
        return rtt.Located(strategy=strategy, addr=self.cb_addr, cb=cb)


# ══════════════════════════════════════════════════════════════════
# 控制块解析
# ══════════════════════════════════════════════════════════════════

class TestControlBlock(unittest.TestCase):
    def test_parse_basic(self):
        sim = SimTarget(up_size=64)
        cb = sim.located().cb
        self.assertEqual(cb.max_up, 3)
        self.assertEqual(cb.ups[0].size, 64)
        self.assertEqual(cb.ups[0].buf_ptr, sim.up_buf)
        self.assertFalse(cb.ups[1].usable)          # 未配置的通道
        self.assertEqual(cb.size, 168)

    def test_down_offset_follows_max_up(self):
        """``MaxNumUpBuffers=2`` 时 down 数组从 24+2*24 开始，不是固定 96。"""
        sim = SimTarget(max_up=2, max_down=2, down_size=32)
        cb = sim.located().cb
        self.assertEqual(cb.size, 24 + 4 * 24)
        self.assertEqual(cb.downs[0].size, 32)
        self.assertEqual(cb.downs[0].buf_ptr, sim.down_buf)

    def test_bad_id(self):
        blob = b"NOTRTT".ljust(32, b"\x00")
        with self.assertRaises(rtt.RttError) as ctx:
            rtt.parse_cb(blob, RAM_BASE)
        self.assertEqual(ctx.exception.code, "rtt-bad-id")

    def test_short_blob(self):
        with self.assertRaises(rtt.RttError) as ctx:
            rtt.parse_cb(b"SEGGER RTT\x00\x00\x00\x00", RAM_BASE)
        self.assertEqual(ctx.exception.code, "rtt-short")

    def test_unconfigured_channel(self):
        sim = SimTarget()
        loc = sim.located()
        with self.assertRaises(rtt.RttError) as ctx:
            rtt.Reader(sim.mem, loc, channel=1)
        self.assertEqual(ctx.exception.code, "rtt-no-channel")
        self.assertIn("通道 1", ctx.exception.message)


# ══════════════════════════════════════════════════════════════════
# 读取：回绕 / 回写 / 落后
# ══════════════════════════════════════════════════════════════════

class TestReader(unittest.TestCase):
    def test_read_and_writeback(self):
        sim = SimTarget(up_size=64)
        sim.fw_write(b"hello rtt\n")
        r = rtt.Reader(sim.mem, sim.located())
        self.assertEqual(r.poll(), b"hello rtt\n")
        self.assertEqual(sim.rd(), sim.wr(), "RdOff 必须回写成 WrOff，否则目标会一直丢数据")
        self.assertEqual(r.poll(), b"", "没有新数据就该返回空")
        self.assertEqual(r.bytes_in, 10)

    def test_wrap_around(self):
        sim = SimTarget(up_size=8)
        r = rtt.Reader(sim.mem, sim.located())
        sim.fw_write(b"12345")
        self.assertEqual(r.poll(), b"12345")
        sim.fw_write(b"6789")                       # 跨回绕点（wr 从 5 → 5）
        self.assertEqual(r.poll(), b"6789")
        sim.fw_write(b"ABCDEFG")
        self.assertEqual(r.poll(), b"ABCDEFG")
        self.assertEqual(r.bytes_in, 16)

    def test_multiple_polls_accumulate(self):
        sim = SimTarget(up_size=16)
        r = rtt.Reader(sim.mem, sim.located())
        got = b""
        for chunk in (b"ab", b"cd", b"ef", b"gh"):
            sim.fw_write(chunk)
            got += r.poll()
        self.assertEqual(got, b"abcdefgh")

    def test_host_behind_is_clamped(self):
        """主机落后到被覆盖：最多读到 size-1，且不能死循环。"""
        sim = SimTarget(up_size=8)
        r = rtt.Reader(sim.mem, sim.located())
        sim.fw_write(b"ABCDEFG")
        sim.fw_write(b"XY")                          # 丢掉一部分
        data = r.poll()
        self.assertLessEqual(len(data), 7)
        self.assertTrue(data)

    def test_bad_descriptor(self):
        sim = SimTarget(up_size=8)
        loc = sim.located()
        sim.mem.write(sim.up_desc() + 12, struct.pack("<I", 99))   # wr 越界
        r = rtt.Reader(sim.mem, loc)
        with self.assertRaises(rtt.RttError) as ctx:
            r.poll()
        self.assertEqual(ctx.exception.code, "rtt-bad-descriptor")

    def test_chunked_read(self):
        sim = SimTarget(up_size=64)
        blob = bytes(range(40))
        sim.fw_write(blob)
        r = rtt.Reader(sim.mem, sim.located(), max_chunk=7)
        self.assertEqual(r.poll(), blob)

    def test_down_channel(self):
        sim = SimTarget(down_size=8)
        r = rtt.Reader(sim.mem, sim.located())
        res = r.write_down(b"cmd\n")
        self.assertEqual(res["written"], 4)
        self.assertEqual(sim.mem.read(sim.down_buf, 4), b"cmd\n")
        # 再写超过剩余空间（8-1=7，已用 4 → 只能再写 3）
        res2 = r.write_down(b"abcdef")
        self.assertEqual(res2["written"], 3)
        self.assertEqual(res2["dropped"], 3)

    def test_down_unavailable(self):
        sim2 = SimTarget(down_size=0)
        r2 = rtt.Reader(sim2.mem, sim2.located())
        res = r2.write_down(b"x")
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "rtt-no-channel")


# ══════════════════════════════════════════════════════════════════
# 定位：三选一 + 回报
# ══════════════════════════════════════════════════════════════════

class TestLocate(unittest.TestCase):
    def test_addr(self):
        sim = SimTarget()
        loc = rtt.locate(sim.mem, addr=sim.cb_addr)
        self.assertEqual(loc.strategy, "addr")
        self.assertEqual(loc.addr, sim.cb_addr)
        self.assertEqual(loc.cb.ups[0].name, "Terminal")

    def test_elf_then_scan(self):
        sim = SimTarget(cb_addr=RAM_BASE + 0x40)
        elf = _write_tmp(make_elf([("_SEGGER_RTT", RAM_BASE + 0x40, 1)]))
        loc = rtt.locate(sim.mem, elf=elf, regions=[(RAM_BASE, 0x1000)])
        self.assertEqual(loc.strategy, "elf")
        self.assertEqual(loc.addr, RAM_BASE + 0x40)

    def test_stale_elf_falls_back_to_scan(self):
        """ELF 还是上一版固件（地址处没控制块）→ 继续扫描并在 notes 里说明。"""
        sim = SimTarget(cb_addr=RAM_BASE + 0xC0)
        elf = _write_tmp(make_elf([("_SEGGER_RTT", RAM_BASE + 0x400, 1)]))
        loc = rtt.locate(sim.mem, elf=elf, regions=[(RAM_BASE, 0x1000)])
        self.assertEqual(loc.strategy, "scan")
        self.assertEqual(loc.addr, RAM_BASE + 0xC0)
        self.assertTrue(any("不是同一版" in n for n in loc.notes))
        self.assertEqual([t["strategy"] for t in loc.tried], ["elf", "scan"])
        self.assertFalse(loc.tried[0]["ok"])

    def test_scan_unaligned(self):
        sim = SimTarget(cb_addr=RAM_BASE + 0x1D)     # 故意错位
        hits = rtt.scan_regions(sim.mem, [(RAM_BASE, 0x1000)])
        self.assertEqual(hits, [RAM_BASE + 0x1D])
        loc = rtt.locate(sim.mem, addr=None, regions=[(RAM_BASE, 0x1000)])
        self.assertEqual(loc.strategy, "scan")

    def test_not_found_reports_tried(self):
        mem = rtt.RamMem(bytes(0x100), RAM_BASE)
        with self.assertRaises(rtt.RttError) as ctx:
            rtt.locate(mem, addr=None, regions=[(RAM_BASE, 0x100)])
        self.assertEqual(ctx.exception.code, "rtt-not-found")
        self.assertIn("scan", ctx.exception.hint)

    def test_bad_explicit_addr(self):
        sim = SimTarget()
        with self.assertRaises(rtt.RttError) as ctx:
            rtt.locate(sim.mem, addr=RAM_BASE + 0x800)
        self.assertEqual(ctx.exception.code, "rtt-bad-addr")

    def test_region_parse(self):
        self.assertEqual(rtt.parse_region("0x20000000:0x20000"), (RAM_BASE, 0x20000))
        self.assertEqual(rtt.parse_region("0x20000000+128K"), (RAM_BASE, 131072))
        with self.assertRaises(rtt.RttError):
            rtt.parse_region("0x20000000")

    def test_default_ram_region(self):
        chip = {"memory": {"ram": {"origin": "0x20000000", "length": "0x20000"}}}
        self.assertEqual(rtt.default_ram_region(chip), [(RAM_BASE, 0x20000)])
        self.assertEqual(rtt.default_ram_region({}), [])


# ══════════════════════════════════════════════════════════════════
# 停机策略（C38f）
# ══════════════════════════════════════════════════════════════════

class FakeSess:
    """假调试会话：记录 pause/continue，可选"运行态读必失败"。"""

    def __init__(self, mem: rtt.RamMem, *, refuse_running: bool = True):
        self.mem = mem
        self.state = "running"
        self.stop_seq = 0
        self.refuse_running = refuse_running
        self.calls: list[str] = []
        self.waits: list[tuple[int, float]] = []

    def peek_memory(self, addr: int, size: int):
        if self.state == "running" and self.refuse_running:
            return None
        return self.mem.read(addr, size)

    def poke_memory(self, addr: int, data: bytes) -> bool:
        if self.state == "running" and self.refuse_running:
            return False
        self.mem.write(addr, data)
        return True

    def control(self, action: str, **kw) -> dict:
        self.calls.append(action)
        if action == "pause":
            self.state = "stopped"
        elif action == "continue":
            self.state = "running"
        return {"state": self.state}

    def wait_stop(self, seq: int, timeout: float) -> bool:
        self.waits.append((seq, timeout))
        return True


class TestHaltPolicy(unittest.TestCase):
    def test_auto_degrades_once_and_resumes(self):
        sim = SimTarget(up_size=32)
        sim.fw_write(b"hi\n")
        sess = FakeSess(sim.mem, refuse_running=True)
        logs: list[str] = []
        mem = rtt.GdbMem(sess, halt_mode="auto", log=logs.append)
        data = mem.read(sim.cb_addr, 24)
        self.assertEqual(len(data), 24)
        self.assertTrue(mem.needs_halt)
        self.assertEqual(sess.calls.count("pause"), 1)
        self.assertEqual(sess.calls.count("continue"), 1, "停核读完必须放开")
        self.assertEqual(sess.state, "running")
        self.assertTrue(any("停核轮询" in m for m in logs))
        # 第二次读不再"试错"，直接按停核读
        mem.read(sim.cb_addr, 24)
        self.assertEqual(sess.calls.count("pause"), 2)

    def test_running_mode_never_halts(self):
        sim = SimTarget()
        sess = FakeSess(sim.mem, refuse_running=True)
        mem = rtt.GdbMem(sess, halt_mode="running")
        with self.assertRaises(rtt.RttError) as ctx:
            mem.read(sim.cb_addr, 16)
        self.assertEqual(ctx.exception.code, "rtt-need-halt")
        self.assertEqual(sess.calls, [], "running 策略下绝不允许停核")

    def test_halt_mode_skips_probe(self):
        sim = SimTarget()
        sess = FakeSess(sim.mem, refuse_running=False)   # 即使能后台读也不读
        mem = rtt.GdbMem(sess, halt_mode="halt")
        mem.read(sim.cb_addr, 16)
        self.assertEqual(sess.calls, ["pause", "continue"])

    def test_background_read_works(self):
        """后端支持运行态读时：一次停核都不该发生。"""
        sim = SimTarget()
        sess = FakeSess(sim.mem, refuse_running=False)
        mem = rtt.GdbMem(sess, halt_mode="auto")
        mem.read(sim.cb_addr, 16)
        self.assertFalse(mem.needs_halt)
        self.assertEqual(sess.calls, [])

    def test_bad_mode(self):
        with self.assertRaises(rtt.RttError):
            rtt.GdbMem(FakeSess(rtt.RamMem(bytes(64), RAM_BASE)), halt_mode="whatever")

    def test_halt_does_not_double_wait(self):
        """C38p：``control("pause")`` 内部已 ``wait_stop``，``_halt`` 不得再等一次。

        为什么这条要单测：重复等的是一个**永远不会到的** stop_seq，每次死等到
        ``wait_stop_s`` 超时。实测一次 `locate` 停核 5 次 → 白等 10s，
        `elab rtt tail` 整条命令 15s 里有 10s 花在这儿（修完 15.6s → 3.2s）。
        """
        sim = SimTarget()
        sess = FakeSess(sim.mem, refuse_running=True)
        mem = rtt.GdbMem(sess, halt_mode="halt")
        mem.read(sim.cb_addr, 16)
        self.assertEqual(sess.calls, ["pause", "continue"])
        self.assertEqual(sess.waits, [], "重复 wait_stop = 每次白等满超时")


class TestDebugMemChannel(unittest.TestCase):
    """MI 的 ``^error`` 是正常返回的记录，不判它会把"没写进去"当成功。"""

    class _Gdb:
        def __init__(self, cls: str):
            self.cls = cls
            self.cmds: list[str] = []

        def command(self, cmd: str, timeout: float = 5.0) -> dict:
            self.cmds.append(cmd)
            return {"token": "1", "kind": "result", "cls": self.cls,
                    "text": None, "results": {}}

    def _sess(self, cls: str):
        from elab.debugsession import DebugSession
        sess = DebugSession.__new__(DebugSession)
        sess._gdb = self._Gdb(cls)
        return sess

    def test_poke_error_is_failure(self):
        sess = self._sess("error")
        self.assertFalse(sess.poke_memory(0x20000000, b""))

    def test_poke_done_is_success(self):
        sess = self._sess("done")
        self.assertTrue(sess.poke_memory(0x20000000, b""))

    def test_peek_error_is_none(self):
        sess = self._sess("error")
        self.assertIsNone(sess.peek_memory(0x20000000, 4))

    def test_peek_limits(self):
        sess = self._sess("done")
        self.assertIsNone(sess.peek_memory(0x20000000, 0))
        self.assertIsNone(sess.peek_memory(0x20000000, 4097))


# ══════════════════════════════════════════════════════════════════
# 双控制块切换（C38e）
# ══════════════════════════════════════════════════════════════════

class TestRelocate(unittest.TestCase):
    def test_switch_to_producing_block(self):
        boot = SimTarget(cb_addr=RAM_BASE, up_size=32, up_buf=RAM_BASE + 0x200)
        app = SimTarget(cb_addr=RAM_BASE + 0x600, up_size=32,
                        up_buf=RAM_BASE + 0x700, mem=boot.mem)
        # boot 先产出，主机读它
        boot.fw_write(b"boot\n")
        src = rtt.Source(boot.mem, boot.located(), staleness_s=0.0, log=lambda *_: None)
        self.assertEqual(src.pump(), b"boot\n")
        # 跳 app：boot 不再动，app 开始产出
        app.fw_write(b"app-alive\n")
        src.rescan = lambda: app.located("scan")
        moved = src.maybe_relocate()
        self.assertIsNotNone(moved)
        self.assertEqual(moved["to"], hex(RAM_BASE + 0x600))
        self.assertEqual(src.take_pending(), b"app-alive\n")
        self.assertEqual(src.reader.loc.addr, RAM_BASE + 0x600)

    def test_silent_candidate_is_not_switched_to(self):
        boot = SimTarget(cb_addr=RAM_BASE, up_size=32)
        app = SimTarget(cb_addr=RAM_BASE + 0x600, up_size=32,
                        up_buf=RAM_BASE + 0x700, mem=boot.mem)
        src = rtt.Source(boot.mem, boot.located(), staleness_s=0.0, log=lambda *_: None)
        src.rescan = lambda: app.located("scan")
        self.assertIsNone(src.maybe_relocate(), "新块没数据就不该切")
        self.assertEqual(src.reader.loc.addr, RAM_BASE)


# ══════════════════════════════════════════════════════════════════
# RttIO：与 SerialIO 同形（C38a 的接入缝）
# ══════════════════════════════════════════════════════════════════

class TestRttIO(unittest.TestCase):
    def test_contract(self):
        sim = SimTarget(up_size=64)
        sim.fw_write(b"line1\n")
        src = rtt.Source(sim.mem, sim.located(), log=lambda *_: None)
        io = rtt.RttIO(src, label="rtt:0", poll_s=0.005)
        with io:
            # SerialIO 契约：read(n) / write(bytes) / backend / label
            self.assertEqual(io.backend, "rtt")
            self.assertEqual(io.label, "rtt:0")
            buf = b""
            for _ in range(60):
                buf += io.read(64)
                if b"\n" in buf:
                    break
                import time as _t
                _t.sleep(0.01)
            self.assertIn(b"line1\n", buf)
            self.assertEqual(io.write(b"cmd\n"), 4)
            self.assertEqual(sim.mem.read(sim.down_buf, 4), b"cmd\n")


# ══════════════════════════════════════════════════════════════════
# CLI：离线镜像端到端（没有探针也能跑）
# ══════════════════════════════════════════════════════════════════

class TestCli(unittest.TestCase):
    def _image_with_log(self) -> tuple[str, bytes]:
        sim = SimTarget(up_size=64)
        sim.fw_write(b"[boot] tick=1\n")
        blob = sim.mem.read(RAM_BASE, 0x1000)
        fd, path = tempfile.mkstemp(suffix=".bin")
        with os.fdopen(fd, "wb") as fh:
            fh.write(blob)
        return path, blob

    def _args(self, **kw):
        base = dict(project="", elf="", symbol="_SEGGER_RTT", addr="", scan=[],
                    channel=0, halt="auto", ram_image="", base="", json=True,
                    rtt_cmd="find", duration=0, max_bytes=0, poll_ms=5,
                    rescan_on_stall=False, record="", hex=False)
        base.update(kw)
        return types.SimpleNamespace(**base)

    def test_find_json(self):
        from elab.__main__ import cmd_rtt
        img, _ = self._image_with_log()
        args = self._args(ram_image=img)
        args.base = hex(RAM_BASE)
        import contextlib
        import io as iomod
        buf = iomod.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cmd_rtt(None, args)
        self.assertEqual(rc, 0, buf.getvalue())
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["strategy"], "scan")
        self.assertEqual(payload["control_block"]["up"][0]["name"], "Terminal")

    def test_tail_ends_at_max_bytes(self):
        from elab.__main__ import cmd_rtt
        img, _ = self._image_with_log()
        args = self._args(ram_image=img, rtt_cmd="tail", max_bytes=13)
        args.base = hex(RAM_BASE)
        import contextlib
        import io as iomod
        out = iomod.StringIO()
        err = iomod.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cmd_rtt(None, args)
        self.assertEqual(rc, 0, err.getvalue())
        events = [json.loads(line) for line in out.getvalue().splitlines() if line.startswith("{")]
        self.assertEqual(events[0]["event"], "open")
        self.assertEqual(events[-1]["event"], "done")
        self.assertGreaterEqual(events[-1]["bytes"], 13)
        self.assertTrue(events[-1]["ok"])

    def test_find_without_input(self):
        from elab.__main__ import cmd_rtt
        args = self._args()
        import contextlib
        import io as iomod
        buf = iomod.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cmd_rtt(None, args)
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(buf.getvalue())["code"], "rtt-bad-request")


if __name__ == "__main__":
    unittest.main()
