"""ymodem / xmodem 传输内核的端到端单测（无硬件：内存双端管道）。

为什么用真跑而不是 mock：协议的正确性全在**时序与握手**上（谁先发 'C'、
ACK 丢了怎么办、EOT 要不要 NAK 一次），mock 掉对端就什么都测不到。
所以这里给两边各接一根内存管道，让 send() 与 recv() 在**真线程**里对跑。
"""

from __future__ import annotations

import hashlib
import json
import queue
import tempfile
import threading
import time
import unittest
from pathlib import Path

from elab import ymodem as ym


class MemIO:
    """最小双工 IO：read(n) 最多等 20ms 就返回（模拟串口的 200ms 空读）。"""

    def __init__(self, inbox: queue.Queue, outbox: queue.Queue):
        self.inbox = inbox
        self.outbox = outbox
        self._buf = bytearray()
        self.written = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def close(self):
        pass

    def read(self, n: int) -> bytes:
        while not self._buf:
            try:
                self._buf += self.inbox.get(timeout=0.02)
            except queue.Empty:
                return b""
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def write(self, data: bytes) -> int:
        self.written += len(data)
        self.outbox.put(bytes(data))
        return len(data)


def _pair():
    ab, ba = queue.Queue(), queue.Queue()
    return MemIO(ab, ba), MemIO(ba, ab)


class LossyIO(MemIO):
    """接收方 → 发送方方向：丢掉前 n 个 ACK，模拟"我方 ACK 被噪声吃掉"。"""

    def __init__(self, inbox, outbox, drop_acks: int = 0):
        super().__init__(inbox, outbox)
        self.drop_acks = drop_acks

    def write(self, data: bytes) -> int:
        if self.drop_acks and ym.ACK in data:
            self.drop_acks -= 1
            return len(data)
        return super().write(data)


class PyserialLikeIO:
    """模拟 **pyserial 的 ``read(n)``**：凑不满 n 就要等满"端口超时"才返回。

    这正是 C40k 的现场：YMODEM 停等，发完一包只等 1 个字节的 ACK，而
    ``read(512)`` 会为这一个字节再等满 200ms。没有 ``in_waiting`` 时无解，
    所以修法是"先问有多少、再按数读"。
    """

    TIMEOUT_S = 0.05          # 缩小版"端口超时"，让用例跑得快

    def __init__(self, data: bytes = b""):
        self.buf = bytearray(data)
        self.calls: list[int] = []

    @property
    def in_waiting(self) -> int:
        return len(self.buf)

    def read(self, n: int) -> bytes:
        self.calls.append(n)
        if not self.buf:
            time.sleep(self.TIMEOUT_S)     # 空读也要等满超时
            return b""
        take = min(n, len(self.buf))
        out = bytes(self.buf[:take])
        del self.buf[:take]
        if take < n:
            time.sleep(self.TIMEOUT_S)     # ★ 关键：没凑满就罚一次超时
        return out


class ShellIO:
    """没有 ``in_waiting`` 的 IO（内存管道/测试替身）：必须退回老路径。"""

    def __init__(self, data: bytes = b""):
        self.buf = bytearray(data)
        self.calls: list[int] = []

    def read(self, n: int) -> bytes:
        self.calls.append(n)
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out


class TestChanFill(unittest.TestCase):
    """``Chan._fill`` 必须是"有多少拿多少"（C40k，这一条值 40% 吞吐）。"""

    def test_asks_one_byte_when_idle(self):
        io = PyserialLikeIO(b"")           # 空
        chan = ym.Chan(io, read_size=512)
        self.assertFalse(chan._fill())
        self.assertEqual(io.calls, [1], "没到货时只等 1 字节，不要求凑满 512")

    def test_asks_only_what_arrived(self):
        io = PyserialLikeIO(b"\x06")       # 恰好一个 ACK
        chan = ym.Chan(io, read_size=512)
        self.assertTrue(chan._fill())
        self.assertEqual(io.calls, [1])
        self.assertEqual(bytes(chan._buf), b"\x06")

    def test_bulk_when_many_available(self):
        io = PyserialLikeIO(bytes(range(64)))
        chan = ym.Chan(io, read_size=512)
        chan._fill()
        self.assertEqual(io.calls, [64], "到货 64 字节就一次读 64，不多要")
        self.assertEqual(len(chan._buf), 64)

    def test_caps_at_read_size(self):
        io = PyserialLikeIO(bytes(2000))
        chan = ym.Chan(io, read_size=512)
        chan._fill()
        self.assertEqual(io.calls, [512], "不能一次把 2000 字节全拽进来")

    def test_legacy_io_without_in_waiting(self):
        io = ShellIO(b"abc")
        chan = ym.Chan(io, read_size=512)
        self.assertTrue(chan._fill())
        self.assertEqual(io.calls, [512], "问不出 in_waiting 时退回原语义")

    def test_single_byte_acks_cost_no_timeout(self):
        """回归护栏：3 个 1 字节 ACK 不许各罚一次端口超时。"""
        io = PyserialLikeIO(b"\x06\x06\x06")
        chan = ym.Chan(io, read_size=512)
        t0 = time.monotonic()
        got = [chan.read_byte(1.0) for _ in range(3)]
        elapsed = time.monotonic() - t0
        self.assertEqual(got, [ym.ACK] * 3)
        self.assertLess(elapsed, PyserialLikeIO.TIMEOUT_S,
                        f"取 3 个 ACK 花了 {elapsed:.3f}s —— 又退回 read(512) 了？")


