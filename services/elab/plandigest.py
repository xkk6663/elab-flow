"""计划参数摘要（plan digest）—— 把「这次要动的物理参数」压成一个短哈希。

为什么需要（``docs/design/技术方案_破坏性动作参数快照.md`` S1）：

* 面板上的确认是**布尔**的（``allowAgentWrite``），人点过一次「允许」，
  之后任何参数变化都还能继续跑 —— 换工程、换芯片、换端口、换镜像，
  确认的语义都会**静默扩大**。
* 但直接上拦截会误伤正常流程。所以先只做**可观测**：把参数算成一个
  短哈希打在预览里。人能看见「我同意的是哪一份参数」，日志里也能事后
  核对「当时跑的是不是这一份」。

★ 只算不拦（S1）。S2 的 ``confirm-stale`` 才比对哈希并拒绝，那是后续阶段。

摘要口径（只在**会动物理世界**的字段上取值，改文档/改注释不该变哈希）：

1. 目标：工程名、芯片 id、器件型号、适配包名@版本
2. 链路：探针名 + interface、串口名 + USB 身份（vid:pid/sn）、波特率
3. 动作：步骤串（顺序敏感）
4. 落盘：每个镜像的 名字/格式/地址/字节数/sha256
5. 收尾：烧后动作（run/reset/halt…）

刻意**排除**：工作目录绝对路径、时间戳、run_id、日志级别 —— 它们变化
频繁且与「动的硬件参数」无关，混进来会让哈希永远对不上。
"""

from __future__ import annotations

import hashlib
import os
from typing import Any

_CHUNK = 1 << 20


def file_sha256(path: str) -> str:
    """流式算文件的 sha256；文件不存在/读不了返回 ``""``（不抛，摘要不该拦流程）。"""
    try:
        h = hashlib.sha256()
        with open(path, "rb") as fp:
            for chunk in iter(lambda: fp.read(_CHUNK), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return ""


def _size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _serial_identity(port: str) -> str:
    """``vid:pid/sn`` 形式的串口身份；拿不到就空（**不编**）。"""
    if not port or port.lower() in ("auto", ""):
        return ""
    try:
        from . import serialport as serialport_mod

        ident = serialport_mod.usb_identity(port) or {}
    except Exception:  # noqa: BLE001 —— 摘要计算永远不许把预览搞崩
        return ""
    vid, pid = ident.get("vid"), ident.get("pid")
    if vid is None or pid is None:
        return ""
    sn = str(ident.get("sn") or "")
    return f"{int(vid):04x}:{int(pid):04x}" + (f"/{sn}" if sn else "")


def _images(plan: Any) -> list[str]:
    out: list[str] = []
    for img in getattr(plan, "flash_images", []) or []:
        if not isinstance(img, dict):
            continue
        path = str(img.get("path") or "")
        addr = img.get("address", "")
        fmt = str(img.get("format") or os.path.splitext(path)[1].lstrip("."))
        sha = file_sha256(path) if path else ""
        out.append(
            f"{os.path.basename(path) or '?'}|{fmt}|{addr}|{_size(path)}|"
            f"{(sha[:16] if sha else 'missing')}"
        )
    return out


def fields(plan: Any, steps=()) -> dict[str, str]:
    """摘出参与哈希的字段（扁平字符串，便于人读也便于比对差异）。"""
    chip = getattr(plan, "chip", {}) or {}
    proj = getattr(plan, "proj", {}) or {}
    host = getattr(plan, "host", None)

    chip_id = str(chip.get("id") or chip.get("name") or "")
    device = ""
    debug = chip.get("debug") or {}
    if isinstance(debug, dict):
        device = str(debug.get("device") or debug.get("target") or "")
    pack = chip.get("pack") or {}
    pack_ref = ""
    if isinstance(pack, dict):
        pack_ref = f"{pack.get('name', '')}@{pack.get('version', '')}".strip("@")

    probe_name = str(getattr(plan, "probe", "") or "")
    interface = ""
    if probe_name and host is not None and hasattr(host, "probe"):
        try:
            interface = str((host.probe(probe_name) or {}).get("interface") or "")
        except Exception:  # noqa: BLE001
            interface = ""

    serial_cfg = proj.get("serial") or {}
    port = str(serial_cfg.get("port") or "")
    baud = str(serial_cfg.get("baud") or "")

    return {
        "project": str(getattr(plan, "name", "") or ""),
        "chip": chip_id,
        "device": device,
        "pack": pack_ref,
        "probe": f"{probe_name}/{interface}" if probe_name else "",
        "port": port,
        "port_id": _serial_identity(port),
        "baud": baud,
        "steps": ",".join(str(s) for s in (steps or ())),
        "images": " ; ".join(_images(plan)),
        "finish": str((proj.get("flash") or {}).get("finish") or ""),
    }


def canonical(plan: Any, steps=()) -> list[str]:
    """规范化的 ``key=value`` 行（**顺序固定**，只取非空值）。

    非空值才进哈希：字段从「无」变成「有」是有意义的变化，但空白
    填充（``""`` vs 缺键）不该改变哈希。
    """
    return [f"{k}={v}" for k, v in fields(plan, steps).items() if str(v).strip()]


def digest(plan: Any, steps=()) -> dict[str, Any]:
    """``{plan_digest, fields, lines}`` —— 预览/事件/日志共用这一份。

    ``plan_digest`` 形如 ``sha256:1a2b3c…``（取 16 位十六进制，够防误撞）；
    完整 64 位留在 ``hash`` 里，供需要强比对的场合。
    """
    lines = canonical(plan, steps)
    full = hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()
    return {
        "plan_digest": f"sha256:{full[:16]}",
        "hash": full,
        "fields": fields(plan, steps),
        "lines": lines,
    }


def diff(a: dict[str, Any], b: dict[str, Any]) -> list[str]:
    """两份摘要的差异字段名（S2 的 ``stale_fields`` 直接用它）。"""
    fa, fb = a.get("fields") or {}, b.get("fields") or {}
    return sorted(k for k in set(fa) | set(fb) if str(fa.get(k, "")) != str(fb.get(k, "")))
