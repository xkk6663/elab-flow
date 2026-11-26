"""elab.rtt —— SEGGER RTT 的**主机侧**实现（C38）。

为什么是"主机侧自己读 RAM"，而不是让 openocd 转发
--------------------------------------------------
本机实测（2026-11-26）：

* AT32 的 openocd ``0.11.0+dev`` 的 ``help rtt`` 只有 ``rtt server start/stop``，
  没有 ``rtt setup``；二进制里 **0 处** ``SEGGER RTT`` 字符串 —— 它既不搜控制块
  也没有启动引擎的命令。``openocd -c "rtt server start 9090 0"`` 在**没有目标**
  的情况下都会打印 "Listening on port 9090"，连上却永远没有数据。
* ESP-IDF 的 openocd ``v0.12.0`` 多了 ``[message]`` 参数、二进制里**有** 1 处
  ``SEGGER RTT``（具备扫描能力），但它属于另一套安装，且本机现在没有探针在。

所以 v1 不把 RTT 建在 openocd 的 RTT 特性上：**用我们已经在用的调试通道直接读写
目标 RAM**。好处是探针换了、openocd 版本换了都不影响；代价是内存读在多数后端
要求目标停机，因此 :class:`GdbMem` 提供 ``auto`` 策略：先按"运行态可读"试一次，
被拒绝就退回"停一下读一批再放开"，并把这次降级**明确记进报告**（C38f 要求
"读取时暂停必须声明代价"，不是偷偷停核）。

分层
----
::

    ELF 符号 ─┐
    指定地址 ─┼─→ locate() ─→ Located(strategy, cb) ─→ Reader ─→ bytes ─→ 既有 serialmon 链路
    RAM 扫描 ─┘        │                                  │
                       └ 三选一必须回报 tried（C38b）      └ RdOff 回写 / 回绕 / 跨块

本模块**不含**任何行解析、波形、触发、录制 —— 那些在 ``serialmon`` 里（C38a）。
:class:`RttIO` 只是把字节包成与 ``serialport.SerialIO`` 同形的 IO，好让既有链路
原样消费。
"""

from __future__ import annotations

import contextlib
import struct
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

#: 控制块标识串（SEGGER 固定 16 字节字段，NUL 填充）
CB_ID = b"SEGGER RTT"
#: ``acID[16]``
ID_FIELD = 16
#: 一个缓冲区描述符 = sName/pBuffer/Size/WrOff/RdOff/Flags 六个 32 位字
DESC = 24
#: ``acID[16] + MaxNumUpBuffers + MaxNumDownBuffers``
CB_FIXED = ID_FIELD + 8
#: SEGGER 默认的通道数上限（编译期常量，可在固件里改大）
MAX_BUFFERS = 3
#: 默认配置下的控制块大小：24 + 3*24 + 3*24 = 168
CB_SIZE = CB_FIXED + 2 * MAX_BUFFERS * DESC
#: 单个环形缓冲的上限。超过这个数基本等于"描述符读错了"，不是真缓冲区。
MAX_BUF_SIZE = 1 << 20
#: 默认符号名
DEFAULT_SYMBOL = "_SEGGER_RTT"
#: 扫描时每片读多少（一次 MI 读 4K 是实测较稳的折中）
SCAN_CHUNK = 4096


class RttError(RuntimeError):
    """RTT 侧错误：``code`` 可供程序判断，``hint`` 是给人看的下一步。"""

    def __init__(self, code: str, message: str, hint: str = ""):
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint

    def as_dict(self) -> dict:
        out = {"ok": False, "code": self.code, "error": self.message}
        if self.hint:
            out["hint"] = self.hint
        return out

    def __str__(self) -> str:                       # pragma: no cover - 展示用
        return f"{self.message}（{self.code}）" + (f" —— {self.hint}" if self.hint else "")


# ══════════════════════════════════════════════════════════════════
# 1. ELF 符号（纯标准库）
#
# 为什么不用 nm/readelf：产线/CI 机器上不一定有 binutils，而"找 _SEGGER_RTT"
# 只需要读一个小节表。格式是固定的，自己解比拉一个外部依赖更可控。
# ══════════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class Symbol:
    name: str
    value: int
    size: int
    shndx: int
    kind: str            # object / func / other

    def as_dict(self) -> dict:
        return {"name": self.name, "value": hex(self.value),
                "size": self.size, "shndx": self.shndx, "kind": self.kind}


def _elf_header(data: bytes) -> dict:
    """解 ELF 头，返回 ``{endian, cls, shoff, shentsize, shnum}``。"""
    if len(data) < 0x34 or data[:4] != b"\x7fELF":
        raise RttError("rtt-bad-elf", "不是 ELF 文件（魔数不符）",
                       "传构建产物里的 *.elf，不是 *.bin/*.hex")
    cls = data[4]                     # 1=ELF32 2=ELF64
    enc = data[5]                     # 1=LE 2=BE
    if cls not in (1, 2) or enc not in (1, 2):
        raise RttError("rtt-bad-elf", f"不支持的 ELF 编码（class={cls} data={enc}）")
    end = "<" if enc == 1 else ">"
    if cls == 1:
        shoff, = struct.unpack_from(end + "I", data, 0x20)
        shentsize, shnum = struct.unpack_from(end + "HH", data, 0x2E)
    else:
        shoff, = struct.unpack_from(end + "Q", data, 0x28)
        shentsize, shnum = struct.unpack_from(end + "HH", data, 0x3A)
    if not shoff or not shnum:
        raise RttError("rtt-no-symtab", "ELF 没有节表（被 strip 得太狠？）",
                       "换一个带符号表的 ELF，或用 --addr 直接指定控制块地址")
    return {"endian": end, "cls": cls, "shoff": shoff,
            "shentsize": shentsize or (40 if cls == 1 else 64), "shnum": shnum}


