"""elab.devown —— 外部进程占用检测：是谁占着探针 / 串口？

设计依据：`docs/reports/优化方案_lynx-imager_2026-12-11.md` P0-2。

要解决的问题
------------
openocd 抢不到探针时只会说 ``Error: open failed`` 或
``unable to find a matching CMSIS-DAP device``；串口打不开时只有一个
``ERROR_ACCESS_DENIED``（我们已经在 ``serialport._LOST_ERRORS`` 里认得出这个码）。
用户看到的是天书，于是去拔插、去杀进程、去重装驱动 —— **其实只是 Keil 还开着**。

本模块回答一个很窄的问题：**这台机器上，有没有别的进程正拿着我们想要的东西？**

三条硬规矩（都是踩过坑写下来的）
--------------------------------
1. **只认「不是我们自己」的进程**：openocd 是我们 spawn 的，绝不能把自己拦下来；
   所以比的是 ``ppid``：父进程 == 本进程 → 我们的子进程，放行。
2. **拿不到信息就说拿不到**：进程表读不到、父进程未知 → 返回 ``unknown``，
   **绝不假装空闲**（与仓库「不冒充成功」同一口径）。
3. **名单不进内核**：什么算「会抢硬件的程序」是**主机事实**，放
   ``elab.host.yaml: external_holders``；这里只提供一份保守默认值。
"""

from __future__ import annotations

import fnmatch
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass

#: 保守默认名单：**只放确实会独占探针或串口的程序**。
#: 编辑器/IDE 主体（code、eclipse）故意不放 —— 它们开着不代表占着硬件，误报更烦人。
DEFAULT_HOLDERS = (
    "openocd", "pyocd", "probe-rs", "st-flash", "STM32_Programmer_CLI",
    "STM32CubeProgrammer", "JLink*", "dfu-util", "esptool", "openixcli",
    "OpenOCD*", "TeraTerm", "putty", "SecureCRT", "MobaXterm", "sscom*",
)

#: 进程表缓存时长：doctor 一次体检会问好几遍，没必要每次起 PowerShell。
CACHE_TTL_S = 2.0


@dataclass
class Proc:
    pid: int
    ppid: int          # -1 = 未知（降级后端拿不到父进程）
    name: str


@dataclass
class Holder:
    pid: int
    ppid: int
    name: str
    pattern: str = ""

    def describe(self) -> str:
        where = f"父进程 {self.ppid}" if self.ppid > 0 else "父进程未知"
        return f"{self.name}（PID {self.pid}，{where}）"


class Unavailable(Exception):
    """进程表读不到 —— 调用方必须据此报 unknown，不能当空闲。"""


_cache: tuple[float, list[Proc]] | None = None


# ── 进程表 ────────────────────────────────────────────────────────
def list_processes(*, use_cache: bool = True) -> list[Proc]:
    """返回当前进程列表；读不到抛 :class:`Unavailable`。"""
    global _cache
    now = time.time()
    if use_cache and _cache is not None and now - _cache[0] < CACHE_TTL_S:
        return _cache[1]
    procs = _win_procs() if sys.platform.startswith("win") else _posix_procs()
    _cache = (now, procs)
    return procs


def clear_cache() -> None:
    global _cache
    _cache = None


