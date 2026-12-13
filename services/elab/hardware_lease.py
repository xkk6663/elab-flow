"""elab.hardware_lease —— 硬件租约台账：谁占着哪块硬件、为什么、还要等多久。

设计依据：`docs/reports/优化方案_lynx-imager_2026-12-11.md` P0-1。

为什么需要它
------------
我们已经有**局部**互斥（串口监视 ↔ 闭环 run 双向 409、debug 独占 openocd、
gdb 端口占用预检），但**没有一个地方能回答**：

    现在到底哪块硬件、被谁、因为什么占着？为什么我这一步被拒了？

于是同一件事被拒绝时，三个入口（CLI / 驾驶舱 / DSH 面板）各写各的文案，
用户还得自己拼图。本模块只做三件事，全部是**只读投影 + 一处登记**：

1. **登记**：拿到硬件的一方 `acquire()`，离开作用域自动释放（RAII，不靠 finally）；
2. **判冲突**：按 **物理资源 key** 判（`key=None` = 全局操作，与所有冲突；
   同 key 冲突，不同 key 可并发 —— 两个 COM 口本来就不该互相挡）；
3. **说理由**：`snapshot()` / `reasons()` 给界面与 agent 一份**人可读 + 机器可判**的现状。

边界（重要，别越界）
--------------------
- 本台账**不替代**既有的串口让位/回归逻辑（`cockpit/server.py` 的 `_serial_yield_*`）：
  串口真正开/关的权威仍在那边，这里只**记账并对外汇报**，避免出现两套互斥互相打架。
- 台账是**进程内**的。跨进程（另开一个 `elab` CLI、Keil、CubeProgrammer）不在这里——
  那类占用只能靠 OS 句柄（串口自己会 `ACCESS_DENIED`）与外部进程检测（`elab.devown`）。
- 不做优先级、不做排队：冲突就是拒绝并给出理由（与仓库「不猜、不静默降级」的口径一致）。
"""

from __future__ import annotations

import itertools
import threading
import time
from dataclasses import dataclass, field

#: 全局 key：拿它等于「我要独占所有硬件」（装驱动、环境自检、批量操作）。
GLOBAL_KEY = None

BUSY_CODE = "hardware-busy"


# ── 资源 key ──────────────────────────────────────────────────────
def serial_key(port: str, vid=None, pid=None, sn: str = "") -> str:
    """串口 key：**物理身份优先**，拿不到身份才退化成 COM 名。

    ★ 为什么要带 vid/pid/sn：换一块板插同一个 COM 号时，名字一模一样，
      只有物理身份能区分「同一根线」还是「另一块板」（见 P1-4）。
    """
    name = str(port or "").strip()
    if not name:
        return "serial:?"
    parts = [name]
    if vid is not None and pid is not None:
        parts.append(f"{int(vid) & 0xFFFF:04x}:{int(pid) & 0xFFFF:04x}")
        if sn:
            parts.append(str(sn))
    return "serial:" + "/".join(parts)


def probe_key(backend: str, iface: str = "") -> str:
    """探针 key：同一支探针（backend + interface cfg）同一时刻只能有一个持有者。"""
    b = str(backend or "?").strip()
    i = str(iface or "").strip()
    return f"probe:{b}" + (f"/{i}" if i else "")


def describe_key(key: str | None) -> str:
    if key is None:
        return "全部硬件"
    head, _, rest = str(key).partition(":")
    if head == "serial":
        return f"串口 {rest}" if rest else "串口"
    if head == "probe":
        return f"探针 {rest}" if rest else "探针"
    return str(key)


# ── 异常 ──────────────────────────────────────────────────────────
class Busy(Exception):
    """拿不到硬件租约。`code` 供路由映射 409，`reasons` 直接给人看。"""

    code = BUSY_CODE

    def __init__(self, operation: str, reasons: list[str], key: str | None = None):
        self.operation = operation
        self.key = key
        self.reasons = list(reasons)
        tail = "；".join(self.reasons) if self.reasons else "有冲突的硬件任务正在运行"
        super().__init__(f"{operation}被拒：{tail}")

    def as_dict(self) -> dict:
        return {"ok": False, "code": self.code, "operation": self.operation,
                "key": self.key, "reasons": self.reasons}