def _elf_sections(data: bytes, hdr: dict) -> list[dict]:
    end, cls = hdr["endian"], hdr["cls"]
    fmt = end + ("IIIIIIIIII" if cls == 1 else "IIQQQQIIQQ")
    need = struct.calcsize(fmt)
    out = []
    for i in range(hdr["shnum"]):
        off = hdr["shoff"] + i * hdr["shentsize"]
        if off + need > len(data):
            break
        v = struct.unpack_from(fmt, data, off)
        out.append({"name": v[0], "type": v[1], "flags": v[2], "addr": v[3],
                    "offset": v[4], "size": v[5], "link": v[6], "info": v[7],
                    "align": v[8], "entsize": v[9]})
    return out


def _cstr(data: bytes, off: int, cap: int = 256) -> str:
    if off < 0 or off >= len(data):
        return ""
    end = data.find(b"\x00", off, min(len(data), off + cap))
    if end < 0:
        end = min(len(data), off + cap)
    return data[off:end].decode("utf-8", "replace")


def elf_symbols(path: str | Path) -> list[Symbol]:
    """列出 ELF 里的静态符号（``SHT_SYMTAB``，不含动态符号表）。"""
    data = Path(path).read_bytes()
    hdr = _elf_header(data)
    secs = _elf_sections(data, hdr)
    end, cls = hdr["endian"], hdr["cls"]
    sym_fmt = end + ("IIIBBH" if cls == 1 else "IBBHQQ")
    sym_need = struct.calcsize(sym_fmt)
    out: list[Symbol] = []
    for sec in secs:
        if sec["type"] not in (2, 11):          # SYMTAB / DYNSYM
            continue
        if sec["link"] >= len(secs):
            continue
        strtab = secs[sec["link"]]
        base, size = sec["offset"], sec["size"]
        if not size or base + size > len(data):
            continue
        step = sec["entsize"] or sym_need
        for off in range(base, base + size - sym_need + 1, step):
            if cls == 1:
                name_o, value, sz, info, _other, shndx = struct.unpack_from(sym_fmt, data, off)
            else:
                name_o, info, _other, shndx, value, sz = struct.unpack_from(sym_fmt, data, off)
            if not name_o or not shndx:          # 未定义符号
                continue
            name = _cstr(data, strtab["offset"] + name_o)
            if not name:
                continue
            typ = info & 0xF
            out.append(Symbol(name=name, value=value, size=sz, shndx=shndx,
                              kind={1: "object", 2: "func"}.get(typ, "other")))
    return out


def elf_symbol(path: str | Path, name: str = DEFAULT_SYMBOL) -> Symbol:
    """取符号（找不到抛 ``rtt-no-symbol``，并给出可执行的替代方案）。"""
    sym = elf_symbol_opt(path, name)
    if sym is None:
        raise RttError(
            "rtt-no-symbol",
            f"ELF 里没有符号 {name}（{Path(path).name}）",
            "① 固件没链接 RTT 实现；② 被 strip 了 → 用 `--addr 0x...` 或 `--scan`；"
            "③ 自定义符号名 → `--symbol`")
    return sym


def elf_symbol_opt(path: str | Path, name: str = DEFAULT_SYMBOL) -> Symbol | None:
    try:
        syms = elf_symbols(path)
    except RttError:
        raise
    except OSError as exc:
        raise RttError("rtt-bad-elf", f"读不了 ELF：{exc}")
    best = None
    for sym in syms:
        if sym.name != name:
            continue
        # 同名可能有多个（局部 + 全局）：优先 object，其次 value 非 0
        if best is None or (sym.kind == "object" and best.kind != "object"):
            best = sym
    return best


# ══════════════════════════════════════════════════════════════════
# 2. 控制块与缓冲区
# ══════════════════════════════════════════════════════════════════

@dataclass
class Buffer:
    """``SEGGER_RTT_BUFFER_UP`` / ``_DOWN`` 的同一份布局（6 个 32 位字）。"""

    name_ptr: int = 0
    buf_ptr: int = 0
    size: int = 0
    wr_off: int = 0
    rd_off: int = 0
    flags: int = 0
    name: str = ""

    @property
    def usable(self) -> bool:
        return bool(self.buf_ptr) and 0 < self.size <= MAX_BUF_SIZE

    @property
    def used(self) -> int:
        return (self.wr_off - self.rd_off) % self.size if self.size else 0

    def as_dict(self) -> dict:
        return {"name": self.name, "name_ptr": hex(self.name_ptr),
                "buf_ptr": hex(self.buf_ptr), "size": self.size,
                "wr_off": self.wr_off, "rd_off": self.rd_off,
                "flags": self.flags, "used": self.used,
                "usable": self.usable}