def _win_procs() -> list[Proc]:
    """PowerShell + CIM 取 pid/ppid/name（一次 ~0.3 s，可接受）。

    为什么不 ``tasklist``：它不给父进程号，而「父进程是谁」正是我们区分
    「自己的子进程」与「别人开的程序」的唯一依据。
    """
    script = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
              "$ErrorActionPreference='Stop';"
              "Get-CimInstance Win32_Process -Property ProcessId,ParentProcessId,Name"
              "|Select-Object ProcessId,ParentProcessId,Name|ConvertTo-Json -Compress")
    last: Exception | None = None
    for exe in ("powershell", "pwsh"):
        try:
            from ._winproc import proc_kwargs
            out = subprocess.run(
                [exe, "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=20, **proc_kwargs(),
            )
        except (OSError, subprocess.SubprocessError) as exc:      # noqa: PERF203
            last = exc
            continue
        if out.returncode != 0 or not (out.stdout or "").strip():
            last = Unavailable(f"{exe} 查询进程失败（rc={out.returncode}）")
            continue
        try:
            data = json.loads(out.stdout)
        except json.JSONDecodeError as exc:
            last = Unavailable(f"进程表不是合法 JSON：{exc}")
            continue
        if isinstance(data, dict):           # 单个进程时 ConvertTo-Json 不返回数组
            data = [data]
        procs = []
        for it in data or []:
            try:
                procs.append(Proc(pid=int(it.get("ProcessId") or 0),
                                  ppid=int(it.get("ParentProcessId") or 0),
                                  name=str(it.get("Name") or "")))
            except (TypeError, ValueError):
                continue
        if procs:
            return procs
        last = Unavailable("进程表为空（异常情况）")
    raise last or Unavailable("无法读取进程表")


def _posix_procs() -> list[Proc]:
    """Linux/macOS：/proc 优先；没有就退回 ``ps``。"""
    procs: list[Proc] = []
    proc_root = "/proc"
    if os.path.isdir(proc_root):
        try:
            names = os.listdir(proc_root)
        except OSError as exc:
            raise Unavailable(f"读不到 {proc_root}：{exc}") from exc
        for name in names:
            if not name.isdigit():
                continue
            try:
                with open(f"{proc_root}/{name}/stat", "rb") as fh:
                    text = fh.read().decode("utf-8", "replace")
            except OSError:
                continue
            # comm 在括号里，且可能含空格 / 右括号 —— 从右边找 ")" 再切字段。
            close = text.rfind(")")
            if close < 0:
                continue
            head = text[:close]
            comm = head[head.find("(") + 1:] if "(" in head else name
            fields = text[close + 1:].split()
            if len(fields) < 2:
                continue
            try:
                procs.append(Proc(pid=int(name), ppid=int(fields[1]), name=comm))
            except ValueError:
                continue
        return procs
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,comm="],
                             capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Unavailable(f"ps 失败：{exc}") from exc
    for line in (out.stdout or "").splitlines():
        parts = line.split(None, 2)
        if len(parts) < 3:
            continue
        try:
            procs.append(Proc(pid=int(parts[0]), ppid=int(parts[1]),
                              name=os.path.basename(parts[2].strip())))
        except ValueError:
            continue
    if not procs:
        raise Unavailable("ps 没有返回任何进程")
    return procs


# ── 匹配 ──────────────────────────────────────────────────────────
def _norm(name: str) -> str:
    n = str(name or "").strip().lower()
    return n[:-4] if n.endswith(".exe") else n


def _matches(name: str, patterns) -> str:
    n = _norm(name)
    for pat in patterns or ():
        p = _norm(pat)
        if not p:
            continue
        if fnmatch.fnmatchcase(n, p):
            return str(pat)
    return ""


# ── 对外 ──────────────────────────────────────────────────────────
def holders(names=None, *, procs: list[Proc] | None = None) -> list[Holder]:
    """列出**外部**持有者（排除本进程与它的子进程）。读不到进程表抛 Unavailable。"""
    pats = tuple(names) if names else DEFAULT_HOLDERS
    me = os.getpid()
    out: list[Holder] = []
    for p in (procs if procs is not None else list_processes()):
        if p.pid == me:
            continue
        if p.ppid == me:            # ★ 我们自己 spawn 的：绝不当"外部"
            continue
        pat = _matches(p.name, pats)
        if pat:
            out.append(Holder(pid=p.pid, ppid=p.ppid, name=p.name, pattern=pat))
    return sorted(out, key=lambda h: h.pid)


def check(names=None, *, procs: list[Proc] | None = None) -> dict:
    """给前置检查用的一次性结论。

    返回::

        {"state": "free"|"busy"|"unknown",
         "holders": [...], "reasons": [...], "code": "device-busy"|"device-owner-unknown"|""}

    ``unknown`` 绝不折叠成 ``free`` —— 调用方要把它当"不知道"，而不是"可以用"。
    """
    try:
        got = holders(names, procs=procs)
    except Unavailable as exc:
        return {"state": "unknown", "holders": [], "code": "device-owner-unknown",
                "reasons": [f"无法确认是否有别的程序占用硬件（{exc}）"]}
    if not got:
        return {"state": "free", "holders": [], "code": "", "reasons": []}
    return {
        "state": "busy",
        "code": "device-busy",
        "holders": [{"pid": h.pid, "ppid": h.ppid, "name": h.name} for h in got],
        "reasons": [f"另一个程序正在使用硬件：{h.describe()}" for h in got],
    }


def names_from_host(host) -> tuple:
    """从 ``elab.host.yaml: external_holders`` 取名单；缺省用保守默认。"""
    data = getattr(host, "data", None) or {}
    raw = data.get("external_holders") if isinstance(data, dict) else None
    if isinstance(raw, str):
        raw = [raw]
    if isinstance(raw, (list, tuple)) and raw:
        return tuple(str(x) for x in raw if str(x).strip())
    return DEFAULT_HOLDERS


__all__ = ["CACHE_TTL_S", "DEFAULT_HOLDERS", "Holder", "Proc", "Unavailable",
           "check", "clear_cache", "holders", "list_processes", "names_from_host"]
