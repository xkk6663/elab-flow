"""真板手工脚本：把 YMODEM 一次传输的"主机写"与"设备应答"分开计时。

为什么需要（这条脚本直接换来 69% 的吞吐）
-----------------------------------------
停等协议下"一包为什么慢"只有三种可能：**线上时间**（波特率，改不了）、
**主机写**、**设备应答**。合成一个"总耗时"永远分不清，于是很容易往错的方向优化
（本次实测就白猜过 Flash 编程 —— 回读才发现 49KB 只花 194ms）。

本脚本用两个探针分别计时：

* ``Chan.write``  —— 一包 1029 字节进 OS 缓冲花了多久（pyserial 部分阻塞）
* ``_await_ack``  —— 从写完到收到 ACK 花了多久（含剩余线上时间 + 设备处理）

判读方法：
* ACK 延迟分布**极窄**（如 121~129ms）→ 固定等待，查语义/超时，别查数据量；
* 极窄且接近端口超时（200ms）→ 十有八九是 ``read(n)`` 在"等凑满 n 字节"（C40k）；
* 只有个别包慢（p90 正常、max 巨大）→ 扇区擦除那一包，正常。

用法
----
    python tests/manual/open_boot_window.py           # 先把窗口打开
    python tests/manual/probe_ymodem_ack.py COM10 .work/stm32f411ceu6/411.bin

⚠ 本脚本会 **monkeypatch** `elab.ymodem` 的两个内部点（`_await_ack`、`Chan.write`），
只在进程内生效；它不进 CI（要真板 + 串口）。
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services"))

import elab.ymodem as Y                                          # noqa: E402
from elab.serialport import SerialIO                             # noqa: E402


def _stat(name: str, xs: list[float]) -> None:
    xs = sorted(xs)
    n = len(xs)
    if not n:
        print(f"{name}: 无样本")
        return
    print(f"{name}: n={n} min={xs[0]:.1f} p50={xs[n // 2]:.1f} "
          f"p90={xs[int(n * 0.9)]:.1f} max={xs[-1]:.1f} 合计={sum(xs):.0f}ms")


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    port = argv[0] if argv else "COM10"
    path = argv[1] if len(argv) > 1 else ".work/stm32f411ceu6/411.bin"
    if not Path(path).exists():
        print(f"[probe] 文件不存在：{path}", file=sys.stderr)
        return 1

    wr: list[float] = []
    ack: list[float] = []
    orig_ack = Y._await_ack
    orig_write = Y.Chan.write

    def timed_ack(chan, *, timeout):
        t0 = time.monotonic()
        try:
            return orig_ack(chan, timeout=timeout)
        finally:
            ack.append((time.monotonic() - t0) * 1000.0)

    def timed_write(self, data):
        t0 = time.monotonic()
        try:
            return orig_write(self, data)
        finally:
            wr.append((time.monotonic() - t0) * 1000.0)

    Y._await_ack = timed_ack
    Y.Chan.write = timed_write

    io = SerialIO(port, baud=115200, for_write=True)
    io.open()
    t0 = time.monotonic()
    try:
        res = Y.send(io, [Y.FileItem(name=Path(path).name, path=path)],
                     proto="ymodem", timeout=10.0, retries=10,
                     log=lambda m: print(m))
    finally:
        io.close()
    elapsed = time.monotonic() - t0

    print(f"\n结果：{res['packets']} 包 / {res['bytes']} 字节 / "
          f"重发 {res['retries']} / 坏包 {res['crc_errors']} / {elapsed:.2f}s")
    if elapsed > 0:
        print(f"吞吐：{res['bytes'] / elapsed / 1024:.2f} KB/s")
    _stat("主机 write", wr)
    _stat("设备 ACK  ", ack)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