@dataclass
class ControlBlock:
    addr: int
    max_up: int
    max_down: int
    ups: list[Buffer] = field(default_factory=list)
    downs: list[Buffer] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def size(self) -> int:
        return CB_FIXED + (self.max_up + self.max_down) * DESC

    def up(self, ch: int) -> Buffer:
        if ch < 0 or ch >= len(self.ups):
            raise RttError("rtt-no-channel", f"通道 {ch} 不存在（共 {len(self.ups)} 路）",
                           "先 `elab rtt find` 看通道列表")
        buf = self.ups[ch]
        if not buf.usable:
            raise RttError("rtt-no-channel",
                           f"通道 {ch} 未启用（Size={buf.size}，buf_ptr={hex(buf.buf_ptr)}）",
                           "固件侧没有配置这条 up buffer（SEGGER_RTT_ConfigUpBuffer）")
        return buf

    def down(self, ch: int) -> Buffer:
        if ch < 0 or ch >= len(self.downs):
            raise RttError("rtt-no-channel", f"下行通道 {ch} 不存在（共 {len(self.downs)} 路）")
        buf = self.downs[ch]
        if not buf.usable:
            raise RttError("rtt-no-channel", f"下行通道 {ch} 未启用")
        return buf

    def as_dict(self) -> dict:
        return {"addr": hex(self.addr), "size": self.size,
                "max_up": self.max_up, "max_down": self.max_down,
                "up": [b.as_dict() for b in self.ups],
                "down": [b.as_dict() for b in self.downs],
                "notes": list(self.notes)}


def parse_cb(blob: bytes, addr: int) -> ControlBlock:
    """解析控制块头部 + 描述符。

    只解析**控制块自己声明的**通道数（``MaxNumUpBuffers``/``MaxNumDownBuffers``）：
    down 数组的起点是 ``24 + max_up*24``，不是固定 96 —— 固件把通道数调成 2 时
    按固定偏移读会把 up[2] 当成 down[0]。
    """
    if len(blob) < CB_FIXED:
        raise RttError("rtt-short", f"控制块头不足（读到 {len(blob)} 字节，至少 {CB_FIXED}）",
                       "地址不对或目标还没初始化 RTT")
    ident = blob[:ID_FIELD].split(b"\x00", 1)[0]
    if ident != CB_ID:
        raise RttError("rtt-bad-id",
                       f"偏移处不是 SEGGER 控制块（标识 {ident!r}）",
                       "地址错了：用 `elab rtt find --scan` 让工具自己找")
    max_up, max_down = struct.unpack_from("<ii", blob, ID_FIELD)
    notes: list[str] = []
    if max_up <= 0 or max_down < 0:
        raise RttError("rtt-bad-cb", f"通道数不合理（up={max_up} down={max_down}）",
                       "控制块可能只初始化了一半：让目标跑起来再试")
    if max_up > MAX_BUFFERS:
        notes.append(f"MaxNumUpBuffers={max_up} 超过默认 {MAX_BUFFERS}，只解析前 {MAX_BUFFERS} 路")
    if max_down > MAX_BUFFERS:
        notes.append(f"MaxNumDownBuffers={max_down} 超过默认 {MAX_BUFFERS}，只解析前 {MAX_BUFFERS} 路")
    ups: list[Buffer] = []
    downs: list[Buffer] = []
    for i in range(min(max_up, MAX_BUFFERS)):
        off = CB_FIXED + i * DESC
        if off + DESC > len(blob):
            notes.append(f"up[{i}] 描述符缺失（控制块被截断）")
            break
        ups.append(_parse_desc(blob, off))
    down_base = CB_FIXED + max_up * DESC
    for i in range(min(max_down, MAX_BUFFERS)):
        off = down_base + i * DESC
        if off + DESC > len(blob):
            notes.append(f"down[{i}] 描述符缺失（控制块被截断）")
            break
        downs.append(_parse_desc(blob, off))
    cb = ControlBlock(addr=addr, max_up=max_up, max_down=max_down,
                      ups=ups, downs=downs, notes=notes)
    for i, buf in enumerate(ups):
        if buf.size and not buf.usable:
            notes.append(f"up[{i}] 描述符不可用（size={buf.size} buf_ptr={hex(buf.buf_ptr)}）")
        if buf.size and (buf.wr_off >= buf.size or buf.rd_off >= buf.size):
            notes.append(f"up[{i}] 偏移越界（wr={buf.wr_off} rd={buf.rd_off} size={buf.size}）"
                         "—— 控制块可能刚被重置")
    return cb


def _parse_desc(blob: bytes, off: int) -> Buffer:
    name_ptr, buf_ptr, size, wr, rd, flags = struct.unpack_from("<IIIIII", blob, off)
    return Buffer(name_ptr=name_ptr, buf_ptr=buf_ptr, size=size,
                  wr_off=wr, rd_off=rd, flags=flags)


def cb_size(max_up: int, max_down: int) -> int:
    return CB_FIXED + (max(0, max_up) + max(0, max_down)) * DESC


# ══════════════════════════════════════════════════════════════════
# 3. 定位（C38b：三选一必须回报用了哪个、试过什么）
# ══════════════════════════════════════════════════════════════════

@dataclass
class Located:
    strategy: str                      # addr / elf / scan
    addr: int
    cb: ControlBlock
    tried: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"ok": True, "strategy": self.strategy, "addr": hex(self.addr),
                "control_block": self.cb.as_dict(), "tried": list(self.tried),
                "notes": list(self.notes)}


def _read_cb(mem: "MemAccess", addr: int, *, resolve_names: bool = True) -> ControlBlock:
    """读控制块：先读头拿到通道数，再按需读全 —— 不假设 168 字节。"""
    head = mem.read(addr, CB_FIXED)
    ident = head[:ID_FIELD].split(b"\x00", 1)[0]
    if ident != CB_ID:
        raise RttError("rtt-bad-id", f"{hex(addr)} 处不是 SEGGER 控制块（标识 {ident!r}）")
    max_up, max_down = struct.unpack_from("<ii", head, ID_FIELD)
    total = cb_size(max_up, max_down)
    blob = head if total <= CB_FIXED else mem.read(addr, min(total, MAX_BUF_SIZE))
    cb = parse_cb(blob, addr)
    if resolve_names:
        for buf in [*cb.ups, *cb.downs]:
            if buf.name_ptr and buf.usable:
                buf.name = _read_cstr(mem, buf.name_ptr)
    return cb