class TestPrimitives(unittest.TestCase):
    def test_crc16_known_vector(self):
        # CRC-16/XMODEM 的标准测试向量
        self.assertEqual(ym.crc16(b"123456789"), 0x31C3)

    def test_packet_roundtrip_128(self):
        data = bytes(range(128))
        pkt = ym.build_packet(7, data)
        self.assertEqual(pkt[0], ym.SOH)
        self.assertEqual(pkt[1], 7)
        self.assertEqual(pkt[2], 0xF8)
        self.assertEqual(len(pkt), 1 + 2 + 128 + 2)
        self.assertEqual(ym.crc16(pkt[3:3 + 128]), (pkt[131] << 8) | pkt[132])

    def test_packet_roundtrip_1k_pads_tail(self):
        pkt = ym.build_packet(1, b"abc", size=ym.PKT_1K, crc=True)
        self.assertEqual(pkt[0], ym.STX)
        self.assertEqual(pkt[3 + 3:3 + 8], bytes([ym.PAD]) * 5)

    def test_checksum_packet(self):
        body = b"x" * 128
        pkt = ym.build_packet(2, body, crc=False)
        self.assertEqual(len(pkt), 1 + 2 + 128 + 1)
        self.assertEqual(pkt[-1], ym.checksum8(body))

    def test_safe_name_blocks_escape(self):
        cases = {
            "../../etc/passwd": "passwd",
            r"..\..\Windows\System32\evil.dll": "evil.dll",
            "C:/Windows/x.dll": "x.dll",
            "/abs/path/fw.bin": "fw.bin",
            "..": "received.bin",
            "": "received.bin",
            "a<b>c|d?.bin": "abcd.bin",
            "CON": "_CON",
            "trailing. . ": "trailing",
        }
        for raw, want in cases.items():
            self.assertEqual(ym.safe_name(raw), want, raw)

    def test_parse_header(self):
        body = b"fw.bin\x001234 100644 1700000000\x00" + bytes([ym.PAD]) * 10
        name, size, mode, mtime = ym.parse_header(body)
        self.assertEqual((name, size, mode, mtime), ("fw.bin", 1234, 0o100644, 1700000000))

    def test_parse_header_minimal(self):
        name, size, mode, mtime = ym.parse_header(b"only.bin\x00")
        self.assertEqual(name, "only.bin")
        self.assertEqual(size, 0)


