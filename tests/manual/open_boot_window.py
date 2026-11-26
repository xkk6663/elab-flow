"""真板手工脚本：用调试器写 RTT 启动邮筒 + 复位，让 boot 进 YMODEM 长等待。

为什么需要它（与 `elab rtt send "ota"` 的分工）
----------------------------------------------
`elab rtt send "ota"` 是**产品路径**：要 APP 在跑、要 openocd attach、要等回显。
它证明的是"人有办法让板子进接收态"。

本脚本是**测试路径**：直接对 RAM 里的邮筒（`ELAB_RTT_BASE + 0xFF0`）写
`'BOOT'` + `'YMOD'` 再复位，一次 openocd 调用完成，不走 gdb 会话、不依赖 APP 是否还活着。
用途有两个：

1. **验邮筒协议本身**（boot 上电第一件事就是读它，见 `oauth_boot_flow.c` 的
   `Boot_TakeRttRequest`）—— 不经过任何上层代码，纯契约；
2. **做可重复的 YMODEM 计时/吞吐实验**（配 `probe_ymodem_ack.py`）：窗口确定、
   起点干净，不受"人手切终端"的抖动影响。

用法
----
    python tests/manual/open_boot_window.py                # 默认 stm32f411ceu6
    python tests/manual/open_boot_window.py --project xxx --mailbox 0x2001FFF0

然后用 `elab xfer send` 发文件（窗口 60s，收到第一个 SOH/STX 立刻结束）：

    PYTHONPATH=services python -m elab xfer send -p stm32f411ceu6 --port COM10 \
        --file .work/stm32f411ceu6/411.bin

⚠ 邮筒在 RAM 里：**复位保留、掉电丢**。别拿它当"下次开机也进升级"的开关。
⚠ 写之前必须 halt：目标在跑的时候写 RAM 会被它的 memcpy 覆盖掉，表现是"偶发不生效"。
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services"))

from elab.config import Config                                   # noqa: E402
from elab.flash import _openocd_argv                             # noqa: E402
from elab.plan import plan_for                                   # noqa: E402

#: 与 components/rtt/core/elab_rtt.h 的常量一致
MB_MAGIC = 0x424F4F54        # 'BOOT'
MB_YMODEM = 0x594D4F44       # 'YMOD'


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="写 RTT 邮筒让 boot 进 YMODEM 长等待")
    ap.add_argument("-p", "--project", default="stm32f411ceu6")
    ap.add_argument("--mailbox", default="0x2001FFF0",
                    help="邮筒地址（ELAB_RTT_BASE + 0xFF0）")
    ap.add_argument("--dry-run", action="store_true", help="只打印 openocd 命令")
    args = ap.parse_args(argv)

    mb = int(str(args.mailbox), 0)
    plan = plan_for(Config(None), args.project)
    cmds = [
        "init",
        "halt",                                       # 跑着写会被覆盖
        f"mww 0x{mb + 4:08X} 0x{MB_YMODEM:08X}",      # 先写值
        f"mww 0x{mb:08X} 0x{MB_MAGIC:08X}",           # 再发布 magic
        "reset run",
        "shutdown",
    ]
    argv_ocd = _openocd_argv(plan, cmds)
    if args.dry_run:
        print(" ".join(f'"{a}"' if " " in a else a for a in argv_ocd))
        return 0

    p = subprocess.run(argv_ocd, capture_output=True, text=True, timeout=90)
    out = (p.stderr or "") + (p.stdout or "")
    bad = [ln for ln in out.splitlines() if "Error" in ln]
    if bad:
        print("\n".join(bad), file=sys.stderr)
        return 1
    print(f"[win] 邮筒 0x{mb:08X} 已置位 'BOOT'/'YMOD'，已复位 → boot 进 60s 长等待")
    print("[win] 现在可以用 elab xfer send 发文件（首个数据包到达即刻结束等待）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