def _read_cstr(mem: "MemAccess", ptr: int, cap: int = 32) -> str:
    try:
        raw = mem.read(ptr, cap)
    except RttError:
        return ""
    raw = raw.split(b"\x00", 1)[0]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return ""
    return text if all(32 <= ord(c) < 127 for c in text) else ""


def scan_regions(mem: "MemAccess", regions: list[tuple[int, int]], *,
                 log=None) -> list[int]:
    """在给定区域里搜标识串，返回候选地址（按出现顺序）。"""
    hits: list[int] = []
    for base, length in regions:
        if length <= 0:
            continue
        off = 0
        tail = b""
        while off < length:
            take = min(SCAN_CHUNK, length - off)
            try:
                chunk = mem.read(base + off, take)
            except RttError as exc:
                if log:
                    log(f"[rtt] 扫描 {hex(base + off)} 失败：{exc.message}")
                break
            blob = tail + chunk
            start = 0
            while True:
                idx = blob.find(CB_ID, start)
                if idx < 0:
                    break
                addr = base + off - len(tail) + idx
                if addr not in hits:
                    hits.append(addr)
                start = idx + 1
            tail = blob[-(len(CB_ID) - 1):] if len(blob) >= len(CB_ID) - 1 else blob
            off += take
    return hits


def locate(mem: "MemAccess", *, elf: str | Path | None = None,
           addr: int | None = None, regions: list[tuple[int, int]] | None = None,
           symbol: str = DEFAULT_SYMBOL, log=None) -> Located:
    """定位控制块：``addr``（显式） → ``elf``（符号） → ``regions``（扫描）。

    三个都试过还找不到就抛 ``rtt-not-found``，并把 ``tried`` 原样带出去 ——
    "没找到"和"固件没输出"是两件事，前者必须能自证试过什么（C38b）。
    """
    tried: list[dict] = []
    notes: list[str] = []
    if addr is not None:
        try:
            cb = _read_cb(mem, addr)
            tried.append({"strategy": "addr", "ok": True, "addr": hex(addr)})
            return Located(strategy="addr", addr=addr, cb=cb, tried=tried, notes=notes)
        except RttError as exc:
            tried.append({"strategy": "addr", "ok": False, "addr": hex(addr),
                          "why": exc.message})
            notes.append(f"指定地址 {hex(addr)} 不可用：{exc.message}")
            if elf is None and not regions:
                raise RttError("rtt-bad-addr", f"{hex(addr)} 处不是 RTT 控制块：{exc.message}",
                               "去掉 --addr 用 --scan，或从 ELF 取符号（--elf）")
    if elf:
        try:
            sym = elf_symbol(elf, symbol)
        except RttError as exc:
            tried.append({"strategy": "elf", "ok": False, "why": exc.message})
            if not regions and addr is None:
                raise
        else:
            try:
                cb = _read_cb(mem, sym.value)
                tried.append({"strategy": "elf", "ok": True, "addr": hex(sym.value),
                              "symbol": symbol, "size": sym.size})
                return Located(strategy="elf", addr=sym.value, cb=cb,
                               tried=tried, notes=notes)
            except RttError as exc:
                tried.append({"strategy": "elf", "ok": False, "addr": hex(sym.value),
                              "symbol": symbol, "why": exc.message})
                notes.append(f"ELF 符号 {symbol}={hex(sym.value)} 处读不到控制块：{exc.message}"
                             "（ELF 与板上固件可能不是同一版）")
    if regions:
        hits = scan_regions(mem, regions, log=log)
        tried.append({"strategy": "scan", "ok": bool(hits),
                      "regions": [f"{hex(b)}+{hex(n)}" for b, n in regions],
                      "hits": [hex(h) for h in hits]})
        if len(hits) > 1:
            notes.append(f"扫描命中 {len(hits)} 处，取第一处 {hex(hits[0])}；"
                         f"其余：{', '.join(hex(h) for h in hits[1:])}")
        for hit in hits:
            try:
                cb = _read_cb(mem, hit)
            except RttError:
                continue
            return Located(strategy="scan", addr=hit, cb=cb, tried=tried, notes=notes)
    hint = ("① 固件没链接 RTT（查 _SEGGER_RTT 符号）；② 目标还没跑到 RTT 初始化；"
            "③ 扫描区域不对（RAM 起始/长度取自 chips/*.yaml，可用 --scan 覆盖）")
    raise RttError("rtt-not-found", "没找到 RTT 控制块", hint + (f"；已试：{tried}" if tried else ""))


# ══════════════════════════════════════════════════════════════════
# 4. 内存通道
# ══════════════════════════════════════════════════════════════════

class MemAccess:
    """最小内存通道：``read(addr, n)`` / ``write(addr, data)``。

    ``burst()`` 是**一段连续访问的作用域**：需要停核的后端在这里停一次、
    做完一批读写再放开，而不是每次 read 都停/开（那会把目标拖成幻灯片）。
    """

    backend = "mem"
    #: 是否已确认"运行态不可读"（GdbMem 用）
    needs_halt = False
    halts = 0

    def read(self, addr: int, n: int) -> bytes:
        raise NotImplementedError

    def write(self, addr: int, data: bytes) -> None:
        raise NotImplementedError

    @contextlib.contextmanager
    def burst(self):
        yield self

    def describe(self) -> dict:
        return {"backend": self.backend, "needs_halt": self.needs_halt,
                "halts": self.halts}