# ── 一条活动 ──────────────────────────────────────────────────────
@dataclass
class Activity:
    id: int
    owner: str
    operation: str
    scope: str = ""
    key: str | None = None
    since: float = field(default_factory=time.time)
    ttl_s: float | None = None
    note: str = ""

    def age_s(self) -> float:
        return max(0.0, time.time() - self.since)

    def expired(self) -> bool:
        return self.ttl_s is not None and self.age_s() > float(self.ttl_s)

    def describe(self) -> str:
        """一行给人看：``agent：串口监视（TEST）· 串口 COM10 · 12s``。"""
        who = f"{self.owner}：{self.operation}"
        if self.scope:
            who += f"（{self.scope}）"
        age = self.age_s()
        age_s = f"{age:.0f}s" if age < 600 else f"{age / 60:.0f}min"
        extra = f" · {self.note}" if self.note else ""
        return f"{who} · {describe_key(self.key)} · {age_s}{extra}"

    def as_dict(self) -> dict:
        return {"id": self.id, "owner": self.owner, "operation": self.operation,
                "scope": self.scope, "key": self.key, "since": self.since,
                "age_s": round(self.age_s(), 1), "ttl_s": self.ttl_s,
                "note": self.note, "text": self.describe()}


# ── 台账 ──────────────────────────────────────────────────────────
class Registry:
    """进程内活动表。所有方法线程安全（驾驶舱是多线程 HTTP 服务）。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._items: dict[int, Activity] = {}
        self._seq = itertools.count(1)

    # -- 内部 --
    def _live(self) -> list[Activity]:
        """顺手清掉过期条目（TTL 到期 = 会话已死，不必等人来释放）。"""
        dead = [i for i, a in self._items.items() if a.expired()]
        for i in dead:
            self._items.pop(i, None)
        return sorted(self._items.values(), key=lambda a: a.id)

    @staticmethod
    def _conflicts(want: str | None, have: str | None) -> bool:
        """全局冲突一切；有 key 时只有同 key 冲突。"""
        if want is None or have is None:
            return True
        return want == have

    # -- 对外 --
    def acquire(self, owner: str, operation: str, *, scope: str = "",
                key: str | None = None, ttl_s: float | None = None,
                note: str = "") -> "Lease":
        """拿租约；冲突抛 :class:`Busy`（不等待、不排队）。"""
        with self._lock:
            live = self._live()
            blockers = [a for a in live if self._conflicts(key, a.key)]
            if blockers:
                raise Busy(operation, [a.describe() for a in blockers], key)
            act = Activity(id=next(self._seq), owner=str(owner or "?"),
                           operation=str(operation or "?"), scope=str(scope or ""),
                           key=key, ttl_s=ttl_s, note=note)
            self._items[act.id] = act
            return Lease(self, act)

    def release(self, lease_id: int) -> None:
        with self._lock:
            self._items.pop(int(lease_id), None)

    def is_free(self, key: str | None = None) -> bool:
        with self._lock:
            return not any(self._conflicts(key, a.key) for a in self._live())

    def snapshot(self) -> dict:
        with self._lock:
            live = self._live()
            return {"busy": bool(live),
                    "activities": [a.as_dict() for a in live],
                    "reasons": [a.describe() for a in live]}

    def reasons(self) -> list[str]:
        with self._lock:
            return [a.describe() for a in self._live()]

    def clear(self) -> None:
        """只给测试用：清空台账。"""
        with self._lock:
            self._items.clear()


class Lease:
    """一张租约。`with` 退出即释放；也可手动 :meth:`release`（幂等）。"""

    __slots__ = ("_reg", "_act", "_released")

    def __init__(self, reg: Registry, act: Activity):
        self._reg = reg
        self._act = act
        self._released = False

    # 只读属性
    @property
    def id(self) -> int:
        return self._act.id

    @property
    def key(self) -> str | None:
        return self._act.key

    def describe(self) -> str:
        return self._act.describe()

    def renew(self, ttl_s: float) -> None:
        """续期：长任务（大镜像烧录）按进度续，别让 TTL 提前把别人放进来。"""
        self._act.ttl_s = float(ttl_s)
        self._act.since = time.time()

    def release(self) -> None:
        if not self._released:
            self._released = True
            self._reg.release(self._act.id)

    def __enter__(self) -> "Lease":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.release()
        return False            # 不吞异常


# ── 进程级默认台账 ────────────────────────────────────────────────
_REG = Registry()


def acquire(owner: str, operation: str, **kw) -> Lease:
    return _REG.acquire(owner, operation, **kw)


def release(lease_id: int) -> None:
    _REG.release(lease_id)


def is_free(key: str | None = None) -> bool:
    return _REG.is_free(key)


def snapshot() -> dict:
    return _REG.snapshot()


def reasons() -> list[str]:
    return _REG.reasons()


def clear() -> None:
    _REG.clear()


__all__ = ["BUSY_CODE", "GLOBAL_KEY", "Activity", "Busy", "Lease", "Registry",
           "acquire", "clear", "describe_key", "is_free", "probe_key",
           "reasons", "release", "serial_key", "snapshot"]
