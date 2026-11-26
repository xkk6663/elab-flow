"""主机↔固件时钟对齐（B6，借鉴 xrdap 的 ClockSync：min-RTT 中点配对）。

## 问题

串口/RTT 流上每个样本记的是 **PC 收到的时间**（``t_us``）。若固件数据自带
自身时间戳（心跳 tick、``up_ms``），两者并不等价——差了一个"固件产生该数据
→ PC 收到"的单向延迟 + 两边时钟的初始偏差。不做对齐，"相邻间隔 ≈ 1.000s"
只能是估算；做了对齐并**如实报误差**，它就变成可标定的量。

## 方法（xrdap ``watch.rs`` 的做法，公式不变）

1. 每次往返：请求发出前记 ``t1``，拿到含固件时间戳 ``fw_ms`` 的响应后记 ``t2``；
2. 假设固件打时间戳的时刻 ≈ 往返中点，则
   ``offset = fw_ms − (t1 + t2) / 2``（fw = host + offset）；
3. 滑窗（默认 32 次）内取 **往返最短** 的一次作为当前偏移（min-filter，
   经典做法：RTT 最小的那一次受排队/调度抖动污染最小）；
4. **误差 = 半个往返**，随结果一起报出——不许假装没有误差。

## 边界（诚实声明）

- 纯流式数据（没有请求-响应对）做不了 RTT 中点，只能退化成单向估计，
  误差没有上界——本模块**不做**这种估计，宁可返回 ``None``；
- ``fw_ms`` 的来源是固件 ``[info] up_ms=...``（HAL_GetTick，1ms 分辨率），
  对齐精度自然也就到毫秒级。
"""

from __future__ import annotations

import re
import time

WINDOW = 32          #: min-filter 滑窗大小（与 xrdap 一致）
UP_MS_RE = re.compile(r"\bup_ms=(\d+)")

__all__ = ["Sample", "ClockSync", "collect", "UP_MS_RE"]


class Sample:
    """一次配对：``t1`` 请求前 / ``t2`` 响应后（``time.time_ns()``），
    ``fw_ms`` 固件在这之间某刻打的时间戳。"""

    __slots__ = ("t1_ns", "t2_ns", "fw_ms")

    def __init__(self, t1_ns: int, t2_ns: int, fw_ms: int) -> None:
        self.t1_ns = t1_ns
        self.t2_ns = t2_ns
        self.fw_ms = fw_ms

    @property
    def rtt_ms(self) -> float:
        return (self.t2_ns - self.t1_ns) / 1e6

    @property
    def offset_ms(self) -> float:
        """fw = host + offset。中点假设：固件打戳时刻 ≈ (t1+t2)/2。"""
        mid_ms = (self.t1_ns + self.t2_ns) / 2 / 1e6
        return self.fw_ms - mid_ms


class ClockSync:
    """min-RTT 滑窗估计器。``estimate()`` 返回 None = 还没有可用样本。"""

    def __init__(self, window: int = WINDOW) -> None:
        if window < 1:
            raise ValueError(f"window 必须 ≥ 1（收到 {window}）")
        self.window = int(window)
        self.samples: list[Sample] = []

    def add(self, t1_ns: int, t2_ns: int, fw_ms: int) -> Sample:
        if t2_ns < t1_ns:
            raise ValueError("t2 早于 t1（时钟倒退？）")
        s = Sample(t1_ns, t2_ns, int(fw_ms))
        self.samples.append(s)
        if len(self.samples) > self.window:
            self.samples.pop(0)
        return s

    def estimate(self) -> dict | None:
        """取滑窗内 RTT 最短的样本；误差 = 半个 RTT，如实报出。

        ``stable`` 判滑窗内偏移的漂移：spread 超过 4×误差 + 5ms 视为不稳定
        （典型原因：停核轮询期间固件时钟落后墙钟、或两边时钟不同源）。
        不稳定时 offset 只代表**最近一次采样时刻**的换算，跨时间使用要重测。
        """
        if not self.samples:
            return None
        best = min(self.samples, key=lambda s: s.rtt_ms)
        offsets = [s.offset_ms for s in self.samples]
        spread = max(offsets) - min(offsets)
        err = best.rtt_ms / 2
        stable = spread <= max(4 * err, 5.0)
        return {
            "offset_ms": round(best.offset_ms, 3),
            "rtt_ms": round(best.rtt_ms, 3),
            "error_ms": round(err, 3),               # 误差 = 半个往返
            "samples": len(self.samples),
            "window": self.window,
            "spread_ms": round(spread, 3),
            "stable": stable,
        }


def parse_up_ms(text: str) -> int | None:
    """从 ``[info] ... up_ms=123456`` 抽固件毫秒；没有返回 None。"""
    m = UP_MS_RE.search(text)
    return int(m.group(1)) if m else None


def collect(reader, *, samples: int = 8, wait_s: float = 1.0,
            command: str = "info", log=None) -> tuple[ClockSync, list[dict]]:
    """对一块已经定位好的 RTT 目标跑 N 次往返，返回 ``(ClockSync, 明细)``。

    ``reader`` 是 ``services/elab.rtt.Reader``：``write_down`` 发命令、
    ``poll`` 收上行。每次样本：``t1 → 写命令 → 轮询至看到 up_ms 或超时 → t2``。
    读不到回包的样本**如实记为 failed**，不悄悄重试凑数。
    """
    if samples < 1:
        raise ValueError(f"samples 必须 ≥ 1（收到 {samples}）")
    cs = ClockSync()
    detail: list[dict] = []
    eol = b"\n" if not command.endswith("\n") else b""
    for i in range(int(samples)):
        reader.discard()                      # 丢弃历史积压，只认本次回包
        t1 = time.time_ns()
        res = reader.write_down(command.encode("utf-8") + eol)
        if not res.get("ok"):
            detail.append({"i": i, "ok": False,
                           "error": f"下行写入失败：{res.get('error')}"})
            continue
        deadline = time.monotonic() + float(wait_s)
        got: str = ""
        while time.monotonic() < deadline:
            # 目标要跑起来才有回包：每次 poll 都可能停核，间隔太密反而饿死固件
            time.sleep(0.2)
            data = reader.poll()
            if not data:
                continue
            got += data.decode("utf-8", "replace")   # 回包可能分多次 poll 到
            if UP_MS_RE.search(got):
                break
        t2 = time.time_ns()
        fw_ms = parse_up_ms(got)
        if fw_ms is None:
            detail.append({"i": i, "ok": False,
                           "error": f"{wait_s:g}s 内没等到 up_ms 回包"})
            continue
        s = cs.add(t1, t2, fw_ms)
        row = {"i": i, "ok": True, "fw_ms": fw_ms,
               "rtt_ms": round(s.rtt_ms, 3),
               "offset_ms": round(s.offset_ms, 3)}
        detail.append(row)
        if log:
            log(f"[clocksync] #{i + 1}/{samples}: fw={fw_ms}ms "
                f"rtt={s.rtt_ms:.1f}ms offset={s.offset_ms:+.1f}ms")
    return cs, detail
