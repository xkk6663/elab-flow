"""elab.serialtransport —— 传输抽象（串口 / 网络）。

为什么要有这一层
----------------
今天"开一条串口"这件事在三个地方各写一遍：``serialterm.resolve_target``、
``monitor.run()``、``serialmon.open_session``。它们的优先级曾经漂移过
（预览说 COM10、监视却开了 auto）—— 每多一处实现就多一处漂移机会。

本模块是**唯一的解析与开户入口**：

    resolve()  ：「发给谁」+「用什么线参数」+「为什么选它」（纯解析，不开关口）
    open()     ：按解析结果开 IO（串口现在可用；网络传输在 M4 落地）

分层纪律：本模块不认识 run / 事件 / 面板，只依赖 ``serialport`` 与 ``Config``。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from . import netio
from . import serialport as sp
from .config import Config

#: 传输种类。serial = 物理串口；rtt = 调试线读目标 RAM（C38）；其余走网络（M4）。
NET_KINDS = netio.NET_KINDS
KINDS = ("serial", "rtt", *NET_KINDS)


@dataclass(frozen=True)
class Target:
    """解析结果（``label`` 为空 = 没选出来，理由在 ``reason``，**不猜**）。"""

    kind: str
    label: str
    port_spec: str
    baud: int
    line: sp.LineConfig
    net: dict = field(default_factory=dict)
    reason: str = ""
    errors: tuple[str, ...] = ()
    # 串口枚举出的候选（面板要用；网络传输为空）
    ports: tuple = ()
    backend: str = ""
    #: RTT 会话参数（kind == "rtt" 时有效）：elf/symbol/addr/scan/channel/halt/
    #: ram_image/base。放独立字段而不是塞 ``net`` —— 内存通道不是网络地址，
    #: 混在一起会让 ``netio.normalize`` 去校验一堆无关字段。
    rtt: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "kind": self.kind, "label": self.label, "spec": self.port_spec,
            "baud": self.baud, "line": self.line.as_dict(),
            "line_text": self.line.text, "net": dict(self.net),
            "reason": self.reason, "backend": self.backend,
            "errors": list(self.errors),
            **({"rtt": dict(self.rtt)} if self.rtt else {}),
        }


def resolve(cfg: Config, project: str = "", *, port: str = "", baud: int = 0,
            transport: str = "", net: dict | None = None,
            line=None, rtt: dict | None = None) -> Target:
    """解析「发给谁」。优先级：显式参数 → 工程 ``serial.*`` → 宿主 ``serial.*`` → 默认。

    ★ 与旧 ``serialterm.resolve_target`` 的顺序**逐字一致**，只是把线参数与
      传输种类也纳入同一份解析 —— 否则"监视 7E1、闭环判定 8N1"会分叉。
    """
    proj = cfg.resolved_project(project) if project else {}
    ser = (proj.get("serial") or {}) if isinstance(proj, dict) else {}
    host_ser = (cfg.host or {}).get("serial") or {}

    spec = port or ser.get("port") or host_ser.get("default") or "auto"
    try:
        b = int(baud or ser.get("baud") or host_ser.get("baud") or 115200)
    except (TypeError, ValueError):
        b = 115200

    kind = str(transport or ser.get("transport") or host_ser.get("transport")
               or "serial").strip().lower()
    raw_line = line if line is not None else (ser.get("line") or host_ser.get("line"))
    line_cfg, line_errors = sp.line_config(raw_line)
    errors = list(line_errors)
    net_cfg = dict(net if net is not None else
                   (ser.get("net") or host_ser.get("net") or {}))

    if kind == "serial":
        ports, backend = sp.list_ports()
        chosen, why, _cands = sp.select_port(spec, ports)
        return Target(kind="serial", label=chosen, port_spec=spec, baud=b,
                      line=line_cfg, reason=why, errors=tuple(errors),
                      ports=tuple(ports), backend=backend)

    if kind == "rtt":
        # RTT 不是"选一个口"：没有 COM、没有波特率。label 只用来在面板/日志里
        # 指名道姓（通道号），真正参数在 ``rtt`` 里。是否连得上探针在 open()
        # 才判 —— 解析阶段不开硬件，与串口"解析不开关口"的纪律一致。
        opts = {k: v for k, v in (rtt or ser.get("rtt") or {}).items() if v != ""}
        opts["project"] = project or opts.get("project", "")
        ch = opts.get("channel", 0)
        try:
            ch_i = int(ch)
        except (TypeError, ValueError):
            errors.append(f"RTT 通道号不是整数：{ch!r}")
            ch_i = 0
        opts["channel"] = ch_i
        if not opts.get("project") and not opts.get("ram_image"):
            errors.append("RTT 传输需要 -p <工程>（取 ELF 与芯片 RAM）"
                          "，或 ram_image + base 做离线读取")
        return Target(kind="rtt", label=f"rtt:{ch_i}", port_spec=spec, baud=0,
                      line=line_cfg, rtt=opts, errors=tuple(errors),
                      reason="RTT 通道（调试探针读目标 RAM）", backend="rtt")

    if kind not in KINDS:
        errors.append(f"未知传输 {kind!r}（可选 {' / '.join(KINDS)}）")
        return Target(kind=kind, label="", port_spec=spec, baud=b,
                      line=line_cfg, net=net_cfg, errors=tuple(errors))

    # 网络传输（M4）：与串口同一份解析，默认只允许回环地址。
    net_norm, net_errors, _net_warns = netio.normalize(kind, net_cfg)
    errors.extend(net_errors)
    label = netio.label_of(net_norm)
    return Target(kind=kind, label=label, port_spec=spec, baud=b,
                  line=line_cfg, net=net_norm, reason="",
                  errors=tuple(errors), backend=f"net/{kind}")


def open(target: Target, *, for_write: bool = False, cfg: Config | None = None,
         log=print) -> "sp.SerialIO":
    """按解析结果开一个 IO。失败抛 ``OSError``（调用方如实上报）。"""
    if target.errors:
        raise OSError("传输配置不合法：" + "；".join(target.errors))
    if target.kind == "rtt":
        return open_rtt(target, cfg=cfg, log=log)                  # type: ignore[return-value]
    if target.kind != "serial":
        if not target.label:
            raise OSError(target.reason or "网络传输地址为空")
        return netio.open_net(target.net, label=target.label)      # type: ignore[return-value]
    if not target.label:
        raise OSError(target.reason or "端口名为空 —— 请先解析 serial.port")
    return sp.SerialIO(target.label, target.baud, for_write=for_write,
                       line=target.line)


# ══════════════════════════════════════════════════════════════════
# RTT 通道（C38）：定位控制块 → 读 RAM → 与 SerialIO 同形的 IO
# ══════════════════════════════════════════════════════════════════

def attach_rtt(cfg: Config | None, *, opts: dict, actor: str = "human",
               log=print) -> dict:
    """开内存通道并定位 RTT 控制块。返回 ``{mem, loc, sess, elf}``。

    **一处实现**：``elab rtt find/tail`` 与 ``transport=rtt`` 的监视都走这里，
    避免"命令行的 RTT 和面板的 RTT 定位出两个地址"这种分叉。

    ``sess`` 为 None = 离线镜像（``ram_image``），不需要探针。
    定位失败抛 :class:`rtt.RttError`（调用方决定怎么呈现）。
    """
    from . import rtt as rtt_mod
    from .debugsession import DebugSession
    from .plan import plan_for

    manual = dict(opts or {})
    project = str(manual.get("project") or "")
    plan = plan_for(cfg, project) if project else None
    elf = str(manual.get("elf") or "") or (plan.elf if plan else "")
    addr = manual.get("addr")
    if isinstance(addr, str):
        addr = int(addr, 0) if addr.strip() else None
    regions = manual.get("scan") or []
    if isinstance(regions, str):
        regions = [regions]
    regions = [rtt_mod.parse_region(x) if isinstance(x, str) else tuple(x)
               for x in regions]
    if not regions and plan is not None:
        regions = rtt_mod.default_ram_region(plan.chip)
    ram_image = str(manual.get("ram_image") or "")
    base = manual.get("base")
    if isinstance(base, str):
        base = int(base, 0) if base.strip() else None
    if not regions and ram_image and base is not None:
        regions = [(int(base), Path(ram_image).stat().st_size)]

    sess = None
    if ram_image:
        mem = rtt_mod.open_mem(ram_image=ram_image, base=base)
    else:
        if plan is None:
            raise rtt_mod.RttError(
                "rtt-no-project", "接探针需要工程（-p <工程>）",
                "或改用 ram_image + base 做离线分析")
        sess = DebugSession(plan, actor=actor, log=log)
        sess.open()
        mem = rtt_mod.GdbMem(sess, halt_mode=str(manual.get("halt") or "auto"),
                            log=log)
        # 调试会话 open 完是"停在入口"的：不放开就没有新日志产生。
        sess.control("continue")

    loc = rtt_mod.locate(mem, elf=elf or None, addr=addr,
                         regions=regions or None,
                         symbol=str(manual.get("symbol") or rtt_mod.DEFAULT_SYMBOL),
                         log=log)
    return {"mem": mem, "loc": loc, "sess": sess, "elf": elf,
            "regions": list(regions or [])}


def open_rtt(target: Target, *, cfg: Config | None = None, log=print):
    """``transport=rtt`` 的 IO 工厂：返回与 ``SerialIO`` 同形的 ``RttIO``。

    行切分/解码/波形/触发/录制**不在这里**（C38a）—— 那些由 ``serialmon``
    对任意 IO 一视同仁地做，所以 RTT 从第一天就带着全套分析能力。
    """
    from . import rtt as rtt_mod

    opts = dict(target.rtt or {})
    try:
        h = attach_rtt(cfg, opts=opts, log=log)
    except rtt_mod.RttError as exc:
        raise OSError(f"RTT 定位失败：{exc.message}" + (f"（{exc.hint}）" if exc.hint else ""))
    mem, loc, sess = h["mem"], h["loc"], h["sess"]
    channel = int(opts.get("channel") or 0)
    rescan = None
    if opts.get("rescan_on_stall"):
        regions = list(h["regions"])
        rescan = lambda: rtt_mod.locate(                     # noqa: E731
            mem, elf=h["elf"] or None, addr=None, regions=regions or None,
            symbol=str(opts.get("symbol") or rtt_mod.DEFAULT_SYMBOL), log=log)
    src = rtt_mod.Source(mem, loc, channel=channel, rescan=rescan, log=log)

    def _bye() -> None:
        if sess is not None:
            try:
                sess.close()
            except Exception:                                # noqa: BLE001
                pass

    io = rtt_mod.RttIO(src, label=target.label or f"rtt:{channel}",
                       poll_s=float(opts.get("poll_ms") or 20) / 1000.0,
                       on_close=_bye)
    io.loc = loc
    io.mem = mem
    io.needs_halt = bool((mem.describe() or {}).get("needs_halt"))
    log(f"[rtt] 控制块 @ {hex(loc.addr)}（{loc.strategy}），通道 {channel}，"
        f"缓冲 {src.reader.up.size} 字节")
    return io