class RamMem(MemAccess):
    """把一段 RAM 镜像当成目标（离线分析 / 单测）。越界不返回短包，直接报错。"""

    backend = "ram-image"

    def __init__(self, image: bytes, base: int):
        self.base = int(base)
        self._buf = bytearray(image)
        self.writes = 0

    def _span(self, addr: int, n: int) -> tuple[int, int]:
        off = int(addr) - self.base
        if off < 0 or n < 0 or off + n > len(self._buf):
            raise RttError("rtt-mem-fault",
                           f"离线镜像只有 {hex(self.base)}..{hex(self.base + len(self._buf))}，"
                           f"读不到 {hex(addr)}+{n}")
        return off, n

    def read(self, addr: int, n: int) -> bytes:
        off, n = self._span(addr, n)
        return bytes(self._buf[off:off + n])

    def write(self, addr: int, data: bytes) -> None:
        off, n = self._span(addr, len(data))
        self._buf[off:off + n] = data
        self.writes += 1


class GdbMem(MemAccess):
    """复用 :class:`elab.debugsession.DebugSession` 的裸内存通道。

    ``halt_mode``：

    * ``auto``（默认）——先按运行态读一次；后端拒绝就**永久切到停核读取**，
      并在 ``describe()`` 里记下这件事。C38f 要求"停核必须声明代价"，所以
      切换时会调 ``log`` 说清楚。
    * ``running`` ——只允许运行态读；读不到就报 ``rtt-need-halt``，绝不停核。
    * ``halt`` ——直接按"停一下读一批"工作（对已知不支持后台访问的后端省一次试错）。
    """

    backend = "gdb"

    def __init__(self, sess, *, halt_mode: str = "auto", log=None,
                 wait_stop_s: float = 2.0):
        mode = (halt_mode or "auto").strip().lower()
        if mode not in ("auto", "running", "halt"):
            raise RttError("rtt-bad-request", f"未知 halt 策略 {halt_mode!r}",
                           "可选 auto / running / halt")
        self.sess = sess
        self.mode = mode
        self.log = log or (lambda *_: None)
        self.wait_stop_s = float(wait_stop_s)
        self.needs_halt = mode == "halt"
        self.halts = 0
        self._inside_burst = 0
        self._was_running = False
        self._probe_done = mode == "halt"

    # ── 原始读写 ────────────────────────────────────────────────
    def _raw_read(self, addr: int, n: int) -> bytes | None:
        fn = getattr(self.sess, "peek_memory", None)
        if fn is None:
            return None
        try:
            data = fn(int(addr), int(n))
        except Exception:                            # noqa: BLE001 - 后端各种怪错都归"读不到"
            return None
        if data is None or len(data) != int(n):
            return None
        return bytes(data)

    def _raw_write(self, addr: int, data: bytes) -> bool:
        fn = getattr(self.sess, "poke_memory", None)
        if fn is None:
            return False
        try:
            return bool(fn(int(addr), bytes(data)))
        except Exception:                            # noqa: BLE001
            return False

    # ── 停机策略 ────────────────────────────────────────────────
    def _halt(self) -> bool:
        """停核；返回"之前是否在跑"（用于决定要不要恢复）。

        ★ 这里**只调 control("pause")，绝不再补一次 wait_stop**。
          ``control("pause")`` 内部已经 ``_pause()`` + ``wait_stop(stop_seq)``；
          外面再拿"当前" stop_seq 去等一个"更新的"事件，等的是一个永远
          不会来的序号 —— 每次都死等到超时（wait_stop_s = 2.0s）。
          实测代价：`elab rtt tail` 里一次 locate 大约停核 5 次 → 白等 10 秒，
          整条命令 15s 里有 10s 花在这儿；单个 burst 2.13s 里 2.0s 是干等。
        """
        was = getattr(self.sess, "state", "") == "running"
        if was:
            self.sess.control("pause")
        return was

    def _resume(self) -> None:
        try:
            self.sess.control("continue")
        except Exception as exc:                     # noqa: BLE001
            self.log(f"[rtt] 恢复运行失败：{exc!r}")

    @contextlib.contextmanager
    def burst(self):
        if self._inside_burst:
            self._inside_burst += 1
            try:
                yield self
            finally:
                self._inside_burst -= 1
            return
        self._inside_burst = 1
        resume = False
        try:
            if self.needs_halt:
                was = self._halt()
                self.halts += 1
                self._was_running = was
                resume = was
            yield self
        finally:
            self._inside_burst = 0
            if resume:
                self._resume()

    def _enforce(self) -> None:
        """运行态读被拒后的处置（在 burst 外也会被 read 直接调用）。"""
        if self.needs_halt:
            return
        if self.mode == "running":
            raise RttError("rtt-need-halt",
                           "目标运行时不接受内存读，而当前策略是 --halt running",
                           "改 `--halt auto`（试一次后自动降级）或 `--halt halt`")
        self.needs_halt = True
        self.log("[rtt] 运行态读内存被后端拒绝 → 切到**停核轮询**："
                 "每次取一批数据会短暂停核再放开（对时序敏感的控制环有影响）")

    def read(self, addr: int, n: int) -> bytes:
        if not self._inside_burst:
            if self.needs_halt:
                # 已确认必须停核：不再每次白试一次（试错本身也要一个往返）
                with self.burst():
                    return self.read(addr, n)
            data = self._raw_read(addr, n)
            if data is not None:
                return data
            self._enforce()
            with self.burst():
                return self.read(addr, n)
        data = self._raw_read(addr, n)
        if data is None:
            raise RttError("rtt-mem-fault",
                           f"读不到 {hex(addr)}+{n}",
                           "目标在跑且不允许后台读？用 `--halt halt`；或地址不属于 RAM")
        return data

    def write(self, addr: int, data: bytes) -> None:
        if not self._inside_burst:
            if self.needs_halt:
                with self.burst():
                    self.write(addr, data)
                return
            if self._raw_write(addr, data):
                return
            self._enforce()
            with self.burst():
                self.write(addr, data)
            return
        if not self._raw_write(addr, data):
            raise RttError("rtt-write-failed",
                           f"写不进 {hex(addr)}（回写 RdOff 失败）",
                           "确认目标在跑/停的状态与 --halt 策略一致；离线镜像请用 --ram-image")

    def describe(self) -> dict:
        out = super().describe()
        out["mode"] = self.mode
        return out


