"""elab.ymodem —— XMODEM / XMODEM-1K / YMODEM 文件传输（纯标准库）。

为什么内核里要有这一层
----------------------
"把固件送进板子"有两条路：调试器写 flash（openocd，已覆盖），和**串口协议**
送进目标自己的 bootloader。后者是引导态升级的唯一通道 —— 很多老 bootloader
（u-boot 的 loady、各类第三方 IAP、RT-Thread 的 ymodem_ota）只认 XMODEM/YMODEM，
它们不认 openocd，也不认 STM32 出厂 bootloader 的 AN3155 协议。

边界（写在这里，免得被误用）：

* **只实现标准 XMODEM(-CRC/-1K) 与 YMODEM(batch)**。
  STM32 出厂系统 bootloader（AN3155）**不是** YMODEM，它有自己的 0x7F 握手 ——
  用本模块刷它只会"等不到 'C'"，报 ``xfer-no-response``。
* 不做 ZMODEM（要窗口、断点续传、流控，成本远高于收益）。
* 不做"自动进引导态"：进 bootloader 的方式千差万别（拉 BOOT0、发魔术字、
  等 100ms 窗口），**必须由人先做完**，本模块只负责"进去了之后把文件送完"。

设计纪律
--------
1. **每个等待都有上限**：所有循环都以 ``timeout`` 为界，绝不 `while True` 裸转。
2. **失败要能说清是哪一步**：错误码区分"没等到起始字符 / 重发超限 / 对端取消 /
   写盘失败"，附 hint。含糊的"传输失败"等于没报。
3. **接收端文件名不可信**：报文里的文件名能写 ``../../etc/passwd``，
   落盘前必须清洗（见 ``safe_name``）。这是本模块唯一的安全红线。
4. 传输**独占端口**：调用方负责不与他人共享同一 IO（Windows COM 句柄
   ``share=0`` 已在 OS 层做了跨进程互斥）。
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from pathlib import Path

# ── 协议常量 ──────────────────────────────────────────────────────
SOH = 0x01          # 128 字节数据包
STX = 0x02          # 1024 字节数据包
EOT = 0x04          # 文件结束
ACK = 0x06
NAK = 0x15
CAN = 0x18
CRC_REQ = 0x43      # 'C'：请求 CRC16 模式
PAD = 0x1A          # 包尾填充（CP/M EOF）
SUB = 0x1A

PKT_128 = 128
PKT_1K = 1024

#: 协议名 → (包长, 是否强制 CRC, 是否 batch)
PROTOCOLS = {
    "xmodem": (PKT_128, False, False),
    "xmodem1k": (PKT_1K, False, False),
    "ymodem": (PKT_1K, True, True),
    "ymodem128": (PKT_128, True, True),
}

DEFAULT_TIMEOUT_S = 10.0
DEFAULT_RETRIES = 10
#: 单个文件头包发出后，等对端"准备好收数据"的窗口（有的设备只 ACK 不回 'C'）
READY_GRACE_S = 2.0


class XferError(Exception):
    """传输失败。``code`` 稳定可判，``hint`` 给人看。"""

    def __init__(self, code: str, message: str, hint: str = ""):
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint

    def as_dict(self) -> dict:
        return {"code": self.code, "message": self.message, "hint": self.hint}


# ── 校验 ──────────────────────────────────────────────────────────
def _build_crc_table() -> tuple[int, ...]:
    table = []
    for i in range(256):
        crc = i << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
        table.append(crc)
    return tuple(table)


_CRC_TABLE = _build_crc_table()


def crc16(data: bytes) -> int:
    """CRC-16/XMODEM（多项式 0x1021，初值 0，不反射）。"""
    crc = 0
    for b in data:
        crc = ((crc << 8) & 0xFFFF) ^ _CRC_TABLE[((crc >> 8) ^ b) & 0xFF]
    return crc


def checksum8(data: bytes) -> int:
    return sum(data) & 0xFF


# ── 文件项 ────────────────────────────────────────────────────────
@dataclass
class FileItem:
    """一个待发文件。``path`` 为 None 时用内存里的 ``data``（测试/工具生成）。"""

    name: str
    data: bytes | None = None
    path: Path | None = None
    mtime: int = 0
    mode: int = 0o644
    _cache: bytes | None = field(default=None, repr=False)

    def payload(self) -> bytes:
        if self._cache is None:
            if self.data is not None:
                self._cache = self.data
            elif self.path is not None:
                self._cache = Path(self.path).read_bytes()
            else:
                raise XferError("xfer-bad-file", f"{self.name}：既没有 data 也没有 path")
        return self._cache

    @property
    def size(self) -> int:
        return len(self.payload())

    @classmethod
    def from_path(cls, path: str | Path, *, name: str = "") -> "FileItem":
        p = Path(path)
        if not p.is_file():
            raise XferError("xfer-bad-file", f"不是文件：{p}")
        st = p.stat()
        return cls(name=name or p.name, path=p, mtime=int(st.st_mtime),
                   mode=(st.st_mode & 0o777) or 0o644)


# ── 通道（带超时的字节流）─────────────────────────────────────────
class Chan:
    """在 ``read(n)->bytes`` / ``write(bytes)->int`` 之上加超时语义。

    SerialIO 的 read 本身有 200ms 上限，故这里一次空读就是一次 tick；
    单元测试用内存管道也能同样工作（无需真的等 200ms）。
    """

    def __init__(self, io, *, read_size: int = 512):
        self.io = io
        self.read_size = read_size
        self._buf = bytearray()

    # -- 底层 --
    def _fill(self) -> bool:
        """把当前**已到货**的字节拿回来（绝不"等凑满 read_size"）。

        ★ 这一句值 40% 的吞吐（2026-11-26 实测）。``io.read(n)`` 在 pyserial
          下的语义是"凑够 n 个字节或超时"，不是"有多少给多少"。YMODEM 是
          停等协议：发完一包只等 1 个字节的 ACK，而这里用 ``read(512)`` 去取，
          于是每个 ACK 都要**再等满 200ms 的端口超时**才返回 —— 实测 ACK 延迟
          p50 127ms、单包 163ms（线上时间只有 89ms），整包吞吐 5.2 KB/s，
          只有 115200 的一半。
          用 ``in_waiting`` 先问"到货多少"，有就按数读、没有就 ``read(1)``
          阻塞到下一个字节到达：ACK 到手即返回。
          实测 49 包从 9.36s → 5.68s（5.2 → 9.5 KB/s），ACK 延迟 p50 127 → 57ms。
          ``modbus`` 侧早就踩过同一个坑（见 ``SerialIO.in_waiting`` 的注释）。
        """
        n = self.read_size
        waiting = getattr(self.io, "in_waiting", None)
        if waiting is not None:
            try:
                waiting = int(waiting)
            except (TypeError, ValueError):
                waiting = None
        if waiting is not None:
            # 没有到货就只等 1 个字节（靠端口超时兜底），有就一次读干净
            n = 1 if waiting <= 0 else min(self.read_size, waiting)
        chunk = self.io.read(n) or b""
        if chunk:
            self._buf.extend(chunk)
            return True
        return False

    def read_byte(self, timeout: float) -> int | None:
        end = time.monotonic() + max(0.0, timeout)
        while True:
            if self._buf:
                return self._buf.pop(0)
            if self._fill():
                continue
            if time.monotonic() >= end:
                return None

    def read_exact(self, n: int, timeout: float) -> bytes | None:
        end = time.monotonic() + max(0.0, timeout)
        while len(self._buf) < n:
            if not self._fill():
                if time.monotonic() >= end:
                    return None
                continue
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def write(self, data: bytes) -> None:
        view = memoryview(data)
        sent = 0
        while sent < len(view):
            n = self.io.write(bytes(view[sent:]))
            if not n:
                raise XferError("xfer-write-failed",
                                "写串口失败（链路断开或写超时）",
                                "检查 USB 线/蓝牙连接；写超时 2s 上限见 serialport")
            sent += int(n)

    def unread(self, data: bytes) -> None:
        """把已读出的字节塞回缓冲头部（起手探测用到：看一眼又不能吃掉）。"""
        self._buf[0:0] = data

    def drain(self, quiet: float = 0.05, cap: int = 65536) -> int:
        """读掉已到达的字节（最多 ``cap``），返回丢弃字节数。"""
        dropped = 0
        while dropped < cap:
            got = self.read_exact(min(256, cap - dropped), quiet)
            if not got:
                break
            dropped += len(got)
        return dropped


# ── 包编解码 ──────────────────────────────────────────────────────
def build_packet(seq: int, payload: bytes, *, crc: bool = True,
                 size: int | None = None) -> bytes:
    """组成一个 XMODEM 包。``payload`` 不足包长时补 0x1A。"""
    if size is None:
        size = PKT_1K if len(payload) > PKT_128 else PKT_128
    head = STX if size == PKT_1K else SOH
    body = payload[:size].ljust(size, bytes([PAD]))
    s = seq & 0xFF
    if crc:
        v = crc16(body)
        check = bytes([(v >> 8) & 0xFF, v & 0xFF])
    else:
        check = bytes([checksum8(body)])
    return bytes([head, s, 0xFF - s]) + body + check


def build_header_packet(item: FileItem, *, size: int) -> bytes:
    """YMODEM 文件头包（seq=0）：``name\\0<size> <mode-octal> <mtime>\\0``。"""
    meta = f"{item.size} {item.mode:o} {item.mtime}".encode("ascii", "ignore")
    name = item.name.encode("utf-8", "replace")[:255]
    body = name + b"\x00" + meta + b"\x00"
    if len(body) > size:
        raise XferError("xfer-bad-file",
                        f"文件名过长（{len(body)} > {size} 字节），无法放进 YMODEM 头包")
    return build_packet(0, body, crc=True, size=size)


def parse_header(data: bytes) -> tuple[str, int, int, int]:
    """解析头包 → ``(name, size, mode, mtime)``。字段缺失时给保守默认。

    线格式是 ``name\\0<size> <mode-octal> <mtime>\\0``；也容忍只有名字、
    或只有 ``size`` 的变体（不同 bootloader 的写法差别很大）。
    """
    fields = data.split(b"\x00")
    name = fields[0].decode("utf-8", "replace").strip()
    # ★ 批结束包是 128 个 0x00；但有的实现用 0x1A 填充，解出来一串不可打印字符。
    #   头包里不可能出现这种名字，一律按"空头包"处理，否则会凭空建出怪文件。
    if not name or not any(ch.isprintable() for ch in name):
        return "", 0, 0o644, 0
    meta = b" ".join(fields[1:3]).decode("utf-8", "replace").strip().split()
    size, mode, mtime = 0, 0o644, 0
    if len(meta) >= 1:
        try:
            size = int(meta[0])
        except ValueError:
            size = 0
    if len(meta) >= 2:
        try:
            mode = int(meta[1], 8)
        except ValueError:
            pass
    if len(meta) >= 3:
        try:
            mtime = int(meta[2])
        except ValueError:
            pass
    return name, size, mode, mtime


def _read_packet(chan: Chan, *, allow_checksum: bool,
                 timeout: float) -> tuple[str, int | str, bytes]:
    """读一个包 → ``(kind, seq_or_reason, data)``；kind ∈ pkt/eot/can/bad/timeout。"""
    deadline = time.monotonic() + timeout
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            return "timeout", "no-header", b""
        head = chan.read_byte(left)
        if head is None:
            return "timeout", "no-header", b""
        if head == EOT:
            return "eot", 0, b""
        if head == CAN:
            # 标准取消 = 连续两个 CAN；单个 CAN 可能是噪声，再看一眼
            nxt = chan.read_byte(0.3)
            if nxt == CAN:
                return "can", 0, b""
            continue
        if head not in (SOH, STX):
            continue
        size = PKT_1K if head == STX else PKT_128
        rest = chan.read_exact(2 + size + 2, max(0.5, left))
        if rest is None:
            return "bad", "short-packet", b""
        seq, inv = rest[0], rest[1]
        body = rest[2:2 + size]
        tail = rest[2 + size:]
        if (seq + inv) & 0xFF != 0xFF:
            return "bad", "seq-complement", b""
        crc_ok = len(tail) == 2 and ((tail[0] << 8) | tail[1]) == crc16(body)
        if not crc_ok:
            if allow_checksum and len(tail) == 1 and tail[0] == checksum8(body):
                return "pkt", seq, body
            return "bad", "crc", b""
        return "pkt", seq, body


# ── 发送 ──────────────────────────────────────────────────────────
def _await_start(chan: Chan, *, timeout: float, retries: int,
                 log=None, echo=None) -> tuple[bool, bool]:
    """等对端的起始字符 → ``(是否需要 CRC, 是否降级为 checksum8)``。

    'C' = 对端要 CRC16；NAK = 对端只会 checksum（老 bootloader 的常见形态）。
    一旦选定，**整个会话不再改变**（协议要求）。

    ``echo`` 是"把对端噪声原样交出去"的钩子：设备在握手前后打印的版本号、
    进入升级模式的提示都走这里。排查"为什么等不到 'C'"时，没有这行输出
    就只能盲猜（设备到底没说话，还是说的不是 'C'）。
    """
    for attempt in range(1, retries + 1):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            b = chan.read_byte(min(0.5, max(0.05, end - time.monotonic())))
            if b == CRC_REQ:
                return True, False
            if b == NAK:
                return False, True
            if b == CAN:
                raise XferError("xfer-cancelled", "对端取消了传输（收到 CAN）",
                                "设备侧可能拒绝接收，检查其 bootloader 状态")
            # 其它字节（菜单回显、日志）当噪声丢掉
            if b is not None and echo:
                echo(bytes([b]))
        if log:
            log(f"[xfer] 等起始字符超时（第 {attempt}/{retries} 次）")
    raise XferError(
        "xfer-no-response",
        f"{retries} 次 × {timeout:g}s 都没等到 'C' 或 NAK",
        "① 设备是否真的在引导态（很多 bootloader 只在复位后 ~1s 内应答）；"
        "② 波特率/线参数是否与 bootloader 一致；"
        "③ STM32 出厂 bootloader 用的是 AN3155 协议，不是 XMODEM")


def _wait_ready(chan: Chan, *, timeout: float, log=None) -> None:
    """YMODEM 头包 ACK 之后等 'C'（有的设备只 ACK 不回 C，容忍之）。"""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        b = chan.read_byte(min(0.5, max(0.05, end - time.monotonic())))
        if b == CRC_REQ or b == ACK:
            return
        if b == CAN:
            raise XferError("xfer-cancelled", "对端在准备阶段取消（收到 CAN）")
    if log:
        log("[xfer] 头包已 ACK，但对端未回 'C' —— 按'直接收数据'继续")


def _send_stream(chan: Chan, data: bytes, *, size: int, crc: bool,
                 timeout: float, retries: int, start_seq: int = 1,
                 on_progress=None, stats: dict, cancel=None) -> int:
    """把一个字节流拆包发完（不含 EOT）。返回下一个可用序号。"""
    total = len(data)
    seq = start_seq
    offset = 0
    # 空文件也要发一个「零长度包」吗？不需要：XMODEM 允许直接 EOT。
    while offset < total:
        if cancel is not None and cancel():
            _send_cancel(chan)
            raise XferError("xfer-cancelled-by-user", "用户取消，已向对端发 CAN CAN")
        chunk = data[offset:offset + size]
        pkt = build_packet(seq, chunk, crc=crc, size=size)
        ok = False
        for attempt in range(1, retries + 1):
            chan.write(pkt)
            r = _await_ack(chan, timeout=timeout)
            if r == "ack":
                ok = True
                break
            if r == "can":
                raise XferError("xfer-cancelled", "对端取消了传输（收到 CAN）")
            stats["retries"] += 1
            if r == "nak":
                stats["nak"] += 1
            elif r == "bad":
                stats["crc_errors"] += 1
        if not ok:
            _send_cancel(chan)
            raise XferError(
                "xfer-retries",
                f"第 {seq} 号包重发 {retries} 次仍未 ACK"
                f"（已发 {offset}/{total} 字节）",
                "降低波特率、缩短线缆，或确认设备侧没有把校验模式改掉")
        offset += len(chunk)
        seq = (seq + 1) & 0xFF
        stats["packets"] += 1
        if on_progress:
            on_progress({
                "file": stats.get("file", ""), "sent": offset, "total": total,
                "packets": stats["packets"], "retries": stats["retries"],
            })
    return seq


def _await_ack(chan: Chan, *, timeout: float) -> str:
    """等 ACK → 'ack'；NAK → 'nak'；CAN → 'can'；超时 → 'timeout'；
    收到噪声/坏包起始 → 'bad'（都算一次重发）。"""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        b = chan.read_byte(min(0.5, max(0.05, end - time.monotonic())))
        if b == ACK:
            return "ack"
        if b == NAK:
            return "nak"
        if b == CAN:
            return "can"
        if b is None:
            return "timeout"
        if b in (SOH, STX):
            # 对端把我们的包判坏了，它不会 ACK；把剩下的包体读掉再重发
            chan.read_exact(PKT_1K if b == STX else PKT_128, 1.0)
            return "bad"
        # 'C' 在 ACK 位置出现是合法残留（YMODEM 收方 ACK 完 EOT/头包会立刻要下一个），
        # 不能判坏包 —— 早先按坏包处理会让批结束包永远等不到 ACK。
    return "timeout"


def _send_eot(chan: Chan, *, timeout: float, retries: int,
              nak_first: bool, log=None) -> None:
    """发 EOT。``nak_first`` = 先按 XMODEM 惯例吃一次 NAK 再重发。"""
    need_nak = nak_first
    for attempt in range(1, retries + 1):
        chan.write(bytes([EOT]))
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            b = chan.read_byte(min(0.5, max(0.05, end - time.monotonic())))
            if b == ACK:
                return
            if b == NAK:
                if need_nak:
                    need_nak = False
                    break          # 重发 EOT
                continue           # YMODEM 下多来一个 NAK 也不算错
            if b == CAN:
                raise XferError("xfer-cancelled", "对端在结束阶段取消（收到 CAN）")
            if b is None:
                break
        if log:
            log(f"[xfer] EOT 未确认，重发（第 {attempt}/{retries} 次）")
    raise XferError("xfer-retries", f"EOT 重发 {retries} 次仍未收到 ACK",
                    "文件可能已完整送达，但对端没有结束确认；"
                    "换 --proto ymodem 或检查设备端实现")


def _send_cancel(chan: Chan) -> None:
    try:
        chan.write(bytes([CAN, CAN, CAN]))
    except XferError:
        pass


def send(io, files, *, proto: str = "ymodem", timeout: float = DEFAULT_TIMEOUT_S,
         retries: int = DEFAULT_RETRIES, on_progress=None, log=None,
         cancel=None, max_checksum_fallback: bool = True,
         echo=None) -> dict:
    """发送一个或多个文件。

    ``files`` 可以是 ``FileItem`` / ``str`` / ``Path`` 的序列。
    XMODEM 只能发**第一个**文件（协议本身没有文件名概念），多文件请用 YMODEM。
    """
    proto = (proto or "ymodem").lower()
    if proto not in PROTOCOLS:
        raise XferError("xfer-bad-proto",
                        f"未知协议 {proto!r}（可选 {' / '.join(PROTOCOLS)}）")
    size, force_crc, batch = PROTOCOLS[proto]
    items = [f if isinstance(f, FileItem) else FileItem.from_path(f) for f in files]
    if not items:
        raise XferError("xfer-bad-file", "没有要发送的文件")
    if not batch and len(items) > 1:
        raise XferError("xfer-bad-proto",
                        f"{proto} 不支持多文件（协议里没有文件名字段）；"
                        f"请用 --proto ymodem，或逐个发送")

    chan = Chan(io)
    dropped = chan.drain(0.1)
    stats = {"packets": 0, "retries": 0, "nak": 0, "crc_errors": 0,
             "file": items[0].name}
    t0 = time.monotonic()
    total_bytes = sum(len(it.payload()) for it in items)

    crc, used_checksum = _await_start(chan, timeout=timeout, retries=retries,
                                      log=log, echo=echo)
    if force_crc and used_checksum:
        raise XferError(
            "xfer-mode-mismatch",
            "对端用 NAK 请求 checksum8，但 YMODEM 必须是 CRC16",
            "对端可能不是 YMODEM 实现；用 --proto xmodem 走 checksum 兼容路径")
    if not max_checksum_fallback and used_checksum:
        raise XferError("xfer-mode-mismatch", "对端只支持 checksum8，已按参数拒绝降级")

    sent_files: list[dict] = []
    for idx, item in enumerate(items):
        data = item.payload()
        stats["file"] = item.name
        if batch:
            if idx > 0:
                # 下一个文件的头包要等对端发 'C'
                _wait_ready(chan, timeout=timeout, log=log)
            hdr = build_header_packet(item, size=size)
            ok = False
            for attempt in range(1, retries + 1):
                chan.write(hdr)
                r = _await_ack(chan, timeout=timeout)
                if r == "ack":
                    ok = True
                    break
                if r == "can":
                    raise XferError("xfer-cancelled", "对端拒绝了文件头（收到 CAN）",
                                    "设备可能不接受该文件名/大小")
                stats["retries"] += 1
            if not ok:
                raise XferError("xfer-retries",
                                f"{item.name} 的头包重发 {retries} 次未 ACK",
                                "文件名可能超长或含设备不接受的字符")
            _wait_ready(chan, timeout=READY_GRACE_S, log=log)
        # 数据
        _send_stream(chan, data, size=size, crc=crc, timeout=timeout,
                     retries=retries, start_seq=1, on_progress=on_progress,
                     stats=stats, cancel=cancel)
        _send_eot(chan, timeout=timeout, retries=retries,
                  nak_first=not batch, log=log)
        sent_files.append({"name": item.name, "bytes": len(data),
                           "sha": _sha_hint(data)})
        if not batch:
            break

    if batch:
        # 批结束包：seq=0、**128 个 0x00**（不是 0x1A —— 对方按"名字为空"识别）
        chan.write(build_packet(0, bytes(PKT_128), crc=True, size=PKT_128))
        r = _await_ack(chan, timeout=timeout)
        if r != "ack" and log:
            log("[xfer] 批结束包未收到 ACK（多数 bootloader 会 ACK；不影响已发数据）")

    elapsed = max(1e-6, time.monotonic() - t0)
    return {
        "ok": True, "proto": proto, "direction": "send",
        "files": sent_files, "bytes": total_bytes,
        "packets": stats["packets"], "retries": stats["retries"],
        "nak": stats["nak"], "crc_errors": stats["crc_errors"],
        "checksum": "checksum8" if used_checksum else "crc16",
        "packet_size": size, "elapsed_s": round(elapsed, 3),
        "bps": int(total_bytes * 8 / elapsed),
        "dropped_before_start": dropped,
    }


def _sha_hint(data: bytes) -> str:
    import hashlib
    return hashlib.sha256(data).hexdigest()[:16]


# ── 接收 ──────────────────────────────────────────────────────────
_WIN_RESERVED = {"CON", "PRN", "AUX", "NUL",
                 *(f"COM{i}" for i in range(1, 10)),
                 *(f"LPT{i}" for i in range(1, 10))}
_BAD_CHARS = set('<>:"/\\|?*')


def safe_name(raw: str, *, fallback: str = "received.bin") -> str:
    """把报文里的文件名洗成一个**只能落在输出目录内**的名字。

    ★ 报文来自对端，可以写 ``../../../etc/passwd`` 或 ``C:\\Windows\\x.dll``。
      这里只取 basename、去非法字符、拒保留名 —— 不接受任何路径成分。
    """
    name = (raw or "").replace("\\", "/").split("/")[-1]
    name = "".join(ch for ch in name if ch not in _BAD_CHARS and ord(ch) >= 32)
    name = name.strip(" .")
    if not name or name in (".", ".."):
        return fallback
    stem = name.split(".", 1)[0].upper()
    if stem in _WIN_RESERVED:
        name = f"_{name}"
    return name[:120] or fallback


def _kick(chan: Chan, *, timeout: float, retries: int, log=None) -> bool:
    """接收方起手：发 'C' 请求对端开始，返回 **是否使用 CRC16**。

    ★ 探测与收包必须分开：有些实现不等我们发完 'C' 就往回送数据包，
      所以看到 SOH/STX 时要把它**塞回缓冲**让主循环正常解析 —— 直接当成
      "协议错位"会误杀正常设备（实测中 u-boot 的 loady 就贴着 'C' 回包）。
    """
    for attempt in range(retries):
        chan.write(bytes([CRC_REQ]))
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            b = chan.read_byte(min(0.5, max(0.05, end - time.monotonic())))
            if b is None:
                break
            if b in (SOH, STX):
                chan.unread(bytes([b]))
                return True
            if b == NAK:
                return False          # 对端只会 checksum8（老 bootloader）
            if b == CAN:
                raise XferError("xfer-cancelled", "对端取消（收到 CAN）")
        if log:
            log(f"[xfer] 第 {attempt + 1}/{retries} 次请求对端发送仍无响应")
    raise XferError("xfer-no-response",
                    f"发 {retries} 次 'C' 后仍无响应",
                    "① 设备是否在发送态（多数 bootloader 要人先触发 upload）；"
                    "② 波特率/线参数；③ 有的设备只认 XMODEM(checksum)")


def recv(io, out_dir, *, proto: str = "ymodem", timeout: float = DEFAULT_TIMEOUT_S,
         retries: int = DEFAULT_RETRIES, name: str = "", overwrite: bool = False,
         on_progress=None, log=None, cancel=None,
         max_bytes: int = 64 * 1024 * 1024) -> dict:
    """接收文件到 ``out_dir``（XMODEM 需要 ``name``；YMODEM 从报文里取）。

    ``max_bytes`` 是硬闸门：对端可以声明任意大小，落盘前必须有上限。
    """
    proto = (proto or "ymodem").lower()
    if proto not in PROTOCOLS:
        raise XferError("xfer-bad-proto", f"未知协议 {proto!r}")
    size, force_crc, batch = PROTOCOLS[proto]
    out_root = Path(out_dir)
    out_root.mkdir(parents=True, exist_ok=True)

    chan = Chan(io)
    chan.drain(0.1)
    t0 = time.monotonic()
    stats = {"packets": 0, "retries": 0, "nak": 0, "crc_errors": 0}
    got: list[dict] = []
    used_checksum = False

    # 1) 发 'C' 起手（XMODEM 也先要 CRC，老设备会回 NAK 让我们降级）
    crc = _kick(chan, timeout=timeout, retries=retries, log=log)
    if force_crc and not crc:
        raise XferError("xfer-mode-mismatch", "对端要求 checksum8，与 YMODEM 不兼容",
                        "改用 --proto xmodem")

    cur = None            # 当前文件状态
    eot_seen = 0
    files_done = 0
    while True:
        if cancel is not None and cancel():
            _send_cancel(chan)
            raise XferError("xfer-cancelled-by-user", "用户取消，已发 CAN CAN")
        kind, seq, body = _read_packet(chan, allow_checksum=not crc, timeout=timeout)
        if kind == "timeout":
            stats["retries"] += 1
            # 还没开始收文件 → 继续请求对端；收文件中 → NAK 请求重发当前包
            chan.write(bytes([NAK if cur is not None else CRC_REQ]))
            if stats["retries"] > retries:
                raise XferError("xfer-retries", f"等待数据包超时 {retries} 次",
                                "对端可能已停止发送；检查设备侧错误输出")
            continue
        if kind == "can":
            raise XferError("xfer-cancelled", "对端取消传输（收到 CAN CAN）")
        if kind == "bad":
            stats["crc_errors"] += 1
            chan.write(bytes([NAK]))
            continue
        if kind == "eot":
            stats["retries"] = 0
            if cur is not None:
                _finish_file(cur, got, log=log, overwrite=overwrite)
                cur = None
                files_done += 1
                eot_seen = 0
                chan.write(bytes([ACK]))
                if not batch:
                    break
                # 批处理：继续请求下一个文件头
                chan.write(bytes([CRC_REQ]))
                continue
            # 没有在收文件就收到 EOT：可能是批结束，也可能是 XMODEM 的二次 EOT
            eot_seen += 1
            # XMODEM 惯例：收方第一次回 NAK（逼对端重发 EOT 确认），第二次 ACK。
            # 这样"发方等 ACK"和"发方等 NAK 再 ACK"两种实现都能收场。
            if not batch and eot_seen == 1:
                chan.write(bytes([NAK]))
                continue
            chan.write(bytes([ACK]))
            break

        # kind == "pkt"
        if seq == 0 and batch:
            name_raw, declared, mode, mtime = parse_header(body)
            if not name_raw:
                # 空头包 = 批结束
                chan.write(bytes([ACK]))
                break
            safe = safe_name(name_raw)
            if declared > max_bytes:
                chan.write(bytes([CAN, CAN]))
                raise XferError("xfer-too-large",
                                f"对端声明 {declared} 字节 > 上限 {max_bytes}",
                                "确认对端文件是否合理；必要时用 --max-bytes 提高上限")
            target = out_root / safe
            if target.exists() and not overwrite:
                chan.write(bytes([CAN, CAN]))
                raise XferError("xfer-exists", f"目标已存在：{target}",
                                "加 --overwrite，或换一个 --dir")
            cur = {"name": safe, "declared": declared, "path": target,
                   "mode": mode, "mtime": mtime, "buf": bytearray(),
                   "expect": 1}
            chan.write(bytes([ACK]))
            chan.write(bytes([CRC_REQ]))
            stats["retries"] = 0
            continue

        if cur is None:
            # 非 YMODEM（或 YMODEM 收到孤立数据包）：按单文件收
            cur = {"name": safe_name(name or f"received.{proto}"), "declared": 0,
                   "path": out_root / safe_name(name or f"received.{proto}"),
                   "mode": 0o644, "mtime": 0, "buf": bytearray(), "expect": 1}
            if cur["path"].exists() and not overwrite:
                chan.write(bytes([CAN, CAN]))
                raise XferError("xfer-exists", f"目标已存在：{cur['path']}",
                                "加 --overwrite，或换一个 --dir")

        expect = cur["expect"]
        if seq == ((expect - 1) & 0xFF):
            # 重复包（我们的 ACK 丢了）：再 ACK 一次，不重复写
            chan.write(bytes([ACK]))
            continue
        if seq != (expect & 0xFF):
            if log:
                log(f"[xfer] 序号跳变：期望 {expect & 0xFF}，收到 {seq} —— 请求重发")
            stats["crc_errors"] += 1
            chan.write(bytes([NAK]))
            continue

        cur["buf"].extend(body)
        cur["expect"] = (expect + 1) & 0xFF
        stats["packets"] += 1
        stats["retries"] = 0
        if len(cur["buf"]) > max_bytes:
            chan.write(bytes([CAN, CAN]))
            raise XferError("xfer-too-large",
                            f"累计收到 {len(cur['buf'])} 字节，超过上限 {max_bytes}")
        chan.write(bytes([ACK]))
        if on_progress:
            on_progress({"file": cur["name"], "received": len(cur["buf"]),
                         "declared": cur["declared"], "packets": stats["packets"]})

    if cur is not None:                     # 对端没发 EOT 就断了
        _finish_file(cur, got, log=log, overwrite=overwrite)
        files_done += 1

    elapsed = max(1e-6, time.monotonic() - t0)
    total = sum(f["bytes"] for f in got)
    return {
        "ok": bool(got), "proto": proto, "direction": "recv",
        "files": got, "bytes": total, "files_done": files_done,
        "packets": stats["packets"], "crc_errors": stats["crc_errors"],
        "checksum": "crc16" if crc else "checksum8",
        "packet_size": size, "elapsed_s": round(elapsed, 3),
        "bps": int(total * 8 / elapsed),
    }


def _finish_file(cur: dict, got: list[dict], *, log=None,
                 overwrite: bool = False) -> None:
    """把缓冲区落盘。**先写临时文件再改名**，避免半截文件被当成成品。

    * YMODEM：报文里有声明大小，按它截断（多余的是包尾填充）。
    * XMODEM：协议**不传大小**，只能按惯例剥掉尾部的 0x1A 填充；
      剥掉的字节数如实记进结果（``stripped_pad``），不悄悄改数据。
    """
    data = bytes(cur["buf"])
    declared = cur.get("declared") or 0
    stripped = 0
    if declared:
        if len(data) > declared:
            data = data[:declared]
    else:
        cut = len(data)
        while cut > 0 and data[cut - 1] == PAD:
            cut -= 1
        stripped = len(data) - cut
        data = data[:cut]
    path: Path = cur["path"]
    if path.exists() and not overwrite:
        raise XferError("xfer-exists", f"目标已存在：{path}", "加 --overwrite")
    tmp = path.with_name(path.name + ".part")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    if cur.get("mtime"):
        try:
            os.utime(path, (time.time(), float(cur["mtime"])))
        except OSError:
            pass
    item = {"name": cur["name"], "path": str(path), "bytes": len(data),
            "declared": declared, "sha": _sha_hint(data),
            "stripped_pad": stripped,
            "truncated": bool(declared and len(data) < declared)}
    got.append(item)
    if log:
        tag = "（短于声明大小，可能对端提前 EOT）" if item["truncated"] else ""
        tail = f"，已剥尾部 0x1A 填充 {stripped} 字节" if stripped else ""
        log(f"[xfer] 已保存 {path}（{len(data)} 字节，sha={item['sha']}）{tail}{tag}")


# ── 文本渲染 ──────────────────────────────────────────────────────
def _human(n: float) -> str:
    for unit in ("B", "KB", "MB"):
        if abs(n) < 1024:
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024.0
    return f"{n:.1f} GB"


def render(res: dict) -> str:
    d = "发送" if res.get("direction") == "send" else "接收"
    head = (f"[elab] {d} {res.get('proto')}：{len(res.get('files') or [])} 个文件、"
            f"{_human(res.get('bytes', 0))}，{res.get('packets', 0)} 包"
            f"（重发 {res.get('retries', 0)}，坏包 {res.get('crc_errors', 0)}），"
            f"{res.get('elapsed_s', 0)}s ≈ {_human(res.get('bps', 0) / 8)}/s")
    lines = [head]
    for f in res.get("files") or []:
        extra = f"  {f['path']}" if f.get("path") else ""
        lines.append(f"[elab]   {f['name']}  {_human(f['bytes'])}  sha={f['sha']}{extra}")
    return "\n".join(lines)
