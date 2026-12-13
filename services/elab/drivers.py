"""elab.drivers —— USB 驱动三态：设备在不在、绑没绑对、是不是被换过驱动。

设计依据：`docs/reports/优化方案_lynx-imager_2026-12-11.md` P0-3。

为什么单独一层
--------------
嵌入式最经典的"代码没错、环境错"事故：

    Zadig 换过一次驱动 → Keil 能用，openocd 报 "no matching CMSIS-DAP device"
    CH340 没装驱动      → 串口列表里连口都不出现，用户以为板子坏了

我们原来的 `doctor` 只查"工具链在不在、口能不能开"，**报不出"设备在、但绑错驱动"**。

判据（照 Windows PnP 的公开语义，不猜）
---------------------------------------
    设备在      : Win32_PnPEntity 里 PNPDeviceID 以 ``USB\\VID_xxxx&PID_yyyy`` 开头
    绑对了      : ``Service`` 等于期望值，且 ``ConfigManagerErrorCode == 0``
    未安装      : ``ConfigManagerErrorCode == 28``（或 Service 为空）
    被换过驱动  : ``Service`` 是别的（Zadig 装的通常是 ``WinUSB``）

★ 判据是 **Service 名 + ConfigManagerErrorCode**，不是"设备在不在"。
  这一条是本模块存在的全部理由。

数据从哪来
----------
`drivers:` 写在**芯片适配包**里（`packs/**/pack.yaml`）：期望服务名、签名 inf 白名单、
sha256、离线包形态 —— 都是芯片知识，按 AGENTS.md §5 只能住数据层。
内核只认这份声明，不 import 包内文件、不为任何厂商开分支。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field

#: PnP 查询失败（不是 Windows / PowerShell 不可用 / 输出不是 JSON）。
UNAVAILABLE = "unknown"

#: ``Get-CimInstance Win32_PnPEntity`` 只取我们判得动的那几列。
_PNP_FIELDS = ("DeviceID", "Name", "Service", "ConfigManagerErrorCode", "Status", "Present")


class PnpUnavailable(Exception):
    """拿不到 PnP 设备表 —— 调用方必须报 unknown，不能当"设备不存在"。"""


@dataclass
class Spec:
    """一条驱动声明（来自 pack 的 ``drivers:`` 条目）。"""
    vid: int
    pid: int
    want_service: str = ""
    label: str = ""
    inf: str = ""                       # 相对 pack 目录的 inf 路径
    files: tuple = ()                   # 只允许被 pnputil 看到的签名文件白名单
    sha256: str = ""                    # inf 或整包的摘要（空 = 未声明）
    offline: dict = field(default_factory=dict)
    mode: str = ""                      # download / boot 等；只用于文案
    pack: str = ""                      # 来源包名（"st/stm32"）

    @property
    def pair(self) -> str:
        return f"{self.vid:04x}:{self.pid:04x}"

    def match_key(self) -> str:
        return f"usb\\vid_{self.vid:04x}&pid_{self.pid:04x}"


# ── 解析 ──────────────────────────────────────────────────────────
def parse_id(value) -> int | None:
    """``"1f3a"`` / ``"0x1F3A"`` / ``0x1f3a`` / ``"48927"`` → int；非法 → None。"""
    if value is None or value == "":
        return None
    if isinstance(value, int):
        return value if 0 <= value <= 0xFFFF else None
    s = str(value).strip().lower()
    try:
        n = int(s, 16) if (s.startswith("0x") or re.fullmatch(r"[0-9a-f]{1,4}", s)) else int(s)
    except ValueError:
        return None
    return n if 0 <= n <= 0xFFFF else None


def spec_from_dict(item: dict, *, pack: str = "", base_dir: str = "") -> Spec | None:
    match = item.get("match") if isinstance(item.get("match"), dict) else item
    vid = parse_id((match or {}).get("vid"))
    pid = parse_id((match or {}).get("pid"))
    if vid is None or pid is None:
        return None
    install = item.get("install") if isinstance(item.get("install"), dict) else {}
    files = install.get("files") or item.get("files") or ()
    if isinstance(files, str):
        files = (files,)
    inf = str(install.get("inf") or item.get("inf") or "")
    return Spec(
        vid=vid, pid=pid,
        want_service=str(item.get("want_service") or item.get("service") or ""),
        label=str(item.get("label") or f"USB {vid:04x}:{pid:04x}"),
        inf=inf, files=tuple(str(f) for f in files),
        sha256=str(install.get("sha256") or item.get("sha256") or ""),
        offline=dict(item.get("offline") or {}),
        mode=str((match or {}).get("mode") or ""),
        pack=pack,
    )


def specs_from_cfg(cfg) -> list[Spec]:
    """所有已发现适配包里的 ``drivers:`` 声明（扁平化）。"""
    out: list[Spec] = []
    try:
        packs = cfg.packs
    except Exception:                     # noqa: BLE001 —— 包坏了不该炸驱动体检
        return out
    for name, rec in sorted(packs.items()):
        try:
            man = rec.get("manifest") or {}
            drivers = man.get("drivers") or []
        except AttributeError:
            continue
        if not isinstance(drivers, list):
            continue
        for item in drivers:
            if not isinstance(item, dict):
                continue
            spec = spec_from_dict(item, pack=name, base_dir=str(rec.get("dir") or ""))
            if spec is not None:
                out.append(spec)
    return out


# ── PnP 设备表 ────────────────────────────────────────────────────
def pnp_table() -> list[dict]:
    """读当前 PnP 设备（只 Windows）。读不到抛 :class:`PnpUnavailable`。"""
    if not sys.platform.startswith("win"):
        raise PnpUnavailable("当前平台不是 Windows，驱动绑定判据不适用")
    script = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
              "$ErrorActionPreference='Stop';"
              "Get-CimInstance Win32_PnPEntity -Property DeviceID,Name,Service,"
              "ConfigManagerErrorCode,Status,Present"
              "|Where-Object {$_.DeviceID -like 'USB*'}"
              "|Select-Object DeviceID,Name,Service,ConfigManagerErrorCode,Status,Present"
              "|ConvertTo-Json -Compress")
    last: Exception | None = None
    for exe in ("powershell", "pwsh"):
        try:
            from ._winproc import proc_kwargs
            out = subprocess.run([exe, "-NoProfile", "-NonInteractive", "-Command", script],
                                 capture_output=True, text=True, encoding="utf-8",
                                 errors="replace", timeout=30, **proc_kwargs())
        except (OSError, subprocess.SubprocessError) as exc:
            last = exc
            continue
        if out.returncode != 0:
            last = PnpUnavailable(f"{exe} 查询 PnP 设备失败（rc={out.returncode}）")
            continue
        text = (out.stdout or "").strip()
        if not text:
            return []                      # 没有 USB 设备：合法结果，不是失败
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            last = PnpUnavailable(f"PnP 设备表不是合法 JSON：{exc}")
            continue
        if isinstance(data, dict):
            data = [data]
        return [d for d in data if isinstance(d, dict)]
    raise PnpUnavailable(str(last) if last else "无法读取 PnP 设备表")


# ── 判定 ──────────────────────────────────────────────────────────
_ERR_NOT_INSTALLED = 28          # CM_PROB_FAILED_INSTALL
_ERR_DISABLED = 22               # CM_PROB_DISABLED


def probe(spec: Spec, table: list[dict] | None = None) -> dict:
    """单条 spec 的三态判定。

    返回 ``{state, code, label, pair, devices:[...], hint, want_service}``；
    ``state ∈ {"ok","wrong-binding","missing","unknown"}``。

    - ``missing``       设备没出现（没插 / 没进下载模式 / 驱动未安装）
    - ``wrong-binding`` 设备在，但绑的是别的驱动（Zadig→WinUSB 最常见）
    - ``unknown``       查询失败 —— **绝不折叠成 missing**，否则会误导人去装驱动
    """
    base = {"label": spec.label, "pair": spec.pair, "want_service": spec.want_service,
            "pack": spec.pack, "devices": []}
    try:
        rows = pnp_table() if table is None else table
    except PnpUnavailable as exc:
        return {**base, "state": "unknown", "code": "drivers-unknown",
                "hint": f"无法读取 PnP 设备表（{exc}）"}

    key = spec.match_key()
    hits = [r for r in rows if str(r.get("DeviceID") or "").lower().startswith(key)]
    if not hits:
        return {**base, "state": "missing", "code": "driver-device-absent",
                "hint": ("没看到该设备：确认板子已插上、并进入下载模式；"
                         "若刚插上，稍等两秒再探")}

    verdicts = []
    for r in hits:
        service = str(r.get("Service") or "").strip()
        try:
            err = int(r.get("ConfigManagerErrorCode") or 0)
        except (TypeError, ValueError):
            err = 0
        dev = {"device_id": r.get("DeviceID"), "name": r.get("Name"),
               "service": service, "error_code": err,
               "status": r.get("Status"), "present": r.get("Present")}
        if err == _ERR_NOT_INSTALLED:
            dev.update(state="missing", why="设备在，但 Windows 报 28：没有可用驱动")
        elif err == _ERR_DISABLED:
            dev.update(state="wrong-binding", why="设备被禁用（错误码 22）")
        elif spec.want_service and service == spec.want_service:
            dev.update(state="ok", why=f"已绑定 {service}")
        elif spec.want_service and service.lower() == "winusb":
            dev.update(state="wrong-binding",
                       why="绑到了 WinUSB（通常是用 Zadig 换过驱动）")
        elif spec.want_service and not service:
            dev.update(state="wrong-binding", why="没有服务绑定（驱动未生效）")
        elif spec.want_service:
            dev.update(state="wrong-binding", why=f"绑到了 {service}，期望 {spec.want_service}")
        else:
            dev.update(state="ok" if err == 0 else "unknown",
                       why=f"服务 {service or '(空)'}，未声明期望值")
        verdicts.append(dev)

    states = {d["state"] for d in verdicts}
    state = ("ok" if states == {"ok"} else
             "missing" if states == {"missing"} else
             "wrong-binding" if "wrong-binding" in states else "unknown")
    hints = {
        "ok": f"{len(verdicts)} 个设备已绑定 {spec.want_service or '期望驱动'}",
        "missing": "设备在，但 Windows 没有可用驱动：用离线包安装，或运行 `elab driver install`",
        "wrong-binding": ("驱动被换掉了：`elab driver install` 装回签名驱动；"
                          "装完若仍绑 WinUSB，先在设备管理器卸载设备再重插"),
        "unknown": "状态不明确：请到设备管理器核对该设备状态",
    }
    return {**base, "state": state, "code": f"driver-{state}",
            "devices": verdicts, "hint": hints[state]}


def probe_all(cfg, table: list[dict] | None = None) -> list[dict]:
    specs = specs_from_cfg(cfg)
    if not specs:
        return []
    cached = table
    if cached is None:
        try:
            cached = pnp_table()
        except PnpUnavailable:
            cached = None                  # 让 probe 自己报 unknown（每条都带原因）
    return [probe(s, cached) for s in specs]


# ── 安装 ──────────────────────────────────────────────────────────
def install_argv(inf: str) -> list[str]:
    """装一条签名 inf 的 argv。**不加 shell，不拼引号**（避免路径含空格时被二次解析）。"""
    path = str(inf or "").strip()
    if not path:
        raise ValueError("缺少 inf 路径")
    return ["pnputil", "/add-driver", path, "/install"]


def explain_exit(code: int, *, kind: str = "") -> tuple[bool, str]:
    """pnputil / 安装脚本退出码 → (是否成功, 一句人话)。

    ★ ``3010`` 必须单独说"需要重启"：报"失败"会让人反复重装；
      ``1223`` 是用户点了取消 UAC，也不是失败。
    """
    return {
        0: (True, "驱动已加入 Windows 驱动库"),
        3010: (True, "驱动已加入，**需要重启 Windows 后生效**"),
        1223: (False, "用户取消了管理员授权（未做任何改动）"),
        5: (True, "驱动包已添加，正在重新检测下载口"),
        2: (False, "安装包签名未通过 Windows 验证，已中止"),
        3: (False, "已取消管理员授权"),
        7: (False, "驱动已加入驱动库，但没检测到设备：请插板并进入下载模式"),
        8: (False, "驱动已加入驱动库，但设备仍没绑上期望的服务：到设备管理器核对"),
    }.get(int(code), (False, f"驱动安装器返回 {code}，请查看安装日志"))


def files_to_stage(spec: Spec) -> tuple:
    """只允许这几个文件进 pnputil（白名单缺失时退回"只要 inf"）。"""
    if spec.files:
        return spec.files
    return (spec.inf,) if spec.inf else ()


__all__ = ["PnpUnavailable", "Spec", "UNAVAILABLE", "explain_exit", "files_to_stage",
           "install_argv", "parse_id", "pnp_table", "probe", "probe_all",
           "spec_from_dict", "specs_from_cfg"]