# ══════════════════════════════════════════════════════════════════
# 5. 读取（回绕 / 分块 / 回写 RdOff）
# ══════════════════════════════════════════════════════════════════

class Reader:
    """一条 up 通道的增量读取器。

    每次 ``poll()`` 只搬 ``RdOff → WrOff`` 之间**新增**的字节，并把 RdOff
    写回目标（不回写 = 目标认为缓冲一直满，之后的输出全被丢/覆盖）。
    """

    def __init__(self, mem: MemAccess, located: Located, *, channel: int = 0,
                 max_chunk: int = 512, log=None):
        self.mem = mem
        self.loc = located
        self.channel = int(channel)
        self.max_chunk = max(16, int(max_chunk))
        self.log = log or (lambda *_: None)
        self.up = located.cb.up(self.channel)
        self.desc_addr = located.addr + CB_FIXED + self.channel * DESC
        # ★ 基线留空（None）而不是取当前 WrOff：挂接的那一刻缓冲区里可能已经有
        #   字节（复位后固件早就打印过了），先读一份再谈"增量"。
        self._wr: int | None = None
        self._rd: int | None = None
        self.bytes_in = 0
        self.polls = 0

    # ── 元信息 ──────────────────────────────────────────────────
    @property
    def name(self) -> str:
        return self.up.name or f"channel{self.channel}"

    def describe(self) -> dict:
        return {"channel": self.channel, "name": self.name,
                "size": self.up.size, "buf_ptr": hex(self.up.buf_ptr),
                "bytes_in": self.bytes_in, "polls": self.polls}

    # ── 读 ──────────────────────────────────────────────────────
    def poll(self) -> bytes:
        self.polls += 1
        with self.mem.burst():
            raw = self.mem.read(self.desc_addr + 12, 8)
            wr, rd = struct.unpack("<II", raw)
            size = self.up.size
            if wr >= size or rd >= size:
                raise RttError("rtt-bad-descriptor",
                               f"通道 {self.channel} 偏移越界（wr={wr} rd={rd} size={size}）",
                               "控制块可能被重新初始化：重新定位（--rescan-on-stall）")
            if self._wr is not None and wr == self._wr and rd == self._rd:
                return b""
            pending = (wr - rd) % size
            if pending == 0:
                self._wr, self._rd = wr, rd
                return b""
            if pending > size - 1:
                # 一端永远留空；超出说明主机落后到被覆盖了 —— 只能读到能读的
                note = (f"通道 {self.channel} 落后 {pending} 字节（缓冲 {size}），"
                        "中间有数据被覆盖")
                self.log(f"[rtt] {note}")
                pending = size - 1
            out = bytearray()
            pos, left = rd, pending
            while left > 0:
                take = min(left, size - pos, self.max_chunk)
                if take <= 0:                       # 描述符自相矛盾，别死循环
                    break
                out += self.mem.read(self.up.buf_ptr + pos, take)
                pos = (pos + take) % size
                left -= take
            self.mem.write(self.desc_addr + 16, struct.pack("<I", wr))
            self._wr, self._rd = wr, wr
            self.up.wr_off, self.up.rd_off = wr, wr
            self.bytes_in += len(out)
            return bytes(out)

    # ── 写（down 通道）──────────────────────────────────────────
    def discard(self) -> int:
        """把未读数据一次性标成已读（不搬运），返回丢掉的字节数。

        用途：``elab rtt send`` 只关心**命令的回包**。缓冲区里若积压着几十秒
        的历史日志，回包会排在后面 —— 更糟的是 2K 的 log 缓冲被旧日志占满，
        固件写回包时直接丢（实测就是这样：命令确实执行了，回包却读不到）。
        发送前先丢积压，语义才和"发命令看回显"一致。
        """
        with self.mem.burst():
            raw = self.mem.read(self.desc_addr + 12, 8)
            wr, rd = struct.unpack("<II", raw)
            size = self.up.size
            if wr >= size or rd >= size:
                raise RttError("rtt-bad-descriptor",
                               f"通道 {self.channel} 偏移越界（wr={wr} rd={rd} size={size}）",
                               "控制块可能被重新初始化")
            dropped = (wr - rd) % size
            if dropped:
                self.mem.write(self.desc_addr + 16, struct.pack("<I", wr))
            self._wr, self._rd = wr, wr
            self.up.wr_off, self.up.rd_off = wr, wr
            return dropped

    def write_down(self, data: bytes) -> dict:
        """往同名下行通道塞数据。返回实际写入/丢弃字节数（不抛"满了"）。"""
        try:
            dn = self.loc.cb.down(self.channel)
        except RttError as exc:
            return {"ok": False, "code": exc.code, "error": exc.message,
                    "written": 0, "dropped": len(data)}
        desc = self.loc.addr + CB_FIXED + self.loc.cb.max_up * DESC + self.channel * DESC
        with self.mem.burst():
            wr, rd = struct.unpack("<II", self.mem.read(desc + 12, 8))
            if wr >= dn.size or rd >= dn.size:
                raise RttError("rtt-bad-descriptor", "下行通道偏移越界",
                               "重新定位控制块")
            free = dn.size - ((wr - rd) % dn.size) - 1
            take = min(len(data), max(0, free))
            if take <= 0:
                return {"ok": True, "written": 0, "dropped": len(data), "free": max(0, free)}
            pos, left, off = wr, take, 0
            while left > 0:
                n = min(left, dn.size - pos)
                self.mem.write(dn.buf_ptr + pos, data[off:off + n])
                pos = (pos + n) % dn.size
                off += n
                left -= n
            self.mem.write(desc + 12, struct.pack("<I", (wr + take) % dn.size))
            dn.wr_off = (wr + take) % dn.size
            return {"ok": True, "written": take, "dropped": len(data) - take,
                    "free": max(0, free - take)}


