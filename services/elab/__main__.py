"""elab —— elab-Flow 命令行入口（L3）。

用法
----
    elab list                        列出主机 / 芯片 / 项目
    elab doctor [-p NAME] [--deep]   环境体检 + 两源漂移校验
    elab build  -p NAME [--clean]    YAML 驱动的 configure + build + 统一产物
    elab flash  -p NAME              openocd 烧录
    elab debug  -p NAME [--run]      生成/运行 openocd + gdb

所有参数都来自 YAML（L0/L1/L4），CLI 里没有任何硬编码路径。
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import __version__
from .config import Config, ElabError, Host
from . import adapt as adapt_mod, builder, ci as ci_mod, doctor as doctor_mod, flash as flash_mod
from . import market as market_mod
from . import monitor as monitor_mod
from . import pkg as pkg_mod
from . import packimport as packimport_mod
from . import lock as lock_mod
from . import hardware_lease as lease_mod
from . import provider as provider_mod
from . import run as run_mod
from . import serialconsole as serialconsole_mod
from . import serialport as serialport_mod
from . import serialterm as serialterm_mod
from . import serialtransport as serialtransport_mod
from . import ymodem as ymodem_mod
from . import setup as setup_mod
from . import skillgen
from .plan import plan_for


def _add_common(p):
    # ★ default=SUPPRESS（盘点 #6）：子命令未显式给 --root 时**不写 namespace**，
    #   保留全局 `elab --root X list` 里解析到的值 —— 否则子命令参数的默认
    #   None 会把全局值覆盖掉。没给时属性不存在，`_cfg` 的 getattr 兜底为 None。
    p.add_argument("--root", default=argparse.SUPPRESS,
                   help="覆盖 ELAB_ROOT（默认本文件所在目录）；写在子命令前后均可")
    p.add_argument("--json", action="store_true", help="机器可读输出")


def silent(args):
    """``--json`` 时不向 stdout 打人类日志（避免污染 JSON）。"""
    return (lambda *a, **k: None) if getattr(args, "json", False) else print


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="elab",
        description="elab-Flow：一套工具链 + 一套流程，驱动不同芯片的编译/烧录/调试闭环",
    )
    ap.add_argument("--version", action="version", version=f"elab {__version__}")
    # ★ --root 提到全局（盘点 #6）：用户直觉是 `elab --root X list`，
    #   早先只挂在子命令级，这个写法会报
    #   "invalid choice: 'X'（choose from 'list', ...）" —— 完全对不上、纯误导。
    #   子命令级仍保留（SUPPRESS 默认），两种位置都合法，子命令显式给时优先。
    ap.add_argument("--root", help="覆盖 ELAB_ROOT（默认本文件所在目录）；写在子命令前后均可")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("list", help="列出主机 / 芯片 / 项目")
    _add_common(p)

    p = sub.add_parser("doctor", help="环境体检 + 两源漂移校验")
    _add_common(p)
    p.add_argument("-p", "--project", help="只检查某个项目")
    p.add_argument("--deep", action="store_true", help="真跑 configure 取实际编译命令作证据")
    p.add_argument("--strict-lock", action="store_true", dest="strict_lock",
                   help="elab.lock.yaml 版本漂移升级为失败（默认只 warn）")

    p = sub.add_parser("driver", help="USB 驱动三态（probe / install / offline）")
    _add_common(p)
    p.add_argument("action", nargs="?", default="probe",
                   choices=("probe", "install", "offline"),
                   help="probe=只看（默认）；install=装签名 inf；offline=从离线包装")
    p.add_argument("--pair", help="只处理某一条，形如 1f3a:efe8")
    p.add_argument("--pack", help="只处理某个适配包声明的驱动")
    p.add_argument("--path", help="offline 用：驱动的离线包（zip 或目录）")
    p.add_argument("--yes", action="store_true",
                   help="install 必须显式确认（会改 Windows 驱动库，需要管理员）")
    p.add_argument("--dry-run", action="store_true", help="只打印将执行的 argv")

    p = sub.add_parser("setup",
                       help="装完芯片包后的环境自检：缺什么、下一步装什么（只读）")
    _add_common(p)
    p.add_argument("-p", "--project", help="同时检查该工程所需的串口 / 探针")
    p.add_argument("--pack", help="适配包名（默认当前启用的包）")

    p = sub.add_parser("build", help="构建项目")
    _add_common(p)
    p.add_argument("-p", "--project", help="项目名")
    p.add_argument("--all", action="store_true", help="构建全部项目")
    p.add_argument("--clean", action="store_true", help="先清空工作目录")
    p.add_argument("-j", "--jobs", type=int, help="并行任务数")
    p.add_argument("-v", "--verbose", action="store_true", help="透传子进程输出")
    p.add_argument("--dry-run", action="store_true", help="只打印计划，不执行")
    p.add_argument("--no-guard", action="store_true", help="跳过零改动快照比对")

    p = sub.add_parser("flash", help="openocd 烧录")
    _add_common(p)
    p.add_argument("-p", "--project", required=True, help="项目名")
    p.add_argument("--dry-run", action="store_true", help="只打印命令")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--reflash-boot", action="store_true",
                   help="★ C2/C3：忽略 boot 烧录台账，强制随本次烧录重烧 boot")

    p = sub.add_parser("debug", help="openocd + gdb 调试")
    _add_common(p)
    p.add_argument("-p", "--project", required=True, help="项目名")
    p.add_argument("--run", action="store_true", help="起 openocd + 交互式 gdb")
    p.add_argument("--verify", action="store_true",
                   help="非交互自检：断到 main 后打印证据并退出")

    p = sub.add_parser("loop", help="一键闭环：doctor → build → flash → debug → monitor")
    _add_common(p)
    p.add_argument("-p", "--project", required=True, help="项目名")
    p.add_argument("--clean", action="store_true", help="先清空工作目录")
    p.add_argument("--no-flash", action="store_true", help="跳过 flash 烧录（无探针环境）")
    p.add_argument("--no-debug", action="store_true", help="跳过 debug 自检")
    p.add_argument("--no-monitor", action="store_true", help="跳过串口闭环判据")
    p.add_argument("--dry-run", action="store_true",
                   help="只读预览本轮将执行的命令与效果（什么都不执行）。"
                        "想\"只跑 doctor+build 不烧录\"请用 --no-flash --no-debug --no-monitor")
    p.add_argument("-v", "--verbose", action="store_true")

    p = sub.add_parser("monitor",
                       help="串口闭环判据：读串口 → 判 ok / failed / inconclusive")
    _add_common(p)
    p.add_argument("-p", "--project", required=True, help="项目名")
    p.add_argument("--port", help="覆盖 serial.port（默认取 projects/*.yaml 的 auto）")
    p.add_argument("--line", help="覆盖线参数（如 8N1 / 7E1 / 5N1.5；默认取工程/宿主）")
    p.add_argument("--seconds", type=float, default=0.0,
                   help="观察窗口秒数（默认取 close_on.within_s）")
    p.add_argument("-q", "--quiet", action="store_true", help="不回显收到的每一行")
    p.add_argument("--reset-port", action="store_true",
                   help="先尝试软复位该 USB 设备（等价拔插一次 DAP-Link，通常需管理员权限）")
    p.add_argument("--caps", action="store_true", help="只打印串口后端能力并退出")

    p = sub.add_parser("serial",
                       help="手写通道：往串口写一条、收一小段回显（M3-b）")
    _add_common(p)
    p.add_argument("-p", "--project", required=True, help="项目名（决定默认端口/波特率）")
    p.add_argument("--data", required=True,
                   help="要发送的内容（默认按 UTF-8 文本发，见 --hex）")
    p.add_argument("--port", help="覆盖 serial.port（默认取 projects/*.yaml）")
    p.add_argument("--baud", type=int, help="覆盖 serial.baud")
    p.add_argument("--line", help="覆盖线参数（如 8N1 / 7E1 / 5N1.5；默认取工程/宿主）")
    p.add_argument("--read-ms", type=int, default=serialterm_mod.DEFAULT_READ_MS,
                   help=f"写完之后收多久回显（默认 {serialterm_mod.DEFAULT_READ_MS}ms）")
    p.add_argument("--no-newline", action="store_true",
                   help="不自动附加 CRLF（默认附加）")
    p.add_argument("--hex", action="store_true",
                   help="按十六进制解析 --data（如 '01 A0 FF'）；此时不附加 CRLF")

    p = sub.add_parser("rtt",
                       help="SEGGER RTT 实时日志通道（走调试线，不占串口）")
    _add_common(p)
    rs = p.add_subparsers(dest="rtt_cmd", required=True, metavar="<find|tail|send>")

    def _rtt_common(sp):
        _add_common(sp)
        sp.add_argument("-p", "--project", default="",
                        help="工程名（取它的 ELF 与芯片 RAM；不接探针时可省）")
        sp.add_argument("--elf", default="", help="ELF 路径（默认取工程 artifacts.elf）")
        sp.add_argument("--symbol", default="_SEGGER_RTT", help="控制块符号名")
        sp.add_argument("--addr", default="", help="控制块地址（hex）；跳过符号与扫描")
        sp.add_argument("--scan", action="append", default=[], metavar="BASE:LEN",
                        help="扫描区域（可多次）；默认取芯片 RAM")
        sp.add_argument("--channel", type=int, default=0,
                        help="通道号（tail 读 up / send 写 down，默认 0）")
        sp.add_argument("--halt", default="auto", choices=("auto", "running", "halt"),
                        help="停核策略：auto 先试运行态读、被拒则停核轮询（默认）")
        sp.add_argument("--attach", action="store_true",
                        help="不复位目标，直接连到正在运行的固件（tail/send 默认如此）")
        sp.add_argument("--reset", action="store_true",
                        help="强制先复位再读（仅 find 默认；tail/send 一般不需要）")
        sp.add_argument("--ram-image", default="",
                        help="离线 RAM 镜像（配 --base，无需探针）")
        sp.add_argument("--base", default="", help="--ram-image 的加载地址，如 0x20000000")

    rf = rs.add_parser("find", help="定位控制块并列出通道")
    _rtt_common(rf)

    rt = rs.add_parser("tail", help="流式读取通道数据（不解析，字节原样输出）")
    _rtt_common(rt)
    rt.add_argument("--duration", type=float, default=0.0, help="秒；0=直到 Ctrl-C")
    rt.add_argument("--max-bytes", type=int, default=0, help="读够这么多字节就停（0=不限）")
    rt.add_argument("--poll-ms", type=int, default=20, help="轮询间隔毫秒（默认 20）")
    rt.add_argument("--rescan-on-stall", action="store_true",
                    help="连续无数据时重找控制块（boot→app 双块场景，C38e）")
    rt.add_argument("--record", default="", help="把原始字节追加写入文件")
    rt.add_argument("--hex", action="store_true", help="按十六进制输出")

    rsend = rs.add_parser("send",
                          help="往下行通道发一行命令（不需 IDE / 不占串口）")
    _rtt_common(rsend)
    rsend.add_argument("text", help="命令文本（含空格请整体加引号）")
    rsend.add_argument("--eol", default="lf", choices=("lf", "crlf", "none"),
                       help="行尾（默认 lf；部分固件只认 \\r\\n）")
    rsend.add_argument("--wait", type=float, default=1.0,
                       help="发完回读上行通道的秒数（0=不等回显，默认 1.0）")

    rcs = rs.add_parser("clocksync",
                        help="主机↔固件时钟对齐（min-RTT 中点配对，B6）")
    _rtt_common(rcs)
    rcs.add_argument("--samples", type=int, default=8,
                     help="往返配对次数（默认 8；滑窗 32 内取 RTT 最短）")
    rcs.add_argument("--wait", type=float, default=1.0,
                     help="单次等回包的秒数（默认 1.0）")
    rcs.add_argument("--command", default="info",
                     help="固件命令（响应须含 up_ms=...；默认 info）")

    p = sub.add_parser("xfer",
                       help="串口文件传输：XMODEM / XMODEM-1K / YMODEM（引导态升级）")
    _add_common(p)
    xf = p.add_subparsers(dest="xfer_cmd", required=True, metavar="<send|recv>")

    xs = xf.add_parser("send", help="把本地文件发给目标（目标侧需已在接收态）")
    _add_common(xs)
    xs.add_argument("-p", "--project", required=True, help="项目名（决定默认端口/波特率）")
    xs.add_argument("--file", action="append", required=True,
                    help="要发送的文件（可重复；XMODEM 只支持一个）")
    xs.add_argument("--proto", default="ymodem",
                    choices=list(ymodem_mod.PROTOCOLS),
                    help="协议（默认 ymodem；xmodem 走 checksum 兼容路径）")
    xs.add_argument("--port", help="覆盖 serial.port")
    xs.add_argument("--baud", type=int, help="覆盖 serial.baud")
    xs.add_argument("--line", help="覆盖线参数（如 8N1）")
    xs.add_argument("--timeout", type=float, default=ymodem_mod.DEFAULT_TIMEOUT_S,
                    help=f"单次等待上限秒（默认 {ymodem_mod.DEFAULT_TIMEOUT_S:g}）")
    xs.add_argument("--retries", type=int, default=ymodem_mod.DEFAULT_RETRIES,
                    help=f"单包重发上限（默认 {ymodem_mod.DEFAULT_RETRIES}）")
    xs.add_argument("--echo", action="store_true",
                    help="把对端在握手阶段发的非协议字节原样打到 stderr"
                         "（排查“等不到 'C'”时看设备到底说了什么）")

    xr = xf.add_parser("recv", help="从目标接收文件到本地目录")
    _add_common(xr)
    xr.add_argument("-p", "--project", required=True)
    xr.add_argument("--dir", required=True, help="落盘目录")
    xr.add_argument("--proto", default="ymodem", choices=list(ymodem_mod.PROTOCOLS))
    xr.add_argument("--name", default="", help="XMODEM 的落盘名（YMODEM 从报文取）")
    xr.add_argument("--overwrite", action="store_true", help="允许覆盖已存在文件")
    xr.add_argument("--max-bytes", type=int, default=64 * 1024 * 1024,
                    help="单文件大小硬上限（默认 64MB）")
    xr.add_argument("--port", help="覆盖 serial.port")
    xr.add_argument("--baud", type=int, help="覆盖 serial.baud")
    xr.add_argument("--line", help="覆盖线参数（如 8N1）")
    xr.add_argument("--timeout", type=float, default=ymodem_mod.DEFAULT_TIMEOUT_S)
    xr.add_argument("--retries", type=int, default=ymodem_mod.DEFAULT_RETRIES)

    p = sub.add_parser("ci", help="按 ci/matrix.yaml 跑 CI 矩阵")
    _add_common(p)
    p.add_argument("--onhw", action="store_true", help="连上板门禁一起跑（需探针）")
    p.add_argument("--job", help="只跑某个 job")
    p.add_argument("-p", "--project", help="只跑某个项目")
    p.add_argument("--clean", action="store_true", help="先清空工作目录")
    p.add_argument("-v", "--verbose", action="store_true")

    p = sub.add_parser("run",
                       help="事件驱动运行：跑一串步骤并可选地发射 cockpit 事件流")
    _add_common(p)
    p.add_argument("-p", "--project", required=True, help="项目名")
    p.add_argument("--steps", help=f"逗号分隔，默认 {','.join(run_mod.DEFAULT_STEPS)}"
                                   f"（可选：{','.join(run_mod.ALL_STEPS)}）")
    p.add_argument("--emit-events", action="store_true",
                   help="把事件写成只追加 JSONL（驾驶舱跟读它；见 docs/ICD_cockpit_events.md）")
    p.add_argument("--events-dir", help="覆盖运行产物目录（默认 .work/.cockpit/runs）")
    p.add_argument("--run-id", help="指定 run id（默认自动分配 r-<8hex>）")
    p.add_argument("--actor", choices=["agent", "human"], default="agent",
                   help="这条时间线上是谁在操作（契约要求每条事件都在位）")
    p.add_argument("--clean", action="store_true", help="build 前清空工作目录")
    p.add_argument("-j", "--jobs", type=int, help="并行任务数")
    p.add_argument("-v", "--verbose", action="store_true", help="透传子进程输出")
    p.add_argument("-q", "--quiet", action="store_true", help="不回显逐行输出")
    p.add_argument("--keep-going", action="store_true",
                   help="失败也继续跑后续步骤（默认失败即停）")
    p.add_argument("--dry-run", action="store_true", dest="dry_run",
                   help="只读预览：打印每步将执行的命令/效果，**不执行任何东西**")

    p = sub.add_parser("runs", help="运行产物管理（清理历史 run；盘点 #11）")
    _add_common(p)
    runs_sub = p.add_subparsers(dest="runs_cmd", required=True)
    rp = runs_sub.add_parser("prune", help="清理历史 run（keep + days 双闸，running 永不删）")
    rp.add_argument("--keep", type=int, default=50,
                    help="按时间倒序至少保留最近 N 条（默认 50）")
    rp.add_argument("--days", type=float, default=30.0,
                    help="删除 N 天前的（默认 30；0 = 关闭时间闸）")
    rp.add_argument("--dry-run", action="store_true",
                    help="只列出将删除的与可释放空间，不落手")

    p = sub.add_parser("skill", help="由 chips/*.yaml 生成平台级 AI skill（按平台聚合，芯片为条目）")
    _add_common(p)
    p.add_argument("-p", "--project", help="按项目推导芯片")
    p.add_argument("--chip", help="按 vendor/id 指定芯片")
    p.add_argument("--all", action="store_true", help="为所有芯片生成")
    p.add_argument("--adapt", action="store_true",
                   help="生成工程适配专用 skill（skills/elab-adapt/SKILL.md；与平台 skill 无关）")

    p = sub.add_parser("pkg",
                       help="芯片适配包：社区市场搜索 / 安装 / 卸载 / 校验（一切芯片差异皆包）")
    pkg_sub = p.add_subparsers(dest="pkg_cmd", required=True)

    def _pkg_sub(name, help_):
        sp = pkg_sub.add_parser(name, help=help_)
        _add_common(sp)
        return sp

    sp = _pkg_sub("search", "搜索市场索引（可叠加关键词）")
    sp.add_argument("query", nargs="?", default="", help="关键词（名称/厂商/平台/芯片）")

    sp = _pkg_sub("install", "安装适配包（市场名 / 本地目录 / git / 压缩包）")
    sp.add_argument("source", nargs="?",
                    help="包名（如 st/stm32），或本地目录 / git URL / 压缩包 URL")
    sp.add_argument("--from", dest="from_path", help="本地包目录")
    sp.add_argument("--git", help="git 仓库 URL")
    sp.add_argument("--ref", help="git 分支 / tag")
    sp.add_argument("--subdir", default="", help="git 仓库内的包子目录")
    sp.add_argument("--archive", help="zip / tar.gz 压缩包 URL")
    sp.add_argument("--sha256", help="期望的整包内容哈希（强校验）")
    sp.add_argument("--force", action="store_true", help="覆盖已安装的同名包")
    sp.add_argument("--no-skill", action="store_true", help="安装后不自动重生成平台 skill")
    sp.add_argument("--status", choices=["official", "community"],
                    help="安装状态标记（市场条目有值时以市场为准）")

    sp = _pkg_sub("bootstrap", "安装 packs/official 下的全部官方包（离线）")
    sp.add_argument("--from", dest="from_path", help="官方包源目录（默认 packs/official）")
    sp.add_argument("--force", action="store_true", help="覆盖已安装的同名包")
    sp.add_argument("--no-skill", action="store_true", help="安装后不自动重生成平台 skill")

    sp = _pkg_sub("list", "列出已安装适配包与芯片")
    sp = _pkg_sub("activate", "启用某套已装适配包（一次只启用一套，其余保留在本地）")
    sp.add_argument("name", help="包名（如 st/stm32）")
    sp.add_argument("--no-skill", action="store_true", help="启用后不自动重生成平台 skill")
    sp = _pkg_sub("remove", "卸载适配包（只删安装目录）")
    sp.add_argument("name", help="包名（如 st/stm32）")
    sp.add_argument("--force", action="store_true", help="跳过目录范围保护（谨慎）")

    sp = _pkg_sub("update", "按市场索引更新（缺省更新全部已装包）")
    sp.add_argument("name", nargs="?", help="包名；缺省 = 全部")
    sp.add_argument("--force", action="store_true", help="同版本也重装")
    sp.add_argument("--no-skill", action="store_true", help="更新后不自动重生成平台 skill")

    sp = _pkg_sub("verify", "校验已装包的结构/安全/内容哈希")
    sp.add_argument("name", nargs="?", help="包名；缺省 = 全部")

    sp = _pkg_sub("index", "生成或校验市场索引（官方包自吃狗粮 / 社区市场自动维护）")
    sp.add_argument("--from", dest="from_path",
                    help="包源目录（默认 packs/official）")
    sp.add_argument("--out", help="索引输出路径（默认 market/index.json）")
    sp.add_argument("--base", help="source 相对路径基准（默认索引文件所在目录）")
    sp.add_argument("--check", action="store_true", help="只校验索引与包内容是否漂移")
    sp.add_argument("--remote", action="store_true",
                    help="从 GitHub 自动发现社区包并生成索引（打 topic 即上架，无人工审核）")
    sp.add_argument("--token", help="GitHub token（默认读 GITHUB_TOKEN / GH_TOKEN）")
    sp.add_argument("--topic", default="elab-pack",
                    help="GitHub topic 标记（默认 elab-pack）")
    sp.add_argument("--limit", type=int, default=100,
                    help="每条查询最多取多少个仓库（默认 100）")
    sp.add_argument("--block", help="封禁清单 JSON（市场仓 blocklist.json，紧急下架用）")
    sp.add_argument("--report", help="把发现/拒绝报告写到该路径")

    sp = _pkg_sub("import-cmsis",
                  "从厂商 CMSIS-Pack（.pack / PDSC）生成芯片 YAML 草稿（只写事实，TODO 留给人）")
    sp.add_argument("source", nargs="?",
                    help=".pack / .zip / .pdsc / 已解压目录（.pack 只读 PDSC 成员，不解压）")
    sp.add_argument("--out", help="输出包目录（默认 packs/installed/<vendor>/<platform>）")
    sp.add_argument("--vendor", help="覆盖 PDSC 里的 vendor")
    sp.add_argument("--platform", help="覆盖推导出的 platform（默认取 family 前缀）")
    sp.add_argument("--match", default="", help="只生成名字包含该串的设备")
    sp.add_argument("--max", type=int, default=0,
                    help="最多生成 N 个设备（0 = 不限）")
    sp.add_argument("--dry-run", action="store_true", help="只出报告，不写盘")
    sp.add_argument("--check", help="检查已有包目录的生成器版本是否过期（不解析 pack）")

    p = sub.add_parser("provider",
                       help="工具链 provider：列表 / 搜索 / 安装 / 卸载（声明式数据包）")
    prov_sub = p.add_subparsers(dest="provider_cmd", required=True)

    def _prov_sub(name, help_):
        sp = prov_sub.add_parser(name, help=help_)
        _add_common(sp)
        return sp

    sp = _prov_sub("list", "列出已安装 provider 与发现根")
    sp = _prov_sub("search", "搜索市场中的 provider")
    sp.add_argument("query", nargs="?", default="", help="关键词")
    sp = _prov_sub("install", "安装 provider（市场名 / 本地目录 / git）")
    sp.add_argument("name", nargs="?", default="", help="provider 名（如 espressif/idf）")
    sp.add_argument("--from", dest="from_path", help="本地 provider 目录")
    sp.add_argument("--git", help="git 仓库 URL")
    sp.add_argument("--ref", help="git 分支 / tag")
    sp.add_argument("--sha256", help="期望的内容哈希（强校验）")
    sp.add_argument("--force", action="store_true", help="覆盖已安装的同名 provider")
    sp = _prov_sub("remove", "卸载 provider（只删安装目录）")
    sp.add_argument("name", help="provider 名")
    sp.add_argument("--force", action="store_true", help="跳过目录范围保护（谨慎）")

    p = sub.add_parser("lock", help="按当前安装回填 / 校验 elab.lock.yaml")
    _add_common(p)
    p.add_argument("--check", action="store_true", help="只校验漂移（不写文件）")
    p.add_argument("--strict", action="store_true", help="漂移时退出码 1")

    p = sub.add_parser("adapt",
                       help="一键适配图形配置器导出的工程（确定性探测 → 生成 projects/*.yaml）")
    _add_common(p)
    p.add_argument("path", nargs="?", default=".",
                   help="要适配的工程目录（须含 CMakeLists.txt）")
    p.add_argument("-n", "--name", help="项目名（默认由目录名推导）")
    p.add_argument("--probe", action="store_true", help="只探测并打印结论（默认行为）")
    p.add_argument("--write", action="store_true", help="生成 projects/<name>.yaml")
    p.add_argument("--check", action="store_true",
                   help="幂等校验：已适配且与重新探测一致 → no-op（CI 守卫用）")
    p.add_argument("--verify", action="store_true",
                   help="适配后跑三绿灯：doctor --deep + build + guard.untouched")
    p.add_argument("--force", action="store_true",
                   help="存在未决项 / 人工改动时仍写入（覆盖前自动 .bak）")
    p.add_argument("--clean", action="store_true", help="--verify 时先清空工作目录")
    p.add_argument("--no-provider", action="store_true",
                   help="ESP-IDF 工程不写 provider 绑定，改生成内联 tools 兜底")
    p.add_argument("-v", "--verbose", action="store_true", help="--verify 时透传子进程输出")

    return ap


def _cfg(args) -> Config:
    return Config(getattr(args, "root", None))


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    try:
        return _dispatch(args)
    except ElabError as exc:
        print(f"[elab] 错误：{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        # Ctrl-C 不是故障：不吐栈、退出码 130（与 shell 惯例一致）
        print("[elab] 已中断", file=sys.stderr)
        return 130
    except Exception as exc:                           # noqa: BLE001
        # ★ 兜底（盘点 #8）：绝大部分路径都已规规矩矩转成 ElabError（文案带原因
        #   和对策），但只要有一个 KeyError/OSError 漏出去，用户就会看到一整屏
        #   traceback —— 对"收尾阶段"的产品观感是灾难级的。这里接住并说人话；
        #   ELAB_TRACE=1 放行原始栈（反馈问题时让用户带上）。
        if os.environ.get("ELAB_TRACE"):
            raise
        print(f"[elab] 内部错误：{type(exc).__name__}: {exc}", file=sys.stderr)
        print("[elab] 这不该发生 —— 请反馈；设 ELAB_TRACE=1 重跑可看完整栈",
              file=sys.stderr)
        return 1


def _dispatch(args) -> int:
    cfg = _cfg(args)

    if args.cmd == "list":
        return cmd_list(cfg, args)
    if args.cmd == "doctor":
        return cmd_doctor(cfg, args)
    if args.cmd == "driver":
        return cmd_driver(cfg, args)
    if args.cmd == "setup":
        return cmd_setup(cfg, args)
    if args.cmd == "build":
        return cmd_build(cfg, args)
    if args.cmd == "flash":
        return cmd_flash(cfg, args)
    if args.cmd == "debug":
        return cmd_debug(cfg, args)
    if args.cmd == "loop":
        return cmd_loop(cfg, args)
    if args.cmd == "ci":
        return cmd_ci(cfg, args)
    if args.cmd == "run":
        return cmd_run(cfg, args)
    if args.cmd == "pkg":
        return cmd_pkg(cfg, args)
    if args.cmd == "provider":
        return cmd_provider(cfg, args)
    if args.cmd == "lock":
        return cmd_lock(cfg, args)
    if args.cmd == "skill":
        return cmd_skill(cfg, args)
    if args.cmd == "adapt":
        return cmd_adapt(cfg, args)
    if args.cmd == "monitor":
        return cmd_monitor(cfg, args)
    if args.cmd == "serial":
        return cmd_serial(cfg, args)
    if args.cmd == "rtt":
        return cmd_rtt(cfg, args)
    if args.cmd == "xfer":
        return cmd_xfer(cfg, args)
    if args.cmd == "runs":
        return cmd_runs(cfg, args)
    return 2


# ── list ──────────────────────────────────────────────────────────
def cmd_list(cfg: Config, args) -> int:
    host = Host(cfg)
    data = {
        "elab_root": str(cfg.root).replace("\\", "/"),
        "host_yaml": cfg.host_path.as_posix(),
        "os": host.os,
        "toolchains": [k for k in (cfg.host.get("toolchains") or {})],
        "arm_gcc_root": host.gcc_root,
        "arm_gcc_version": host.gcc.get("version"),
        "ninja": host.ninja,
        "openocd": host.openocd,
        "chips": [
            {"ref": f"{c.get('vendor')}/{c.get('id')}", "cpu": (c.get("core") or {}).get("cpu"),
             "fpu": (c.get("core") or {}).get("fpu"), "part": c.get("part")}
            for c in _uniq_chips(cfg)
        ],
        "projects": [
            {"name": p.get("name"), "chip": p.get("chip"), "archetype": p.get("archetype"),
             "root": p.get("root")}
            for p in cfg.projects.values()
        ],
        "pack_roots": [str(x).replace("\\", "/") for x in cfg.pack_roots],
        "packs": [
            {"name": r["name"], "version": (r.get("manifest") or {}).get("version"),
             "dir": r["dir"], "installed": r["installed"], "chips": r["chips"]}
            for r in cfg.packs.values()
        ],
    }
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    print(f"elab            {data['elab_root']}")
    print(f"host.yaml       {data['host_yaml']}  (os={host.os})")
    print(f"toolchain       {host.gcc_root}  {host.gcc.get('version')}")
    print(f"ninja           {host.ninja}")
    print(f"openocd         {host.openocd}")
    print()
    print("packs:")
    if data["packs"]:
        for p in data["packs"]:
            print(f"  {p['name']:<20} v{p['version']:<8} "
                  f"{'installed' if p['installed'] else 'source':<10} {p['dir']}")
    else:
        print("  （无 —— 通用骨架不内置任何芯片；用 `elab pkg bootstrap` 装官方包，"
              "或 `elab pkg search` 浏览社区市场）")
    print("chips:")
    for c in data["chips"]:
        print(f"  {c['ref']:<26} cpu={c['cpu']:<12} fpu={c['fpu']:<6} {c['part']}")
    print("projects:")
    for p in data["projects"]:
        print(f"  {p['name']:<14} {p['archetype']}-class  chip={p['chip']:<24} {p['root']}")
    return 0


def _uniq_chips(cfg: Config):
    seen, out = set(), []
    for chip in cfg.chips.values():
        key = id(chip)
        if key in seen:
            continue
        seen.add(key)
        out.append(chip)
    return out


# ── doctor ────────────────────────────────────────────────────────
def cmd_doctor(cfg: Config, args) -> int:
    rep = doctor_mod.run(cfg, only=args.project, deep=args.deep,
                         strict_lock=getattr(args, "strict_lock", False))
    if args.json:
        print(json.dumps(
            {"passed": rep.passed,
             "items": [{"level": l, "code": c, "msg": m} for l, c, m in rep.items]},
            ensure_ascii=False, indent=2))
    else:
        print(f"[elab] doctor @ {cfg.root}")
        print(rep.render())
        print()
        if rep.passed:
            extra = f"，{len(rep.warns)} 条告警" if rep.warns else ""
            print(f"[elab] ✓ 体检通过{extra}")
        else:
            print(f"[elab] ✗ {len(rep.errors)} 项失败, {len(rep.warns)} 项告警")
    return 0 if rep.passed else 1


# ── driver（USB 驱动三态，P0-3）────────────────────────────────────
def cmd_driver(cfg: Config, args) -> int:
    """probe 只读；install 会改 Windows 驱动库 —— 必须 `--yes`，且要管理员。

    ★ 不做静默提权：拿不到管理员就明确告诉人"用管理员终端重跑"。
      这条与 `serialport.restart_device` 的口径一致（拿不到权限就老实说）。
    """
    from . import drivers as drv_mod

    specs = drv_mod.specs_from_cfg(cfg)
    if args.pair:
        want = str(args.pair).strip().lower().replace(":", "").replace("0x", "")
        specs = [s for s in specs if s.pair.replace(":", "") == want]
    if args.pack:
        specs = [s for s in specs if s.pack == args.pack or s.pack.endswith("/" + args.pack)]
    if not specs:
        print("[elab] 没有匹配的驱动声明。适配包需在 pack.yaml 里写 drivers: 段。")
        return 2

    if args.action == "probe":
        cached = None
        try:
            cached = drv_mod.pnp_table()
        except drv_mod.PnpUnavailable:
            cached = None
        results = [drv_mod.probe(s, cached) for s in specs]
        if args.json:
            print(json.dumps(results, ensure_ascii=False, indent=2))
        else:
            icon = {"ok": "OK  ", "missing": "WARN", "wrong-binding": "FAIL",
                    "unknown": "info"}
            for r in results:
                print(f"  [{icon.get(r['state'], '    ')}] {r['pair']:<10} "
                      f"{r['label']}  ({r['pack']})")
                print(f"         {r['hint']}")
                for d in r.get("devices") or []:
                    print(f"         - {d.get('name') or d.get('device_id')}: "
                          f"service={d.get('service') or '(空)'} err={d.get('error_code')}")
        worst = {r["state"] for r in results}
        if "wrong-binding" in worst:
            return 1
        return 0

    # install / offline
    if not args.yes:
        print("[elab] 拒绝：install 会写入 Windows 驱动库。确认后加 --yes 再执行。")
        return 2
    if args.action == "offline" and not args.path:
        print("[elab] offline 需要 --path（驱动的 zip 或目录）。")
        return 2
    if args.action == "offline":
        # 离线包导入目前只做"告诉人去哪装"，不做解压替换（避免与签名校验口径打架）。
        print(f"[elab] 离线包：{args.path}")
        print("[elab] 请在该目录用管理员终端执行：pnputil /add-driver <inf> /install")
        return 0

    rc = 0
    try:
        import ctypes
        is_admin = bool(ctypes.windll.shell32.IsUserAnAdmin())  # type: ignore[attr-defined]
    except Exception:                     # noqa: BLE001
        is_admin = False
    if not is_admin:
        print("[elab] 需要管理员权限：请用「以管理员身份运行」的终端重跑本命令。")
        print("[elab] （不做静默提权：由你决定何时给权限）")
        return 2

    try:
        lease = lease_mod.acquire("human", "安装 USB 驱动", scope=args.pair or "全部")
    except lease_mod.Busy as busy:
        print(f"[elab] ✗ {busy}")
        return 1
    with lease:
        for spec in specs:
            inf = spec.inf
            if not inf:
                print(f"[elab] 跳过 {spec.pair}：包内未声明 install.inf")
                rc = max(rc, 2)
                continue
            base = ""
            try:
                base = str((cfg.packs.get(spec.pack) or {}).get("dir") or "")
            except Exception:             # noqa: BLE001
                base = ""
            from pathlib import Path as _P
            inf_path = inf if _P(inf).is_absolute() or not base else str(_P(base) / inf)
            argv = drv_mod.install_argv(inf_path)
            print(f"[elab] {spec.pair} → {' '.join(argv)}")
            if args.dry_run:
                continue
            proc = subprocess.run(argv, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace")
            ok, msg = drv_mod.explain_exit(proc.returncode, kind=spec.mode)
            print(f"[elab]   rc={proc.returncode} {'✓' if ok else '✗'} {msg}")
            if (proc.stdout or "").strip():
                print("  " + (proc.stdout or "").strip().replace("\n", "\n  "))
            if not ok:
                rc = 1
            else:
                after = drv_mod.probe(spec)
                print(f"[elab]   复检：{after['state']} — {after['hint']}")
                if after["state"] != "ok":
                    rc = max(rc, 1)
    return rc


# ── setup（装包后的环境自检）──────────────────────────────────────
def cmd_setup(cfg: Config, args) -> int:
    report = setup_mod.pack_report(cfg, pack=args.pack or "",
                                   project=args.project or "")
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(setup_mod.render(report))
    return 0 if report["ok"] else 1


# ── build ─────────────────────────────────────────────────────────
def cmd_build(cfg: Config, args) -> int:
    if args.all:
        names = list(cfg.projects)
    elif args.project:
        names = [args.project]
    else:
        known = ", ".join(sorted(cfg.projects)) or "(无)"
        print(f"[elab] 用法：elab build -p NAME 或 --all\n       可选项目：{known}", file=sys.stderr)
        return 2

    results = []
    silent = (lambda *a, **k: None) if args.json else print
    seen: set = set()          # ★ C1：同批去重（--all 时 boot 只构建一次）
    for name in names:
        plan = plan_for(cfg, name)
        res, boot_res = builder.build_with_boot(
            plan,
            seen=seen,
            clean=args.clean,
            jobs=args.jobs,
            verbose=args.verbose,
            dry_run=args.dry_run,
            skip_guard=args.no_guard,
            log=silent,
        )
        results.append(res)
        if boot_res is not None:
            results.append(boot_res)     # boot 结果独立进报告（CI 收集产物）
        if not args.json:
            if args.dry_run:
                print(f"[elab] 计划 {name}:")
                print("  " + plan.shell_preview())
            else:
                print(builder.render_summary(res))
                if boot_res is not None:
                    print("[elab] ── C1 级联 boot ──")
                    print(builder.render_summary(boot_res))

    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0 if all(r["status"] in ("ok", "dry-run") for r in results) else 1


# ── flash / debug ─────────────────────────────────────────────────
def cmd_flash(cfg: Config, args) -> int:
    plan = plan_for(cfg, args.project)
    silent = (lambda *a, **k: None) if args.json else print
    res = flash_mod.flash(plan, dry_run=args.dry_run, verbose=args.verbose,
                          log=silent,
                          reflash_boot=getattr(args, "reflash_boot", False))
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.dry_run:
        print("[elab] openocd 命令：")
        print("  " + " ".join(f'"{a}"' if " " in a else a for a in res["argv"]))
    return 0 if res["status"] in ("ok", "dry-run") else 1


def cmd_debug(cfg: Config, args) -> int:
    plan = plan_for(cfg, args.project)
    mode = "verify" if args.verify else ("run" if args.run else "print")
    silent = (lambda *a, **k: None) if args.json else print
    res = flash_mod.debug(plan, mode=mode, log=silent)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif mode == "print":
        print("[elab] ① 启动 openocd 服务：")
        print("  " + " ".join(f'"{a}"' if " " in a else a for a in res["openocd"]))
        print("[elab] ② 连接 gdb：")
        print("  " + " ".join(f'"{a}"' if " " in a else a for a in res["gdb"]))
    return 0 if res["status"] in ("ok", "printed") else 1


# ── monitor：串口闭环判据 ─────────────────────────────────────────
def cmd_monitor(cfg: Config, args) -> int:
    """退出码：0=ok，1=failed，2=inconclusive（★ 三态各有码，才能区分"没证据"与"失败"）。"""
    if args.caps:
        caps = serialport_mod.capabilities()
        ports, backend = serialport_mod.list_ports()
        data = {"capabilities": caps, "backend": backend,
                "ports": [{"name": p.name, "kind": p.kind, "device": p.device,
                           "desc": p.desc} for p in ports]}
        if args.json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0 if caps["available"] else 2
        print(f"[monitor] 串口后端 layer={caps['layer']}  "
              f"pyserial={caps['pyserial']}  win32={caps['win32_ctypes']}  "
              f"可用={caps['available']}")
        if caps.get("hint"):
            print(f"          {caps['hint']}")
        print(f"[monitor] 枚举（backend={backend}，已去重）：")
        for p in ports:
            print(f"          {p}")
        chosen, why, _ = serialport_mod.select_port("auto", ports)
        print(f"[monitor] auto → {chosen or '(无)'}：{why}")
        return 0 if caps["available"] else 2

    silent = (lambda *a, **k: None) if args.json else print
    v = monitor_mod.run(cfg, args.project, port=args.port or "",
                        seconds=args.seconds, echo=not args.quiet,
                        reset_port=args.reset_port, line=args.line, log=silent)
    if args.json:
        print(json.dumps(v.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(monitor_mod.render(v))
    return monitor_mod.exit_code(v)


def cmd_serial(cfg: Config, args) -> int:
    """手写通道（M3-b）。退出码：0=写成功（**不代表**设备一定回应），1=写失败。

    ★ 与驾驶舱的 `POST /api/serial` 共用 `serialterm.roundtrip()` —— 只有一份实现，
      所以"CLI 能发、界面发不出"这类不一致在结构上就不可能出现。
    ★ 也共用同一份 console 日志：CLI 手敲的命令会出现在驾驶舱的串口历史里
      （反过来也成立）—— "这块板子上发生过什么"应当只有一处记录。
    """
    res = serialterm_mod.roundtrip(
        cfg, args.project, data=args.data, port=args.port or "",
        baud=args.baud or 0, read_ms=args.read_ms, line=args.line,
        newline=not args.no_newline, hex_=args.hex,
        journal=serialconsole_mod.journal_for(cfg, project=args.project),
        log=(lambda *a, **k: None) if args.json else print)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(serialterm_mod.render(res))
    return 0 if res["ok"] else 1


# ── xfer：串口文件传输 ────────────────────────────────────────────
def cmd_rtt(cfg: Config | None, args) -> int:
    """SEGGER RTT：``find`` 定位控制块 / ``tail`` 流式读通道。

    退出码：0=正常结束，1=失败（定位不到 / 无内存通道），130=用户中断。

    C38 的落点在代码里：定位方式必须回报（C38b）、**每次运行都重新定位**不跨
    会话缓存（C38c）、停核只在 ``--halt`` 允许时发生且写进输出（C38f）、
    取到的字节原样输出、不做第二套解析（C38a）。
    """
    from . import rtt as rtt_mod
    from .debugsession import DebugError, DebugSession
    from .plan import plan_for

    js = bool(getattr(args, "json", False))

    def fail(code: str, msg: str, hint: str = "") -> int:
        payload = {"ok": False, "code": code, "error": msg}
        if hint:
            payload["hint"] = hint
        if js:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"[elab] rtt 未开始：{msg}" + (f" —— {hint}" if hint else ""),
                  file=sys.stderr)
        return 1

    def say(msg: str) -> None:
        """人读信息走 stderr，保证 stdout 上的字节流/JSONL 不被污染。"""
        if js:
            print(json.dumps({"event": "log", "message": msg}, ensure_ascii=False),
                  flush=True)
        else:
            print(msg, file=sys.stderr)

    plan = None
    project = str(getattr(args, "project", "") or "")
    if project:
        try:
            plan = plan_for(cfg, project)
        except ElabError as exc:
            return fail("rtt-bad-project", str(exc))
    elf = str(getattr(args, "elf", "") or "") or (plan.elf if plan else "")
    if elf and not Path(elf).exists():
        return fail("rtt-bad-elf", f"ELF 不存在：{elf}", "先 build，或改用 --addr / --scan")
    addr = None
    if getattr(args, "addr", ""):
        try:
            addr = int(str(args.addr), 0)
        except ValueError:
            return fail("rtt-bad-request", f"--addr 不是数字：{args.addr!r}")
    try:
        regions = [rtt_mod.parse_region(x) for x in (getattr(args, "scan", None) or [])]
    except rtt_mod.RttError as exc:
        return fail(exc.code, exc.message, exc.hint)
    ram_image = str(getattr(args, "ram_image", "") or "")
    ram_base = None
    if getattr(args, "base", ""):
        try:
            ram_base = int(str(args.base), 0)
        except ValueError:
            return fail("rtt-bad-request", f"--base 不是数字：{args.base!r}")
    if ram_image and ram_base is None:
        return fail("rtt-bad-request", "--ram-image 必须配 --base",
                    "如 --base 0x20000000（镜像里那份 RAM 被链接到的地址）")
    if not regions and plan is not None:
        regions = rtt_mod.default_ram_region(plan.chip)
    if not regions and ram_image:
        # 离线镜像：整张图就是扫描范围
        try:
            regions = [(ram_base or 0, Path(ram_image).stat().st_size)]
        except OSError as exc:
            return fail("rtt-bad-request", f"读不了镜像 {ram_image}：{exc}")
    if addr is None and not elf and not regions:
        return fail("rtt-bad-request", "三种定位方式都没有可用输入",
                    "给 -p <工程>（自动取 ELF + RAM）/ --elf / --addr / --scan 之一")

    # 默认策略：find 复位（要一份确定的现场）；tail / send 走 attach。
    # ★ 为什么 tail/send 必须 attach：reset halt 会重启设备，于是"看日志"这个
    #   动作本身制造了一整段 boot 日志、把 2K 环形缓冲填满，命令回包反而被挤掉
    #   （实测：每发一条命令 init_count +1、log 溢出 3 次、回包读不到）。
    attach = bool(getattr(args, "attach", False))
    if not attach and not getattr(args, "reset", False) \
            and getattr(args, "rtt_cmd", "") in ("tail", "send", "clocksync"):
        attach = True

    mem = None
    sess = None
    try:
        if ram_image:
            mem = rtt_mod.open_mem(ram_image=ram_image, base=ram_base)
        else:
            if plan is None:
                return fail("rtt-no-project", "接探针需要 -p <工程>",
                            "或改用 --ram-image + --base 做离线分析")
            sess = DebugSession(plan, actor="human", log=say,
                                options=({"attach": True, "load": False}
                                         if attach else None))
            sess.open()
            mem = rtt_mod.GdbMem(sess, halt_mode=args.halt, log=say)
            # 调试会话 open 完是"停在入口"的：不放开就没有新日志产生。
            sess.control("continue")

        loc = rtt_mod.locate(mem, elf=elf or None, addr=addr,
                             regions=regions or None, symbol=args.symbol, log=say)

        if args.rtt_cmd == "find":
            if js:
                payload = loc.as_dict()
                payload["mem"] = mem.describe()
                payload["elf"] = elf or ""
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print(rtt_mod.render_find(loc, mem))
            return 0

        # ── send（下行命令）────────────────────────────────────────
        if args.rtt_cmd == "send":
            channel = int(getattr(args, "channel", 0) or 0)
            eol = {"lf": "\n", "crlf": "\r\n", "none": ""}[args.eol]
            payload = (args.text + eol).encode("utf-8")
            reader = rtt_mod.Reader(mem, loc, channel=channel, log=say)
            # 先丢掉历史积压，否则回包排队尾 / 固件因缓冲满直接丢回包
            dropped = reader.discard()
            if dropped and not js:
                say(f"[rtt] 已丢弃 {dropped} 字节历史日志（只看本次命令的回包）")
            res = reader.write_down(payload)
            if js:
                print(json.dumps({"ok": bool(res.get("ok")),
                                  "written": int(res.get("written", 0)),
                                  "dropped": int(res.get("dropped", 0)),
                                  "channel": channel,
                                  "control_block": hex(loc.addr)},
                                 ensure_ascii=False))
            elif not res.get("ok"):
                print(f"[rtt] 下行写入失败：{res.get('error')}", file=sys.stderr)
            else:
                say(f"[rtt] 已写入 down[{channel}]：{res['written']} 字节"
                    + (f"（缓冲满丢弃 {res['dropped']}）" if res.get("dropped") else ""))

            wait = float(getattr(args, "wait", 1.0) or 0.0)
            if wait > 0.0 and res.get("ok"):
                deadline = time.monotonic() + wait
                total = 0
                while time.monotonic() < deadline:
                    # ★ 必须"让目标先跑一会儿"再取数：每次 poll 都要 halt/resume
                    #   （停核轮询），间隔 20ms 时目标永远跑不到下一次
                    #   ElabRtt_Poll（100ms 节拍）—— 命令写进去了、回包却始终
                    #   不出现。实测踩过：脚本里 sleep 400ms 能拿到，CLI 拿不到。
                    time.sleep(0.25)
                    data = reader.poll()
                    if data:
                        total += len(data)
                        sys.stdout.write(data.decode("utf-8", "replace"))
                        sys.stdout.flush()
                if not js and total == 0:
                    say("[rtt] 回显窗口内没有新日志（命令可能不被固件识别）")
            return 0

        # ── clocksync（主机↔固件时钟对齐，B6）──────────────────────
        if args.rtt_cmd == "clocksync":
            from . import clocksync as clocksync_mod
            reader = rtt_mod.Reader(mem, loc, channel=0, log=say)
            reader.discard()
            cs, detail = clocksync_mod.collect(
                reader, samples=int(getattr(args, "samples", 8) or 8),
                wait_s=float(getattr(args, "wait", 1.0) or 1.0),
                command=str(getattr(args, "command", "info") or "info"),
                log=None if js else say)
            est = cs.estimate()
            ok = est is not None
            out = {"ok": ok, "estimate": est, "samples": detail,
                   "control_block": hex(loc.addr), "mem": mem.describe()}
            if js:
                print(json.dumps(out, ensure_ascii=False, indent=2))
                return 0 if ok else 1
            for row in detail:
                if row.get("ok"):
                    say(f"  #{row['i'] + 1}: fw={row['fw_ms']}ms  "
                        f"rtt={row['rtt_ms']:.1f}ms  offset={row['offset_ms']:+.1f}ms")
                else:
                    say(f"  #{row['i'] + 1}: ✗ {row.get('error')}")
            if est is None:
                say("[clocksync] 没有一次成功的配对（看固件命令是否回 up_ms）")
                return 1
            # 人类可读的结论：偏移怎么用 + 误差是多少，两句都说全
            say(f"[clocksync] 偏移 offset = {est['offset_ms']:+.3f} ms"
                f"（fw = host + offset，基于 {est['samples']} 次配对里 RTT 最短的一次）")
            say(f"[clocksync] 往返 {est['rtt_ms']:.3f} ms → 对齐误差 ≤ "
                f"{est['error_ms']:.3f} ms（半个往返）；滑窗离散 "
                f"{est['spread_ms']:.3f} ms")
            if not est.get("stable"):
                say("[clocksync] ⚠ 偏移在滑窗内漂移：本轮停核轮询期间固件时钟落后"
                    "墙钟（核心被反复暂停），offset 只代表最近一次采样时刻 ——"
                    "跨时间使用请重测，或改用固件侧自洽的时间戳")
            return 0

        # ── tail ────────────────────────────────────────────────
        channel = int(getattr(args, "channel", 0) or 0)
        rescan = None
        if getattr(args, "rescan_on_stall", False):
            rescan = lambda: rtt_mod.locate(              # noqa: E731
                mem, elf=elf or None, addr=None, regions=regions or None,
                symbol=args.symbol, log=say)
        src = rtt_mod.Source(mem, loc, channel=channel, rescan=rescan, log=say)
        if js:
            print(json.dumps({"event": "open", **loc.as_dict(),
                              "channel": channel, "mem": mem.describe()},
                             ensure_ascii=False), flush=True)
        else:
            print(rtt_mod.render_find(loc, mem))
            print(f"[rtt] 读取通道 {channel}（{src.reader.name}，缓冲 {src.reader.up.size} 字节）…")
        rec = open(args.record, "ab") if getattr(args, "record", "") else None
        t0 = time.time()
        total = 0
        polls = 0
        rc = 0
        try:
            while True:
                polls += 1
                data = src.pump()
                if rescan is not None:
                    src.maybe_relocate()
                    data += src.take_pending()
                if data:
                    # ★ --max-bytes 是"最多要这么多"，不是"至少"：pump() 一次会取回
                    #   当前可用的整批（RTT 是 20ms 轮询 + 整个环形缓冲），首轮常常远
                    #   多于剩余额度。原实现先整批写出再判额度 —— 实测真板
                    #   `--max-bytes 22` 打出了 23 字节（末尾多一个缓冲区的 0x00）。
                    #   这里按剩余额度截断，输出字节数与用户要求严格一致。
                    limit = int(getattr(args, "max_bytes", 0) or 0)
                    if limit and total + len(data) > limit:
                        data = data[: limit - total]
                if data:
                    total += len(data)
                    if rec is not None:
                        rec.write(data)
                    if js:
                        print(json.dumps({"event": "data", "t": round(time.time() - t0, 3),
                                          "bytes": len(data),
                                          "text": data.decode("utf-8", "replace")},
                                         ensure_ascii=False), flush=True)
                    elif getattr(args, "hex", False):
                        for i in range(0, len(data), 16):
                            row = data[i:i + 16]
                            sys.stdout.write(f"{row.hex(' ')}\n")
                        sys.stdout.flush()
                    else:
                        sys.stdout.write(data.decode("utf-8", "replace"))
                        sys.stdout.flush()
                if getattr(args, "max_bytes", 0) and total >= args.max_bytes:
                    break
                if getattr(args, "duration", 0) and time.time() - t0 >= args.duration:
                    break
                if ram_image and not data:
                    # 离线镜像不会自己产出新数据：读空就是读完了，别让用户等超时
                    break
                if not data:
                    time.sleep(max(0.001, int(getattr(args, "poll_ms", 20)) / 1000.0))
        except KeyboardInterrupt:
            rc = 130
        except rtt_mod.RttError as exc:
            say(f"[rtt] 读取中断：{exc.message}" + (f"（{exc.hint}）" if exc.hint else ""))
            rc = 1
        finally:
            if rec is not None:
                rec.close()
        summary = {"ok": rc == 0, "bytes": total, "polls": polls,
                   "seconds": round(time.time() - t0, 3),
                   "relocations": src.relocations, "mem": mem.describe()}
        if js:
            print(json.dumps({"event": "done", **summary}, ensure_ascii=False), flush=True)
        else:
            extra = f"，控制块切换 {len(src.relocations)} 次" if src.relocations else ""
            print(f"\n[rtt] 结束：{total} 字节 / {polls} 次轮询 / "
                  f"{time.time() - t0:.1f}s{extra}", file=sys.stderr)
            if args.record:
                print(f"[rtt] 原始字节已追加到 {args.record}", file=sys.stderr)
        return rc
    except rtt_mod.RttError as exc:
        return fail(exc.code, exc.message, exc.hint)
    except DebugError as exc:
        msg = str(exc)
        hint = getattr(exc, "hint", "") or ""
        blob = f"{msg} {hint}".lower()
        if any(k in blob for k in ("unable to find a matching", "cmsis-dap", "libusb",
                                   "no device found", "could not find")):
            return fail("rtt-no-probe", "没有找到调试探针（CMSIS-DAP / ST-Link 未连上）",
                        "插上探针再试；或改用 --ram-image + --base 做离线分析")
        return fail(getattr(exc, "code", "debug-error"),
                    msg.splitlines()[0][:200], hint.splitlines()[0][:200] if hint else "")
    finally:
        if sess is not None:
            try:
                sess.close()
            except Exception:                        # noqa: BLE001 - 收尾不掩盖主错误
                pass


def cmd_xfer(cfg: Config, args) -> int:
    """XMODEM / YMODEM 传文件。退出码：0=完整送达/收妥，1=失败，130=用户中断。

    ★ 为什么放在串口通道而不是烧录通道：调试器写 flash 要求"探针 + 芯片在位"，
      而 bootloader 场景恰恰是"没有探针、只有一根串口线"。两条路互补，不重叠。
    ★ 进引导态**不代劳**：拉 BOOT0 / 发魔术字 / 抢 100ms 窗口，各家不同，
      自动猜会变成"看着像成功、其实没进" —— 本命令只负责进去之后把字节送完。
    """
    from . import serialmon as serialmon_mod

    target = serialtransport_mod.resolve(
        cfg, args.project, port=args.port or "", baud=args.baud or 0,
        line=args.line)
    if target.errors or not target.label:
        err = "；".join(target.errors) or target.reason or "目标端口无法解析"
        if args.json:
            print(json.dumps({"ok": False, "code": "xfer-bad-target", "error": err},
                             ensure_ascii=False, indent=2))
        else:
            print(f"[elab] xfer 未开始：{err}", file=sys.stderr)
        return 1

    # 同进程内的监视会话会抢同一根口（跨进程由 OS 的独占句柄兜住）
    st = serialmon_mod.status()
    if st.get("active") and str(st.get("port") or "").upper() == target.label.upper():
        msg = (f"串口监视正在占用 {target.label}：先关闭监视再传输"
               f"（POST /api/serial/monitor action=close，或面板上点关闭）")
        if args.json:
            print(json.dumps({"ok": False, "code": "xfer-port-busy", "error": msg},
                             ensure_ascii=False, indent=2))
        else:
            print(f"[elab] xfer 未开始：{msg}", file=sys.stderr)
        return 1

    stop = threading.Event()

    def on_progress(ev: dict) -> None:
        if args.json:
            return
        done = ev.get("sent") if ev.get("sent") is not None else ev.get("received", 0)
        total = ev.get("total") or ev.get("declared") or 0
        pct = f"{done * 100 // total:3d}%" if total else "  ?%"
        sys.stdout.write(f"\r[elab] {ev.get('file', '')}  {pct}  "
                         f"{done}/{total or '?'} 字节  包 #{ev.get('packets', 0)}   ")
        sys.stdout.flush()

    def log(msg: str) -> None:
        if args.json:
            return
        sys.stdout.write("\r" + " " * 78 + "\r")
        print(msg)

    res: dict = {}
    code = 0
    old_handler = None
    try:
        if not args.json:
            print(f"[elab] {target.label} @ {target.baud} {target.line.text}"
                  f"  协议 {args.proto}  （Ctrl+C 中止）")
        old_handler = signal.signal(signal.SIGINT, lambda *_: stop.set())
        io = serialtransport_mod.open(target, for_write=True)
        try:
            with io:
                if args.xfer_cmd == "send":
                    items = [ymodem_mod.FileItem.from_path(f) for f in args.file]
                    if not args.json:
                        for it in items:
                            print(f"[elab]   发送 {it.name}（{it.size} 字节）")
                    echo = None
                    if getattr(args, "echo", False):
                        echo = lambda chunk: print(                     # noqa: E731
                            chunk.decode("utf-8", errors="replace"),
                            end="", file=sys.stderr, flush=True)
                    res = ymodem_mod.send(
                        io, items, proto=args.proto, timeout=args.timeout,
                        retries=args.retries, on_progress=on_progress, log=log,
                        cancel=stop.is_set, echo=echo)
                    if echo is not None:
                        # 收尾回显：设备在 EOT 之后说的话（校验结果、状态、复位提示）
                        # 是最值得看的一段 —— 主机这时的进度条已经 100%，但设备
                        # 可能正在报 "CRC 不对/状态没写进去"。给它 1.5s 说完。
                        end = time.time() + 1.5
                        while time.time() < end:
                            chunk = io.read(512)
                            if chunk:
                                echo(chunk)
                            else:
                                time.sleep(0.03)
                else:
                    res = ymodem_mod.recv(
                        io, args.dir, proto=args.proto, timeout=args.timeout,
                        retries=args.retries, name=args.name,
                        overwrite=args.overwrite, max_bytes=args.max_bytes,
                        on_progress=on_progress, log=log, cancel=stop.is_set)
        finally:
            if not args.json:
                print("")
    except ymodem_mod.XferError as exc:
        code = 130 if exc.code == "xfer-cancelled-by-user" else 1
        if args.json:
            print(json.dumps({"ok": False, **exc.as_dict()}, ensure_ascii=False, indent=2))
        else:
            print(f"[elab] 传输失败（{exc.code}）：{exc.message}", file=sys.stderr)
            if exc.hint:
                print(f"[elab] 排查方向：{exc.hint}", file=sys.stderr)
    except OSError as exc:
        code = 1
        if args.json:
            print(json.dumps({"ok": False, "code": "xfer-open-failed",
                              "error": str(exc)}, ensure_ascii=False, indent=2))
        else:
            print(f"[elab] 打不开 {target.label}：{exc}", file=sys.stderr)
    finally:
        if old_handler is not None:
            signal.signal(signal.SIGINT, old_handler)

    if code == 0 and res:
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(ymodem_mod.render(res))
    return code


# ── runs：运行产物管理 ────────────────────────────────────────────
def cmd_runs(cfg: Config, args) -> int:
    """清理历史 run（盘点 #11）。

    ★ 默认带 ``--dry-run`` 语义吗？**不**：清理是显式指令，但为了防手滑，
      删除清单逐条打印；想先看不动手用 ``--dry-run``（产出与实删完全一致）。
    """
    from .kernel import events as ev_mod

    res = ev_mod.prune_runs(run_mod.runs_dir_for(cfg),
                            keep=args.keep, days=args.days,
                            dry_run=args.dry_run)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    tag = "（dry-run，未删除）" if res["dry_run"] else ""
    for r in res["removed"]:
        print(f"[elab] - {r['run']}  {r['bytes']/1024:.1f} KB  {len(r['files'])} 个文件")
    print(f"[elab] 清理 {len(res['removed'])} 条、保留 {res['kept']} 条、"
          f"释放 {res['freed_bytes']/1024/1024:.1f} MB{tag}")
    return 0


# ── loop：一键闭环 ────────────────────────────────────────────────
def cmd_loop(cfg: Config, args) -> int:
    """doctor → build → flash → debug → monitor，一条命令走完闭环。

    ★ 阶段顺序不是随意的：monitor 必须在 flash/debug **之后** ——
      DAP-Link 是复合 USB 设备，openocd 占着 SWD 时它的虚拟串口打不开（约束 N5）。
    """
    name = args.project

    # ★ `--dry-run` 在本仓库**只有一个意思**：只读预览，什么都不执行。
    #   历史包袱：本命令早先把它实现成"跑到 build 就停"（真编译、不烧录），
    #   而同族的 `elab build/flash --dry-run` 是"只打印命令"。同一个 flag
    #   在两条子命令上意思相反，是最容易误伤的那类陷阱 ——
    #   用户以为"预览一下"，结果真编译了（还有 `--clean` 时甚至会删掉工作目录）。
    #   故统一到"只读预览"；原来那个能力**并未丢失**，用现成的
    #   `--no-flash --no-debug --no-monitor` 即可（或直接 `elab build`）。
    if args.dry_run:
        # 预览的步骤序列必须**与下面真正要跑的一致**（含 --no-* 开关的影响），
        # 否则预览又变成"说的和做的不一样"。
        pv_steps = ["doctor", "build"]
        if not args.no_flash:
            pv_steps.append("flash")
        if not args.no_debug:
            pv_steps.append("debug_verify")
        if not args.no_monitor:
            pv_steps.append("monitor")
        return cmd_run(cfg, argparse.Namespace(
            project=name, steps=",".join(pv_steps), clean=args.clean, jobs=None,
            verbose=args.verbose, actor="agent", emit_events=False,
            run_id=None, quiet=False, events_dir=None, keep_going=False,
            json=getattr(args, "json", False), dry_run=True))

    # ★ Provider 工程：闭环走统一执行器（run.py），与 `--dry-run` 预览同源。
    #   否则会落到原生 ARM builder —— 预览说 IDF、实跑却拼 cmake（违反 R2）。
    try:
        _tc = provider_mod.resolve(cfg, name)
    except ElabError:
        _tc = None
    if _tc and any((_tc.steps.get(s) and _tc.steps[s].kind == "external")
                   for s in ("build", "flash", "debug_verify")):
        st = ["doctor", "build"]
        if not args.no_flash:
            st.append("flash")
        if not args.no_debug:
            st.append("debug_verify")
        if not args.no_monitor:
            st.append("monitor")
        return cmd_run(cfg, argparse.Namespace(
            project=name, steps=",".join(st), clean=args.clean, jobs=None,
            verbose=args.verbose, actor="agent", emit_events=False,
            run_id=None, quiet=False, events_dir=None, keep_going=False,
            json=getattr(args, "json", False), dry_run=False))

    steps = []
    # 步骤总数随 --no-* 开关变化；**别再手写编号**（旧版写死 [3/5]/[4/5]，
    # 加了 --no-flash 之后编号就会自相矛盾）。
    n_steps = 2 + (0 if args.no_flash else 1) + \
        (0 if args.no_debug else 1) + (0 if args.no_monitor else 1)
    _no = [0]

    def step(_unused, title):
        _no[0] += 1
        print(f"\n{'=' * 62}\n[{_no[0]}/{n_steps}] {title}\n{'=' * 62}")

    # ① doctor
    step(1, f"doctor —— 环境体检 + 漂移校验（{name}）")
    rep = doctor_mod.run(cfg, only=name, deep=False)
    print(rep.render())
    steps.append(("doctor", rep.passed))
    if not rep.passed:
        print("\n[elab] ✗ 体检未通过，闭环中止")
        return 1

    # ② build
    step(2, "build —— YAML 驱动构建 + 统一产物")
    plan = plan_for(cfg, name)
    res, boot_res = builder.build_with_boot(plan, clean=args.clean,
                                            verbose=args.verbose)
    print(builder.render_summary(res))
    if boot_res is not None:
        print("[elab] ── C1 级联 boot ──")
        print(builder.render_summary(boot_res))
    steps.append(("build", res["status"] == "ok"
                  and (boot_res is None or boot_res["status"] == "ok")))
    if res["status"] != "ok" or (boot_res is not None
                                 and boot_res["status"] != "ok"):
        print("\n[elab] ✗ 构建失败，闭环中止")
        return 1

    # ③ flash
    if not args.no_flash:
        step(3, "flash —— openocd 烧录 + verify")
        f = flash_mod.flash(plan, verbose=args.verbose)
        steps.append(("flash", f["status"] == "ok"))
        if f["status"] != "ok":
            print("\n[elab] ✗ 烧录失败，闭环中止")
            return 1
    else:
        # 无探针环境（CI/笔记本上没插板）：doctor+build 仍然可跑，这正是
        # `--no-flash --no-debug --no-monitor` 的用途 —— 它替换掉了旧版
        # `--dry-run` 那个"跑到 build 就停"的语义（见 cmd_loop 顶部注释）。
        steps.append(("flash", None))

    # ④ debug verify
    if not args.no_debug:
        step(4, "debug —— 断到 main 自检")
        d = flash_mod.debug(plan, mode="verify")
        steps.append(("debug", d["status"] == "ok"))
        if d["status"] != "ok":
            print("\n[elab] ✗ 调试自检失败")
            return 1
    else:
        steps.append(("debug", None))

    # ⑤ monitor：串口闭环判据（必须排在 openocd 之后，见约束 N5）
    mon_status = None
    if not args.no_monitor:
        step(5, "monitor —— 串口闭环判据（close_on / fail_on）")
        v = monitor_mod.run(cfg, name, echo=not args.json)
        print(monitor_mod.render(v))
        if v.status == "failed":
            mon_status = False
        elif v.status == "ok":
            mon_status = True
        else:
            mon_status = "inconcl"      # ★ 无证据 ≠ 失败，不中断闭环
        steps.append(("monitor", mon_status))

    print(f"\n{'=' * 62}")
    failed = False
    inconcl = False
    for s, ok in steps:
        mark = {True: "✓", False: "✗", None: "—", "inconcl": "?"}.get(ok, "?")
        extra = "  (无结论：未见约定关键字)" if ok == "inconcl" else ""
        print(f"  [{mark}] {s}{extra}")
        if ok is False:
            failed = True
        if ok == "inconcl":
            inconcl = True
    print(f"{'=' * 62}")
    if failed:
        print(f"[elab] ✗ 闭环未通过：{name}")
        return 1
    if inconcl:
        # ★ 不再打印 "✓✓ 闭环完成"（2026-11-03）：没接串口/没收到关键字时，
        #   闭环只是"跑完了"，不是"验证通过"。退出码 2 与 `elab monitor` 一致。
        print(f"[elab] ? 闭环已执行，但串口未验证（inconclusive）：{name}")
        return 2
    print(f"[elab] ✓✓ 闭环完成：{name}")
    return 0


# ── ci：CI 矩阵 ───────────────────────────────────────────────────
def cmd_ci(cfg: Config, args) -> int:
    silent = (lambda *a, **k: None) if args.json else print
    res = ci_mod.run(cfg, onhw=args.onhw, only_job=args.job,
                     only_project=args.project, clean=args.clean,
                     verbose=args.verbose, log=silent)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print()
        for j in res["jobs"]:
            mark = {"ok": "✓", "failed": "✗", "skipped": "—"}.get(j["status"], "?")
            extra = f"  ({j.get('reason')})" if j.get("reason") else ""
            print(f"  [{mark}] {j['job']}{extra}")
        print()
        print("[elab] ✓ CI 通过" if res["passed"] else "[elab] ✗ CI 失败")
    return 0 if res["passed"] else 1


# ── run：事件驱动运行 ─────────────────────────────────────────────
def cmd_run(cfg: Config, args) -> int:
    """跑一串步骤，可选地把每一步写成事件。

    退出码：0 = 全部步骤通过；1 = 有步骤失败；2 = 无失败但有步骤未验证
    （inconclusive，例如串口没收到约定关键字）。三态各有码 —— 脚本不能把
    "没验证"当成"通过"。
    """
    # ★ `--dry-run` 走**另一条路**：预览是只读的，绝不发射事件、绝不写工作目录。
    #   退出码恒为 0（"能不能预览出来"不是"预览出来的东西能不能跑通"）。
    if getattr(args, "dry_run", False):
        pv = run_mod.preview(cfg, args.project, steps=args.steps,
                             clean=args.clean, jobs=args.jobs)
        if args.json:
            print(json.dumps(pv, ensure_ascii=False, indent=2))
        else:
            print()
            print(run_mod.render_preview(pv))
        return 0

    res = run_mod.run(
        cfg, args.project,
        steps=args.steps, clean=args.clean, jobs=args.jobs,
        verbose=args.verbose, actor=args.actor,
        emit_events=args.emit_events, run_id=args.run_id,
        echo=not args.quiet, runs_dir=args.events_dir,
        keep_going=args.keep_going,
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print()
        print(run_mod.render(res))
        if args.emit_events:
            print(f"[elab] 事件 → {res['events']['state']}")
            print(f"       跟读 → {res['events']['proc']}")
    return {"ok": 0, "failed": 1, "inconclusive": 2}.get(
        res.get("verdict") or ("ok" if res["ok"] else "failed"), 1)


# ── pkg：适配包 / 社区市场 ─────────────────────────────────────────
def _regen_skills(cfg: Config, chip_refs, log) -> list[dict]:
    """安装/更新后重生成平台 skill（失败只提示，不回滚安装）。"""
    return pkg_mod.regenerate_skills(cfg, chip_refs, log)


def _install_kwargs(cfg: Config, args) -> tuple[dict, dict | None]:
    """把 CLI 参数解析成 ``pkg.install`` 的关键字参数。"""
    if args.from_path:
        return {"local": args.from_path}, None
    if args.git:
        return {"git": args.git, "ref": args.ref, "subdir": args.subdir or ""}, None
    if args.archive:
        return {"archive": args.archive}, None
    if not args.source:
        raise ElabError("请给出来源：市场名，或 --from / --git / --archive")
    entry = pkg_mod.market_entry(cfg, args.source)
    if entry:
        info = pkg_mod.entry_source(entry, entry.get("_base", ""))
        return info, entry
    return {"source": args.source}, None


def _prune_skills(cfg: Config, platforms, log) -> list[dict]:
    """卸载包后清理不再被任何已装芯片使用的平台 skill（含 DSH 镜像）。"""
    return pkg_mod.prune_skills(cfg, platforms, log)


def cmd_pkg(cfg: Config, args) -> int:
    cmd = args.pkg_cmd
    log = (lambda *a, **k: None) if args.json else print

    if cmd == "search":
        hits = pkg_mod.search(cfg, args.query)
        market = pkg_mod.load_market(cfg)
        if args.json:
            print(json.dumps({"path": market.get("path"),
                              "error": market.get("error"),
                              "packs": [{k: v for k, v in e.items() if k != "_base"}
                                        for e in hits]},
                             ensure_ascii=False, indent=2))
        else:
            print(f"[elab] 市场索引：{market.get('path') or '(未配置)'}")
            if market.get("error"):
                print(f"[elab] ! {market['error']}")
            if not hits:
                print("  （没有匹配的适配包）")
            for e in hits:
                mark = "已装" if e.get("installed") else "　　"
                chips = "、".join(e.get("chips") or []) or "-"
                print(f"  {mark} {e.get('name'):<18} v{e.get('version'):<7} "
                      f"[{e.get('status')}] {chips}")
                if e.get("description"):
                    print(f"       {e['description']}")
        return 0 if hits or not market.get("error") else 1

    if cmd == "install":
        kwargs, entry = _install_kwargs(cfg, args)
        sha = args.sha256 or (entry or {}).get("sha256")
        status = args.status or (entry or {}).get("status")
        rec = pkg_mod.install(cfg, sha256=sha, force=args.force, status=status,
                              log=log, **kwargs)
        written = [] if args.no_skill else _regen_skills(cfg, rec.get("chips"), log)
        # 装完立刻做一遍环境自检：包是数据，工具链缺了要当场告诉用户
        report = setup_mod.pack_report(cfg, pack=rec.get("name") or "")
        if args.json:
            print(json.dumps({**rec, "skills": written, "setup": report},
                             ensure_ascii=False, indent=2))
        else:
            print(f"[elab] 芯片：{', '.join(rec.get('chips') or []) or '(无)'}")
            print()
            print(setup_mod.render(report))
        return 0

    if cmd == "bootstrap":
        recs = pkg_mod.bootstrap(cfg, root=args.from_path or None,
                                 force=args.force, log=log)
        refs = [c for r in recs for c in r.get("chips") or []]
        written = [] if args.no_skill else _regen_skills(cfg, refs, log)
        reports = [setup_mod.pack_report(cfg, pack=r.get("name") or "")
                   for r in recs]
        if args.json:
            print(json.dumps({"installed": recs, "skills": written,
                              "setup": reports},
                             ensure_ascii=False, indent=2))
        else:
            print(f"[elab] 官方包安装完成：{len(recs)} 个")
            for report in reports:
                print()
                print(setup_mod.render(report))
        return 0

    if cmd == "import-cmsis":
        if args.check:
            rep = packimport_mod.check_dir(args.check)
            if args.json:
                print(json.dumps(rep, ensure_ascii=False, indent=2))
            else:
                print(f"[elab] 生成器当前版本：{rep['current']}；目录：{rep['dir']}")
                if not rep["files"]:
                    print("  （目录内没有 chips/*.yaml）")
                for row in rep["files"]:
                    mark = ("过期" if row["stale"]
                            else "外部" if row["generated_by"] is None else "最新")
                    print(f"  {mark}  {row['file']}  (generated-by={row['generated_by']})")
                    if row["stale"]:
                        print(f"        {row['reason']}")
            return 1 if rep["stale"] else 0

        if not args.source:
            raise ElabError("import-cmsis 需要 pack 路径（或 --check 检查已有目录）")
        try:
            rep = packimport_mod.import_pack(
                args.source, args.out,
                out_root=pkg_mod.install_root(cfg),
                vendor=args.vendor or "", platform=args.platform or "",
                match=args.match, max_devices=args.max,
                openocd_scripts=Host(cfg).openocd_scripts,
                dry_run=args.dry_run)
        except packimport_mod.PackImportError as exc:
            raise ElabError(f"pack 导入失败：{exc}") from exc
        if args.json:
            print(json.dumps(rep, ensure_ascii=False, indent=2))
            return 0
        print(packimport_mod.render_report(rep))
        if args.dry_run:
            print("[elab] --dry-run：未写盘")
        elif rep["counts"]["written"]:
            print()
            print("[elab] 下一步：补齐 YAML 里的 TODO（compiler_defines / openocd_target），"
                  "再 `elab pkg verify <vendor>/<platform>` 校验结构")
        return 0

    if cmd == "list":
        st = pkg_mod.status(cfg, include_market=False)
        if args.json:
            print(json.dumps(st, ensure_ascii=False, indent=2))
            return 0
        print(f"[elab] 安装目录：{st['install_root']}")
        print(f"[elab] 搜索根：{', '.join(st['roots'])}")
        if not st["installed"]:
            print("  （无已装适配包 —— 通用骨架不内置芯片。"
                  "`elab pkg bootstrap` 装官方包，`elab pkg search` 浏览社区市场）")
        for r in st["installed"]:
            mark = "已装" if r.get("installed") else "源"
            on = "启用" if r.get("active") else "　　"
            print(f"  {mark} {on} {r['name']:<18} v{r.get('version'):<7} "
                  f"[{r.get('status')}] {r.get('dir')}")
            print(f"       chips：{', '.join(r.get('chips') or []) or '(无)'}")
        return 0

    if cmd == "activate":
        rec = pkg_mod.set_active(cfg, args.name, log=log)
        written = [] if args.no_skill else _regen_skills(
            cfg, (pkg_mod.discover(cfg).get(args.name) or {}).get("chips") or [], log)
        report = setup_mod.pack_report(cfg, pack=args.name)
        if args.json:
            print(json.dumps({**rec, "skills": written, "setup": report},
                             ensure_ascii=False, indent=2))
        else:
            print(f"[elab] 已启用：{args.name}（其余已装包保留在本地，随时切回）")
            print()
            print(setup_mod.render(report))
        return 0

    if cmd == "remove":
        rec_pack = pkg_mod.discover(cfg).get(args.name) or {}
        man = rec_pack.get("manifest") or {}
        # 平台 skill 的归属直接看清单（不能经 cfg.chips —— 它只含当前启用包）
        platforms = {(man.get("vendor"), man.get("platform"))} if man else set()
        rec = pkg_mod.remove(cfg, args.name, force=args.force, log=log)
        pruned = _prune_skills(cfg, platforms, log)
        if args.json:
            print(json.dumps({**rec, "skills_removed": pruned},
                             ensure_ascii=False, indent=2))
        return 0

    if cmd == "update":
        results = pkg_mod.update(cfg, args.name, force=args.force, log=log)
        refs = [c for r in results for c in r.get("chips") or []]
        written = [] if args.no_skill else _regen_skills(cfg, refs, log)
        reports = [setup_mod.pack_report(cfg, pack=r.get("name") or "")
                   for r in results]
        if args.json:
            print(json.dumps({"updated": results, "skills": written,
                              "setup": reports},
                             ensure_ascii=False, indent=2))
        else:
            for report in reports:
                print()
                print(setup_mod.render(report))
        return 0

    if cmd == "verify":
        results = pkg_mod.verify(cfg, args.name)
        if args.json:
            print(json.dumps(results, ensure_ascii=False, indent=2))
        else:
            for r in results:
                mark = "✓" if r["ok"] else "✗"
                print(f"  [{mark}] {r['name']}  {r.get('dir', '')}")
                for p in r.get("problems") or []:
                    print(f"       ! {p}")
        return 0 if all(r["ok"] for r in results) else 1

    if cmd == "index":
        root = Path(args.from_path) if args.from_path else pkg_mod.official_root(cfg)
        out = Path(args.out) if args.out else Path(cfg.root) / "market" / "index.json"
        # 仓库内索引的 source.path 相对仓库根（与 load_market 的 _base 约定一致）
        base = Path(args.base) if args.base else Path(cfg.root)
        if args.remote:
            if args.check:
                print("[elab] ✗ --remote 与 --check 不能同时使用", file=sys.stderr)
                return 2
            token = (args.token or os.environ.get("GITHUB_TOKEN")
                     or os.environ.get("GH_TOKEN"))
            result = market_mod.build_remote_index(
                token=token, topic=args.topic, limit=args.limit, block=args.block)
            data, report = result["index"], result["report"]
            if args.report:
                market_mod.write_report(report, args.report)
            if args.json:
                print(json.dumps({"index": data, "report": report},
                                 ensure_ascii=False, indent=2))
            else:
                market_mod.write_index(data, out)
                print(market_mod.report_text(report))
                print(f"[elab] ✓ 已生成市场索引：{out}（{len(data['packs'])} 个包）")
            return 0
        if args.check:
            probs = pkg_mod.index_problems(root, base, out)
            probs += provider_mod.index_problems(cfg, out)
            if args.json:
                print(json.dumps({"ok": not probs, "problems": probs},
                                 ensure_ascii=False, indent=2))
            else:
                for p in probs:
                    print(f"  ✗ {p}")
                print("[elab] ✓ 市场索引与包内容一致" if not probs
                      else f"[elab] ✗ 索引漂移 {len(probs)} 项")
            return 0 if not probs else 1
        keep = []
        keep_prov: list[dict] = []
        if out.exists():
            try:
                old = json.loads(out.read_text(encoding="utf-8"))
                keep = old.get("packs") or []
                # 外置（git）provider 条目不由本仓源码生成，索引里保留
                keep_prov = [e for e in (old.get("providers") or [])
                             if str((e.get("source") or {}).get("type") or "local") != "local"]
            except ValueError:
                keep = []
        data = pkg_mod.build_index(root, base, keep=keep)
        data["providers"] = provider_mod.index_entries(cfg) + keep_prov
        data["providers"].sort(key=lambda e: str(e.get("name")))
        if args.json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                           encoding="utf-8")
            print(f"[elab] ✓ 已生成市场索引：{out}"
                  f"（{len(data['packs'])} 个包 / {len(data['providers'])} 个 provider）")
        return 0

    return 2


# ── provider：列表 / 搜索 / 安装 / 卸载 ───────────────────────────
def cmd_provider(cfg: Config, args) -> int:
    cmd = args.provider_cmd
    if cmd == "list":
        st = provider_mod.status(cfg, include_market=False)
        if args.json:
            print(json.dumps(st, ensure_ascii=False, indent=2))
            return 0
        print(f"[elab] provider 发现根：{', '.join(st['roots'])}")
        if not st["installed"]:
            print("  (未安装任何 provider；用 elab provider search / install)")
        for p in st["installed"]:
            flag = "installed" if p["installed"] else "source"
            print(f"  {p['name']}@{p['version']}  [{flag}]  "
                  f"steps={','.join(p['steps'])}  {p['dir']}")
        return 0
    if cmd == "search":
        entries = provider_mod.status(cfg)["market"]
        if args.json:
            print(json.dumps(entries, ensure_ascii=False, indent=2))
            return 0
        if not entries:
            print("[elab] 市场索引中没有 provider 条目")
            return 0
        for e in entries:
            mark = "✓" if e.get("installed") else " "
            print(f"  {mark} {e.get('name')}@{e.get('version')}  "
                  f"[{e.get('kind')}]  {e.get('description', '')}")
        return 0
    if cmd == "install":
        entry = provider_mod.market_entry(cfg, args.name) if args.name else None
        source = {}
        if args.from_path:
            source = {"local": args.from_path}
        elif args.git:
            source = {"git": args.git, "ref": args.ref}
        elif entry:
            source = provider_mod.entry_source(entry, entry.get("_base") or str(cfg.root))
        elif args.name and (provider_mod.official_root(cfg)
                            / provider_mod.split_ref(args.name)[0]
                            / provider_mod.PROVIDER_FILE).exists():
            # 官方源兜底：市场索引未发布/不可达时，从 providers/official 安装
            source = {"local": str(provider_mod.official_root(cfg)
                                   / provider_mod.split_ref(args.name)[0])}
        else:
            print(f"[elab] ✗ 未知 provider：{args.name or '(空)'}；"
                  f"用 --from/--git 指定来源，或先 elab pkg index", file=sys.stderr)
            return 2
        want = args.sha256 or (entry or {}).get("sha256")
        res = provider_mod.install(cfg, args.name, sha256=want,
                                   force=args.force, log=silent(args),
                                   **source)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if cmd == "remove":
        try:
            res = provider_mod.remove(cfg, args.name, force=args.force,
                                      log=silent(args))
        except ElabError as exc:
            print(f"[elab] ✗ {exc}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    return 2


# ── lock：回填 / 漂移校验 ─────────────────────────────────────────
def cmd_lock(cfg: Config, args) -> int:
    items = lock_mod.drift(cfg)
    if args.check:
        bad = [i for i in items if not i.get("ok")]
        if args.json:
            print(json.dumps({"ok": not bad, "items": items},
                             ensure_ascii=False, indent=2))
        else:
            for it in bad:
                print(f"  ✗ {it.get('section', '')}.{it['key']}: "
                      f"lock={it['expected']} 实际={it['actual'] or '(未安装)'}")
            print("[elab] ✓ elab.lock.yaml 与已安装版本一致" if not bad
                  else f"[elab] ✗ lock 漂移 {len(bad)} 项")
        return 1 if (bad and args.strict) else 0
    res = lock_mod.write(cfg, log=silent(args))
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


# ── skill：生成 per-chip AI skill ─────────────────────────────────
def cmd_skill(cfg: Config, args) -> int:
    silent = (lambda *a, **k: None) if args.json else print
    if getattr(args, "adapt", False):
        written = skillgen.generate_adapt(cfg, log=silent)
        if args.json:
            print(json.dumps(written, ensure_ascii=False, indent=2))
        else:
            print(f"[elab] 已生成 {len(written)} 份工程适配 skill（内容源自 adapt 探测契约）")
        return 0
    written = skillgen.generate(cfg, project=args.project, chip_ref=args.chip,
                                all_chips=args.all, log=silent)
    if args.json:
        print(json.dumps(written, ensure_ascii=False, indent=2))
    else:
        print(f"[elab] 已生成 {len(written)} 份 per-chip skill（内容源自 chips/*.yaml）")
    return 0


# ── adapt：一键适配 ───────────────────────────────────────────────
def cmd_adapt(cfg: Config, args) -> int:
    """探测 →（可选）写接入文件 →（可选）三绿灯自证。

    退出码约定（供 CI / agent 消费）：
      probe  : 0 = 可适配；1 = T3（无 CMakeLists.txt，需真改造）
      write  : 0 = written/identical；1 = 被拒（未决项）/ differs / hand-edited
      check  : 0 = identical；1 = drift/missing
      verify : 0 = 三绿灯全过
    """
    silent = (lambda *a, **k: None) if args.json else print

    if args.verify:
        rc = _adapt_verify(cfg, args, silent)
        return rc

    res = adapt_mod.run(cfg, path=args.path, name=args.name or "",
                        write_it=args.write, check=args.check,
                        force=args.force, use_provider=not args.no_provider,
                        log=silent)

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("tier") != "T3" else 1

    if res["tier"] == "T3":
        return 1
    if args.check:
        return 0 if (res.get("result") or {}).get("status") == "identical" else 1
    if args.write:
        st = (res.get("result") or {}).get("status")
        return 0 if st in ("written", "identical") else 1
    return 0


def _adapt_verify(cfg: Config, args, log) -> int:
    """适配 → 重载配置 → 三绿灯：doctor --deep + build + guard.untouched。

    这是「适配成功」的可证伪判据：不只看文件写没写出来，
    还要证明①接入声明与环境自洽、②真能编译出 elf、③业务工程一个字节没动。
    """
    probe = adapt_mod.probe_project(cfg, args.path,
                                    use_provider=not getattr(args, "no_provider", False))
    name = args.name or adapt_mod.default_name(probe)

    log(f"{'=' * 62}\n[adapt 1/5] 确定性探测\n{'=' * 62}")
    log(adapt_mod.render_probe(probe))
    if probe.tier == "T3":
        log("\n[adapt] ✗ T3：工程根目录没有 CMakeLists.txt，无法适配")
        return 1

    log(f"\n{'=' * 62}\n[adapt 2/5] 生成接入文件 projects/{name}.yaml\n{'=' * 62}")
    wr = adapt_mod.write(cfg, probe, name=name, force=args.force, log=log)
    if wr["status"] not in ("written", "identical"):
        log(f"[adapt] ✗ 接入文件未就绪（status={wr['status']}）")
        return 1

    # 新增了 projects/*.yaml → 必须重载 Config 才能让 doctor/plan 看到它
    cfg2 = Config(getattr(args, "root", None))
    if name not in cfg2.projects:
        log(f"[adapt] ✗ 重载后仍未发现项目 {name}（检查 {wr['path']} 的 name/root 字段）")
        return 1

    log(f"\n{'=' * 62}\n[adapt 3/5] doctor --deep —— 接入声明 vs 实际编译命令\n{'=' * 62}")
    rep = doctor_mod.run(cfg2, only=name, deep=True)
    log(rep.render())
    if not rep.passed:
        log(f"\n[adapt] ✗ 体检未通过（{len(rep.errors)} 项失败）")
        return 1
    log("[adapt] ✓ 体检通过")

    log(f"\n{'=' * 62}\n[adapt 4/5] build —— 真编译 + 统一产物\n{'=' * 62}")
    plan = plan_for(cfg2, name)
    res = builder.build_project(plan, clean=args.clean, verbose=args.verbose, log=log)
    log(builder.render_summary(res))
    if res["status"] != "ok":
        log(f"\n[adapt] ✗ 构建失败（{res['status']}）")
        return 1

    guard = res.get("guard") or {}
    untouched = guard.get("untouched")

    log(f"\n{'=' * 62}\n[adapt 5/5] 三绿灯判据\n{'=' * 62}")
    def g(ok):
        return "✓" if ok else "✗"
    log(f"  [{g(rep.passed)}] doctor --deep        接入声明与环境自洽")
    log(f"  [{g(res['status'] == 'ok')}] build               产出 {len(res.get('artifacts') or {})} 个产物")
    log(f"  [{g(untouched)}] guard.untouched     业务工程零改动"
        + ("" if untouched is None else
           f"  (+{len(guard.get('added') or [])} -{len(guard.get('removed') or [])}"
           f" ~{len(guard.get('changed') or [])})"))
    if untouched is False:
        log("\n[adapt] ✗ 业务工程被改动了 —— 违背「适配≠改造」，请检查构建是否写了源目录")
        return 1
    log(f"\n[adapt] ✓✓✓ 三绿灯达成：{name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