class TestEndToEnd(unittest.TestCase):
    def _run(self, proto: str, items: list[ym.FileItem], *, drop_acks: int = 0,
             timeout: float = 2.0):
        tx, rx = _pair()
        if drop_acks:
            rx = LossyIO(rx.inbox, rx.outbox, drop_acks=drop_acks)
        out = Path(tempfile.mkdtemp(prefix="elab-xfer-"))
        box: dict = {}

        def sender():
            try:
                box["send"] = ym.send(tx, items, proto=proto, timeout=timeout,
                                      retries=6)
            except Exception as exc:                      # noqa: BLE001
                box["send_error"] = exc

        th = threading.Thread(target=sender, daemon=True)
        th.start()
        try:
            box["recv"] = ym.recv(rx, out, proto=proto, timeout=timeout,
                                  retries=6, overwrite=True)
        finally:
            th.join(15)
        self.assertNotIn("send_error", box, f"发送端失败：{box.get('send_error')!r}")
        return box["send"], box["recv"], out

    def test_ymodem_multi_file(self):
        blob = bytes((i * 37) & 0xFF for i in range(30000))
        items = [ym.FileItem("a.bin", data=blob),
                 ym.FileItem("empty.bin", data=b""),
                 ym.FileItem("b.bin", data=b"hello ymodem")]
        s, r, out = self._run("ymodem", items)
        self.assertTrue(s["ok"] and r["ok"])
        self.assertEqual([f["name"] for f in r["files"]],
                         ["a.bin", "empty.bin", "b.bin"])
        got = (out / "a.bin").read_bytes()
        self.assertEqual(hashlib.sha256(got).hexdigest(),
                         hashlib.sha256(blob).hexdigest())
        self.assertEqual((out / "empty.bin").read_bytes(), b"")
        self.assertEqual((out / "b.bin").read_bytes(), b"hello ymodem")
        self.assertEqual(r["bytes"], len(blob) + len("hello ymodem"))
        # 30KB / 1K ≈ 30 包，加 3 个头包 + 1 个结束包
        self.assertGreaterEqual(s["packets"], 30)

    def test_ymodem128(self):
        blob = bytes(range(256)) * 2
        s, r, out = self._run("ymodem128", [ym.FileItem("x.bin", data=blob)])
        self.assertTrue(s["ok"] and r["ok"])
        self.assertEqual((out / "x.bin").read_bytes(), blob)
        self.assertEqual(s["packet_size"], 128)

    def test_xmodem1k_single_file(self):
        blob = b"FW" * 5000
        s, r, out = self._run("xmodem1k", [ym.FileItem("fw.bin", data=blob)])
        self.assertTrue(s["ok"] and r["ok"])
        # XMODEM 没有文件名字段：落盘名由接收方 --name 决定（默认 received.xmodem1k）
        files = list(out.iterdir())
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].read_bytes(), blob)

    def test_ack_loss_triggers_retransmit(self):
        blob = bytes(range(256)) * 8
        s, r, out = self._run("ymodem", [ym.FileItem("l.bin", data=blob)],
                              drop_acks=1)
        self.assertTrue(s["ok"] and r["ok"])
        self.assertGreaterEqual(s["retries"], 1, "丢了一个 ACK 却没有重发记录")
        self.assertEqual((out / "l.bin").read_bytes(), blob)
        self.assertEqual(len(r["files"]), 1, "重复包被当成第二个文件写盘了")

    def test_send_rejects_multi_file_xmodem(self):
        tx, _rx = _pair()
        with self.assertRaises(ym.XferError) as cm:
            ym.send(tx, [ym.FileItem("a", data=b"1"), ym.FileItem("b", data=b"2")],
                    proto="xmodem", timeout=0.2, retries=1)
        self.assertEqual(cm.exception.code, "xfer-bad-proto")

    def test_unknown_protocol(self):
        tx, _rx = _pair()
        with self.assertRaises(ym.XferError) as cm:
            ym.send(tx, [ym.FileItem("a", data=b"1")], proto="zmodem")
        self.assertEqual(cm.exception.code, "xfer-bad-proto")


class TestRecvGuards(unittest.TestCase):
    def test_refuse_overwrite(self):
        tx, rx = _pair()
        out = Path(tempfile.mkdtemp(prefix="elab-xfer-"))
        (out / "a.bin").write_bytes(b"old")
        box: dict = {}

        def sender():
            try:
                ym.send(tx, [ym.FileItem("a.bin", data=b"new")], proto="ymodem",
                        timeout=1.0, retries=3)
            except Exception as exc:                      # noqa: BLE001
                box["send_error"] = exc

        th = threading.Thread(target=sender, daemon=True)
        th.start()
        with self.assertRaises(ym.XferError) as cm:
            ym.recv(rx, out, proto="ymodem", timeout=1.0, retries=3)
        th.join(10)
        self.assertEqual(cm.exception.code, "xfer-exists")
        self.assertEqual((out / "a.bin").read_bytes(), b"old", "已存在的文件被改写了")

    def test_enforces_max_bytes(self):
        tx, rx = _pair()
        out = Path(tempfile.mkdtemp(prefix="elab-xfer-"))

        def sender():
            try:
                ym.send(tx, [ym.FileItem("big.bin", data=bytes(4096))],
                        proto="ymodem", timeout=1.0, retries=3)
            except Exception:                             # noqa: BLE001
                pass

        th = threading.Thread(target=sender, daemon=True)
        th.start()
        with self.assertRaises(ym.XferError) as cm:
            ym.recv(rx, out, proto="ymodem", timeout=1.0, retries=3, max_bytes=1024)
        th.join(10)
        self.assertEqual(cm.exception.code, "xfer-too-large")
        self.assertEqual(list(out.iterdir()), [], "超限时不该落下任何文件")

    def test_no_response_is_explicit(self):
        """对端一言不发 → 明确的 xfer-no-response，而不是静默成功。"""
        tx, _rx = _pair()
        with self.assertRaises(ym.XferError) as cm:
            ym.send(tx, [ym.FileItem("a", data=b"1")], proto="ymodem",
                    timeout=0.3, retries=2)
        self.assertEqual(cm.exception.code, "xfer-no-response")