class Source:
    """把"定位 + 读取 + 停顿重找"搓成一步一跳的状态机（C38e）。"""

    def __init__(self, mem: MemAccess, located: Located, *, channel: int = 0,
                 rescan=None, staleness_s: float = 0.5, log=None):
        self.mem = mem
        self.located = located
        self.reader = Reader(mem, located, channel=channel, log=log)
        self.rescan = rescan
        self.staleness_s = float(staleness_s)
        self.log = log or (lambda *_: None)
        self._last = time.monotonic()
        self.relocations: list[dict] = []

    def pump(self) -> bytes:
        data = self.reader.poll()
        if data:
            self._last = time.monotonic()
        return data

    @property
    def idle_s(self) -> float:
        return time.monotonic() - self._last

    def maybe_relocate(self) -> dict | None:
        """连续 ``staleness_s`` 没有新字节时重找控制块（boot → app 的常态）。

        只有**新控制块确实在产出**才切换，否则保持原来的：避免"两个都安静时
        反复横跳"。
        """
        if self.rescan is None or self.idle_s < self.staleness_s:
            return None
        try:
            other = self.rescan()
        except RttError as exc:
            self.log(f"[rtt] 重找控制块失败：{exc.message}")
            return None
        if other.addr == self.located.addr:
            self._last = time.monotonic()      # 还是同一个，重置计时避免刷屏
            return None
        old = self.located.addr
        try:
            probe = Reader(self.mem, other, channel=self.reader.channel, log=self.log)
            data = probe.poll()
        except RttError as exc:
            self.log(f"[rtt] 候选控制块 {hex(other.addr)} 不可用：{exc.message}")
            return None
        if not data:
            self.log(f"[rtt] 候选控制块 {hex(other.addr)} 暂无数据，先不切")
            self._last = time.monotonic()
            return None
        self.located = other
        self.reader = probe
        self._last = time.monotonic()
        note = {"from": hex(old), "to": hex(other.addr),
                "strategy": other.strategy, "replayed": len(data)}
        self.relocations.append(note)
        self.log(f"[rtt] 控制块切换 {hex(old)} → {hex(other.addr)}"
                 f"（新块已有 {len(data)} 字节，按 C38e 跟随正在输出的那个）")
        self._pending = data
        return note

    def take_pending(self) -> bytes:
        data = getattr(self, "_pending", b"")
        self._pending = b""
        return data


# ══════════════════════════════════════════════════════════════════
# 6. 与既有链路对接（C38a）
# ══════════════════════════════════════════════════════════════════

class RttIO:
    """把 RTT 包成与 ``serialport.SerialIO`` 同形的 IO。

    只实现既有读线程真正用到的四个方法（``read`` / ``write`` / ``close`` /
    ``open``）与几个属性。**不在这里做任何解析** —— 行切分、解码、波形、
    触发、录制全部留在 ``serialmon``（C38a）。
    """

    def __init__(self, source: Source, *, label: str = "rtt",
                 poll_s: float = 0.02, queue_bytes: int = 1 << 20,
                 on_close=None):
        self.source = source
        self.label = label
        self.port = label
        self.baud = 0
        self.backend = "rtt"
        self.rx_queue = 0
        self.for_write = True
        self.poll_s = max(0.001, float(poll_s))
        self._cap = int(queue_bytes)
        self._buf = bytearray()
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        #: 关闭时回收底层资源（调试会话要放掉探针，否则下一次 open 抢不到）。
        self.on_close = on_close
        self.dropped = 0

    # ── 生命周期 ────────────────────────────────────────────────
    def open(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="rtt-io", daemon=True)
        self._thread.start()

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def close(self) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
        th, self._thread = self._thread, None
        if th is not None:
            th.join(timeout=2.0)
        cb, self.on_close = self.on_close, None
        if cb is not None:
            cb()

    # ── 读线程 ──────────────────────────────────────────────────
    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                data = self.source.pump()
            except RttError as exc:
                with self._cond:
                    self._cond.notify_all()
                self.source.log(f"[rtt] 读取中断：{exc.message}")
                self._stop.wait(0.5)
                continue
            if self.source.rescan is not None:
                self.source.maybe_relocate()
                data = data + self.source.take_pending()
            if data:
                with self._cond:
                    if len(self._buf) + len(data) > self._cap:
                        drop = len(self._buf) + len(data) - self._cap
                        del self._buf[:drop]
                        self.dropped += drop
                    self._buf += data
                    self._cond.notify_all()
            else:
                self._stop.wait(self.poll_s)

    # ── SerialIO 契约 ───────────────────────────────────────────
    @property
    def in_waiting(self) -> int:
        """``SerialIO`` 同形属性：读线程据此"按到货量读"。

        没有它，``serialmon`` 的读循环会退化成 ``read(4096)`` 死等满一批，
        一问一答的场景会被白等一个超时（串口侧实测 298ms/条 → 40ms/条）。
        """
        return len(self._buf)

    def read(self, n: int = 4096) -> bytes:
        with self._cond:
            if not self._buf:
                self._cond.wait(timeout=0.05)
            if not self._buf:
                return b""
            take = min(int(n) or 4096, len(self._buf))
            out = bytes(self._buf[:take])
            del self._buf[:take]
            return out

    def write(self, data: bytes) -> int:
        try:
            res = self.source.reader.write_down(bytes(data))
        except RttError as exc:
            self.source.log(f"[rtt] 下行写入失败：{exc.message}")
            return 0
        return int(res.get("written") or 0)


