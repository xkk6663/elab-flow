"""真板 RTT 读取通路自检（手动，需硬件 + 探针，不进 CI）。

## 它验证什么、不验证什么

「RTT 能不能用」有两个独立环节：

  ① **宿主侧读取通路**：探针 → 目标 RAM → 找到控制块 → 按 SEGGER 环形缓冲取字节
  ② **固件侧写入**：固件里链接 SEGGER RTT 并 `SEGGER_RTT_Write()`

本脚本验的是 ①：往目标 RAM 里**手工摆一个符合 SEGGER 规范的控制块 + up 缓冲**，
再让 `elab rtt find/tail` 读回来，逐字节比对。

这样做的意义：当固件还没接入 RTT（本仓 STM32F411 实测 `411.elf` 里没有
`_SEGGER_RTT` 符号、RAM 里也扫不到控制块）时，仍能把「宿主能不能读」和
「固件有没有写」两件事分开判定。报告里不会把 ① 通过说成「RTT 在真板上跑通」——
② 需要固件配合，本脚本不提供假成功的错觉。

## 用法

    python tests/manual/probe_rtt_board.py                    # 默认 COM 无关，走调试线
    python tests/manual/probe_rtt_board.py -p stm32f411ceu6
    python tests/manual/probe_rtt_board.py --addr 0x2001C000 --payload "HELLO"

## 注意

- RAM 地址要避开正在运行的 APP 的 bss/堆/栈。默认 0x2001C000（128K RAM 里距栈顶
  16K 处），实测 F411 APP 不会踩到；若换工程请自行调整。
- 目标必须**在跑或已 halt 都能读**：`elab rtt` 会先试运行态读，被拒则自动切停核轮询。
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services"))

from elab._yaml import load_file  # noqa: E402  （elab 自带极简 YAML 解析，不依赖 PyYAML）

CB_ADDR = 0x2001C000        # 控制块
BUF_ADDR = 0x2001C100       # up[0] 缓冲
BUF_SIZE = 0x200            # 512 字节（与 SEGGER 例程常用值一致）
FLAGS = 2                   # SEGGER_RTT_MODE_NO_BLOCK_SKIP

# acID = "SEGGER RTT\0" 的前 12 字节 + 4 个 0 填充，按小端拆成 4 个字
ACID_WORDS = (0x47474553, 0x52205245, 0x00005454, 0x00000000)


def _host_openocd() -> tuple[str, str, str, str]:
    """从 elab.host.yaml / 芯片包取 openocd 路径、脚本目录、interface 与 target cfg。"""
    host = load_file(ROOT / "elab.host.yaml")
    tools = host["tools"]["openocd"]
    probes = host["probes"]
    probe = probes["list"][probes.get("default") or "atlink"]
    iface = probe.get("interface_cfg") or f"interface/{probe['backend']}.cfg"
    return tools["path"], tools["scripts"], iface, ""


def _chip_target(project: str) -> str:
    """从 projects/<name>.yaml 找 chip，再取 chips yaml 的 openocd_target。"""
    proj = load_file(ROOT / "projects" / f"{project}.yaml")
    chip_ref = str(proj["chip"])                      # 形如 st/stm32f411ceux
    vendor, name = chip_ref.split("/", 1)
    for base in ("packs/installed", "packs/official"):
        p = ROOT / base / vendor / "stm32" / "chips" / f"{name}.yaml"
        if p.exists():
            chip = load_file(p)
            return str(chip["debug"]["openocd_target"])
    raise SystemExit(f"找不到芯片包：{chip_ref}")


def _words(payload: bytes) -> list[int]:
    """把 payload 补齐到 4 字节倍数，按小端拆成 32 位字（openocd mww 用）。"""
    pad = (-len(payload)) % 4
    data = payload + b"\x00" * pad
    return [int.from_bytes(data[i:i + 4], "little") for i in range(0, len(data), 4)]


def _openocd_cmds(payload: bytes) -> list[str]:
    w = [f"mww 0x{CB_ADDR + i * 4:08X} 0x{v:08X}" for i, v in enumerate(ACID_WORDS)]
    w += [
        f"mww 0x{CB_ADDR + 0x10:08X} 0x00000001",        # MaxNumUpBuffers
        f"mww 0x{CB_ADDR + 0x14:08X} 0x00000000",        # MaxNumDownBuffers
        f"mww 0x{CB_ADDR + 0x18:08X} 0x00000000",        # aUp[0].sName = 0
        f"mww 0x{CB_ADDR + 0x1C:08X} 0x{BUF_ADDR:08X}",  # aUp[0].pBuffer
        f"mww 0x{CB_ADDR + 0x20:08X} 0x{BUF_SIZE:08X}",  # aUp[0].Size
        f"mww 0x{CB_ADDR + 0x24:08X} 0x{len(payload):08X}",  # aUp[0].WrOff
        f"mww 0x{CB_ADDR + 0x28:08X} 0x00000000",        # aUp[0].RdOff
        f"mww 0x{CB_ADDR + 0x2C:08X} 0x{FLAGS:08X}",     # aUp[0].Flags
    ]
    w += [f"mww 0x{BUF_ADDR + i * 4:08X} 0x{v:08X}" for i, v in enumerate(_words(payload))]
    return w


def main() -> int:
    ap = argparse.ArgumentParser(description="真板 RTT 读取通路自检")
    ap.add_argument("-p", "--project", default="stm32f411ceu6")
    ap.add_argument("--addr", default=f"0x{CB_ADDR:X}", help="控制块地址（hex）")
    ap.add_argument("--payload", default="RTT-BOARD-OK\\r\\n",
                    help="要摆进缓冲的探针串（支持 \\\\r \\\\n 转义）")
    args = ap.parse_args()

    payload = args.payload.encode().decode("unicode_escape").encode("latin-1")
    if len(payload) > BUF_SIZE:
        raise SystemExit(f"探针串 {len(payload)} 字节超过缓冲 {BUF_SIZE}")

    oc, scripts, iface, _ = _host_openocd()
    target = _chip_target(args.project)

    argv = [oc, "-s", scripts, "-f", iface, "-f", target, "-c", "init", "-c", "halt"]
    for c in _openocd_cmds(payload):
        argv += ["-c", c]
    argv += ["-c", "resume", "-c", "shutdown"]

    print(f"[1/3] 在 0x{CB_ADDR:08X} 摆控制块、0x{BUF_ADDR:08X} 放 {len(payload)} 字节探针串…")
    r = subprocess.run(argv, capture_output=True, text=True,
                       errors="replace", timeout=60)
    if r.returncode != 0:
        print(r.stdout[-2000:], r.stderr[-2000:], sep="\n")
        return 1

    print(f"[2/3] elab rtt find 定位控制块…")
    env = dict(os.environ, PYTHONPATH=str(ROOT / "services"))
    f = subprocess.run([sys.executable, "-m", "elab", "rtt", "find",
                        "-p", args.project, "--addr", args.addr],
                       capture_output=True, text=True, errors="replace",
                       env=env, timeout=120)
    for line in f.stdout.splitlines():
        if line.startswith("[rtt]") or line.startswith("  "):
            print("      " + line)
    if f.returncode != 0:
        print(f.stderr[-2000:])
        return 1

    print(f"[3/3] elab rtt tail 读回并逐字节比对…")
    with tempfile.TemporaryDirectory() as td:
        rec = Path(td) / "rtt.bin"
        t = subprocess.run([sys.executable, "-m", "elab", "rtt", "tail",
                            "-p", args.project, "--addr", args.addr,
                            "--max-bytes", str(len(payload)),
                            "--duration", "6", "--record", str(rec)],
                           capture_output=True, text=True, errors="replace",
                           env=env, timeout=120)
        got = rec.read_bytes() if rec.exists() else b""
        if t.returncode != 0:
            print(t.stdout[-2000:], t.stderr[-2000:], sep="\n")
            return 1

    print(f"      期望 {len(payload)} 字节: {payload!r}")
    print(f"      实得 {len(got)} 字节: {got!r}")
    if got != payload:
        print("[FAIL] 读回内容与写入不一致 —— 控制块可能被运行中的 APP 覆盖，换个地址重试")
        return 1

    print("[OK] 宿主侧 RTT 读取通路在真板上可用（固件侧仍需链接 SEGGER RTT 才有真实数据）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