class TestCmdXfer(unittest.TestCase):
    """CLI 接线测试：验证参数名、进度、退出码、JSON 输出真的对得上内核。"""

    def _args(self, **kw):
        import argparse
        base = dict(cmd="xfer", xfer_cmd="send", project="p", file=[], proto="ymodem",
                    port="", baud=0, line=None, timeout=1.0, retries=4, json=True,
                    dir="", name="", overwrite=True, max_bytes=1 << 20)
        base.update(kw)
        return argparse.Namespace(**base)

    def _patch(self, peer_io):
        from unittest import mock
        from elab import serialtransport as st
        from elab import serialport
        target = st.Target(kind="serial", label="COM_TEST", port_spec="COM_TEST",
                           baud=115200, line=serialport.LineConfig())
        return (
            mock.patch.object(st, "resolve", return_value=target),
            mock.patch.object(st, "open", return_value=peer_io),
        )

    def test_cli_send_json(self):
        import contextlib
        import io as iomod
        from elab.__main__ import cmd_xfer
        blob = b"CLI" * 900
        tx, rx = _pair()
        src_dir = Path(tempfile.mkdtemp(prefix="elab-cli-src-"))
        dst_dir = Path(tempfile.mkdtemp(prefix="elab-cli-dst-"))
        src = src_dir / "x.bin"
        src.write_bytes(blob)
        box = {}

        def peer():
            box["r"] = ym.recv(rx, dst_dir, proto="ymodem", timeout=1.0, retries=4,
                              overwrite=True)

        th = threading.Thread(target=peer, daemon=True)
        th.start()
        p1, p2 = self._patch(tx)
        buf = iomod.StringIO()
        with p1, p2, contextlib.redirect_stdout(buf):
            rc = cmd_xfer(None, self._args(file=[str(src)]))
        th.join(10)
        self.assertEqual(rc, 0, buf.getvalue())
        data = json.loads(buf.getvalue())
        self.assertTrue(data["ok"])
        self.assertEqual(data["bytes"], len(blob))
        self.assertEqual((dst_dir / "x.bin").read_bytes(), blob)
        self.assertNotIn("send_error", box)

    def test_cli_missing_file_is_explicit(self):
        import contextlib
        import io as iomod
        from elab.__main__ import cmd_xfer
        tx, _rx = _pair()
        p1, p2 = self._patch(tx)
        buf = iomod.StringIO()
        with p1, p2, contextlib.redirect_stdout(buf), contextlib.redirect_stderr(iomod.StringIO()):
            rc = cmd_xfer(None, self._args(file=["no-such-file.bin"]))
        self.assertEqual(rc, 1)
        self.assertIn("xfer-bad-file", buf.getvalue())

    def test_cli_recv_json(self):
        import contextlib
        import io as iomod
        from elab.__main__ import cmd_xfer
        blob = b"RECV" * 700
        tx, rx = _pair()
        out = Path(tempfile.mkdtemp(prefix="elab-cli-"))

        def peer():
            time.sleep(0.05)
            ym.send(tx, [ym.FileItem("in.bin", data=blob)], proto="ymodem",
                    timeout=1.0, retries=4)

        th = threading.Thread(target=peer, daemon=True)
        th.start()
        p1, p2 = self._patch(rx)
        buf = iomod.StringIO()
        with p1, p2, contextlib.redirect_stdout(buf):
            rc = cmd_xfer(None, self._args(xfer_cmd="recv", dir=str(out), file=[]))
        th.join(10)
        self.assertEqual(rc, 0, buf.getvalue())
        data = json.loads(buf.getvalue())
        self.assertTrue(data["ok"])
        self.assertEqual((out / "in.bin").read_bytes(), blob)


if __name__ == "__main__":
    unittest.main()