# ══════════════════════════════════════════════════════════════════
# 7. 便捷入口（CLI / 调用方共用）
# ══════════════════════════════════════════════════════════════════

def parse_region(text: str) -> tuple[int, int]:
    """``0x20000000:0x20000`` 或 ``0x20000000+128K`` → ``(base, len)``。"""
    raw = str(text or "").strip()
    if not raw:
        raise RttError("rtt-bad-request", "扫描区域为空", "格式：0x20000000:0x20000")
    sep = ":" if ":" in raw else ("+" if "+" in raw else "")
    if not sep:
        raise RttError("rtt-bad-request", f"扫描区域格式不对：{raw!r}",
                       "格式：<起始>:<长度>，如 0x20000000:0x20000")
    a, b = raw.split(sep, 1)
    try:
        base = int(a.strip(), 0)
        length = _size(b.strip())
    except ValueError as exc:
        raise RttError("rtt-bad-request", f"扫描区域解析失败：{raw!r}（{exc}）")
    if length <= 0:
        raise RttError("rtt-bad-request", f"扫描长度必须为正：{raw!r}")
    return base, length


def _size(text: str) -> int:
    t = text.strip().lower()
    mul = 1
    for suf, k in (("k", 1024), ("m", 1024 * 1024)):
        if t.endswith(suf):
            t, mul = t[:-1], k
            break
    return int(t, 0) * mul


def default_ram_region(chip: dict | None) -> list[tuple[int, int]]:
    """从 ``chips/*.yaml`` 的 ``memory.ram`` 取扫描区域（取不到就空表）。"""
    mem = (chip or {}).get("memory") or {}
    ram = mem.get("ram") or {}
    try:
        origin = int(str(ram.get("origin")), 0)
        length = int(str(ram.get("length")), 0)
    except (TypeError, ValueError):
        return []
    return [(origin, length)] if length > 0 else []


def open_mem(*, ram_image: str = "", base: int | None = None,
             sess=None, halt_mode: str = "auto", log=None) -> MemAccess:
    """按参数选内存通道：给了镜像读镜像，否则用调试会话（两者都给则优先镜像）。"""
    if ram_image:
        if base is None:
            raise RttError("rtt-bad-request", "--ram-image 必须配 --base",
                           f"--base {hex(0x20000000)} 这类 RAM 起始地址")
        return RamMem(Path(ram_image).read_bytes(), int(base))
    if sess is None:
        raise RttError("rtt-no-session", "没有内存通道",
                       "接探针用 -p <工程>，或用 --ram-image + --base 做离线分析")
    return GdbMem(sess, halt_mode=halt_mode, log=log)


def render_find(located: Located, mem: MemAccess) -> str:
    """``elab rtt find`` 的人读输出（JSON 走 ``located.as_dict()``）。"""
    cb = located.cb
    strat = {"elf": "ELF 符号", "addr": "指定地址", "scan": "RAM 扫描"}.get(
        located.strategy, located.strategy)
    out = [f"[rtt] 控制块 @ {hex(located.addr)}（定位方式：{strat}，"
           f"{cb.max_up} up / {cb.max_down} down，{cb.size} 字节）"]
    if cb.ups:
        out.append("  通道        名称            缓冲        容量      已用    flags")
        for i, b in enumerate(cb.ups):
            mark = " " if b.usable else "×"
            out.append(f"  {mark}up[{i}]     {b.name or '-':<14} {hex(b.buf_ptr):<10}"
                       f" {b.size:<8} {b.used:<6}  {b.flags}")
    for i, b in enumerate(cb.downs):
        if b.usable:
            out.append(f"   down[{i}]   {b.name or '-':<14} {hex(b.buf_ptr):<10} {b.size}")
    for note in [*cb.notes, *located.notes]:
        out.append(f"  ! {note}")
    desc = mem.describe()
    if desc.get("needs_halt"):
        out.append(f"  · 读取方式：停核轮询（已停 {desc.get('halts', 0)} 次）——"
                   "每次取数会短暂停核")
    for item in located.tried:
        if not item.get("ok"):
            out.append(f"  · 试过 {item['strategy']}：{item.get('why') or item.get('hits')}")
    return "\n".join(out)
