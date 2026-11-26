# 验收：YMODEM 真板 OTA + RTT 接入 serialmon

> 日期：2026-11-26
> 硬件：STM32F411CEU6（512K Flash）+ DAPLink（CMSIS-DAP，虚拟串口 COM10）
> 代码：
> - 固件 `components/ota/core/ota_ymodem.c/.h`（新增）、`components/ota/core/ota_boot_flow.c`、
>   `components/ota/port/stm32f4/ota_flash_hal.c`
> - 主机 `services/elab/serialtransport.py`、`services/elab/serialmon.py`、
>   `services/elab/rtt.py`、`services/elab/debugsession.py`、`services/elab/__main__.py`、
>   `cockpit/server.py`
> 测试：`tests/test_transport_rtt.py`（新增 9 例）+ 全量 `832 passed, 2 skipped`
> 结论一句话：**YMODEM 真板 OTA 闭环跑通（逐字节可验）；`transport=rtt` 全链路已可用；
> 真板 RTT 的"固件写→主机读"仍缺固件，如实记为缺口。**

---

## 1. 结论先行

| 项 | 结论 | 证据强度 |
|---|---|---|
| YMODEM 真板 OTA | **通过**：43.3 KB / 44 包 / 0 重发 / 8.513s ≈ 5.1 KB/s，回读与源文件 `cmp` 一致 | E1（真板 + 逐字节比对） |
| 双槽 bank 记录 / 状态字落盘 | **通过**：`0x0800A000` 起 5 字记录 CRC 合法、`0x08008000` = `0xA5A5A5A0` | E1（真板 dump + CRC 复算） |
| 升级后 APP 运行 | **通过**：`pc=0x080155d4` 在槽 A 内，串口 `[alive] tick=11015` 与波形持续输出 | E1 |
| `transport=rtt` 接进 serialmon | **通过**：解析 → 开户 → 会话 → 行投影 / 解码 / 波形 / 触发 / 录制全部复用 | E2（离线镜像 + 活源双路径 + 9 例单测） |
| 真板 RTT **宿主侧**读取通路 | **通过**：RAM 里手工摆控制块，`elab rtt find/tail` 读出 14 字节逐字节一致 | E1（真板取证脚本） |
| 真板 RTT **固件侧**写入 | **未通**：`411.elf` 无 `_SEGGER_RTT` 符号、RAM 扫描 0 命中 | —（缺口，见 §6） |

**本轮抓出并修掉 6 个真实缺陷**（全部只在真板/真数据上暴露，单测发现不了），见 §3。

---

## 2. YMODEM 真板闭环：完整证据链

### 2.1 一次完整升级的实录

```text
$ elab flash -p f411_boot            # boot 25,172 B / 32K (76.8%)
       ** Programming Finished **
       ** Verified OK **
$ elab xfer send -p stm32f411ceu6 --port COM10 --file .work/stm32f411ceu6/411.bin
[elab] COM10 @ 115200 8N1  协议 ymodem
[elab]   发送 411.bin（44320 字节）
[elab] 411.bin  100%  44320/44320 字节  包 #44
[elab] 发送 ymodem：1 个文件、43.3 KB，44 包（重发 0，坏包 0），8.513s ≈ 5.1 KB/s
[elab]   411.bin  43.3 KB  sha=5ea443f23735fc02
```

设备侧（同一次会话）：

```text
=== Bootloader Ready ===
Press KEY or send "!!!!!" within 2s to enter upgrade mode...
(or start a YMODEM send now; boot is inviting)
=== YMODEM receive (target 0x08010000, cap 192K) ===
=== YMODEM done: 411.bin, 44320 bytes, CRC32 0x48004DD3 ===
Bank: active=0 pending=none (YMODEM direct-write, no rollback)
Reset to run APP.
```

### 2.2 回读比对（不靠"看起来成功"）

```text
$ openocd -c "dump_image .work/chk_slotA2.bin 0x08010000 44320"
$ cmp .work/chk_slotA2.bin .work/stm32f411ceu6/411.bin && echo IDENTICAL
IDENTICAL
$ sha256sum .work/chk_slotA2.bin .work/stm32f411ceu6/411.bin
5ea443f23735fc02c970e54b2434d3af07c2f54077a1c799027e0c98c4242b6c  .work/chk_slotA2.bin
5ea443f23735fc02c970e54b2434d3af07c2f54077a1c799027e0c98c4242b6c  .work/stm32f411ceu6/411.bin
```

状态与 bank 记录（干净基线，`0x0800A000` 起就是规范 5 字，无历史残留）：

```text
0x08008000: a5a5a5a0 ffffffff ffffffff ffffffff      # 状态字 = STATE_RUNNING
0x0800a000: a5a5a5b0 0000ff00 00000000 00000000 6a2f24e0
            ^magic   ^active=0 ^ver0       ^ver1     ^CRC32（zlib 复算一致）
                     pending=0xFF(NONE) trial=0
```

复位后 APP 运行（槽 A 内），串口持续输出：

```text
0.031,-0.031
[alive] tick=11015
0.062,-0.062
```

---

## 3. 期间抓出并修掉的 6 个真缺陷

| # | 现象 | 根因 | 修法 | 层 |
|---|---|---|---|---|
| 1 | 写完槽 B、复位后仍跑老固件，`pc` 落在 `0x0801xxxx`，串口照常有心跳 —— **"升级成功"是假的** | 一份 bin 只按一个槽地址链接；写进槽 B 后其 Reset 向量仍是绝对的 `0x0801xxxx`，跳过去必然跑回槽 A | YMODEM 改为**直写 ACTIVE 槽**，并加 Reset 向量落范围判据（不通过就当场拒绝并保留旧状态） | 固件 |
| 2 | 传输 100% 但 boot 报 `err=6 (FLASH)`，`written=45056` 而文件只有 44320 | 末包 1024 字节包里的填充被算进"已写字节/CRC" | 按头包声明的 `size` 截断后再写 + 算 CRC | 固件 |
| 3 | `YMODEM done` 已打印，复位后状态区/bank 区仍是 `0xFFFFFFFF` —— 静默丢写 | 大批量 `WritePacket` 后 SR 残留 `PGPERR/PGSERR`，`HAL_FLASH_Program` 入口 `FLASH_WaitForLastOperation` 直接返回错误且**一个字节都不写** | `ProgramWord`/`WritePacket` 每字前 `__HAL_FLASH_CLEAR_FLAG(...)`；`Boot_TryYmodem` 写 bank 记录前再 `ClearFlags()` | 固件 |
| 4 | EOT 阶段主机白等约 20s | boot 等整包超时（3s）才应答，与主机互等 | 改为"先 NAK → 300ms → 无条件 ACK" | 固件 |
| 5 | 带 `--echo` 的发送一跑就卡 2 分钟 | boot 提示语里写了字面 `'C'`，主机把它当邀请，在自己还没进接收循环时发出头包 | 提示语禁用字面 `'C'`（改成 "start a YMODEM send now; boot is inviting"），并写成约束 C40i | 固件 |
| 6 | `elab rtt find` 真板失败：`continue 失败：Cannot execute this command while the selected thread is running` | 目标本来就在跑时 gdb 报错；对"我只想让它继续跑"的调用方这算已达成 | `DebugSession.control("continue")` 对该错误容错 | 主机 |

另外修掉 2 个主机侧小缺陷：

- **`elab rtt tail --max-bytes` 会多给字节**：原来先整批写出再判额度，实测 `--max-bytes 22` 打出 23 字节（末尾多一个缓冲区里的 `0x00`）。改为按剩余额度截断，输出字节数与用户要求严格一致。
- **触发跨批不命中**：RTT 20 ms 轮询会把一行拆进两批，触发按"这一批"匹配就时灵时不灵。`_cap_match_bytes` 改为保留 `len(needle)-1` 字节尾窗做跨批匹配，且跨批命中只产出一条记录（约束 C38m）。

---

## 4. `transport=rtt` 落地（C38a 闭环）

### 4.1 改动面（只加一处实现，不另开分支）

| 文件 | 改动 |
|---|---|
| `services/elab/serialtransport.py` | `KINDS` 增加 `"rtt"`；`Target` 增加 `rtt: dict` 并进 `as_dict()`；`resolve()` 增加 rtt 分支（label=`rtt:<ch>`、`baud=0`、无工程且无 `ram_image` 时**解析期**就报错）；`open()` 转发 `open_rtt`；新增 `attach_rtt()`（CLI 与面板**同一处**定位逻辑）与 `open_rtt()`（造 `Source`+`RttIO`，`on_close` 释放 `DebugSession`） |
| `services/elab/rtt.py` | `RttIO` 增加 `on_close` 回调与 `in_waiting` 属性（缺它读循环会退化成死等满批） |
| `services/elab/serialmon.py` | `open_session(..., rtt=None)`；`_snapshot` 增加 `rtt: {located, needs_halt}`；触发匹配改跨批（§3 末项） |
| `cockpit/server.py` | `action=open` 转发 `rtt`；`capabilities.transports.kinds` 改为从 `serialtransport.KINDS` 读取，并给 rtt 一段 `fields/halt_modes/no_baud` 说明 |
| `tests/test_transport_rtt.py` | 新增 9 例（见 §4.3） |

设计要点：RTT 只提供**字节流**。行投影、解码、波形、触发、录制全在原来的 `serialmon` 路径上跑，
所以"同一段固件输出在串口和 RTT 上得出不同结论"这个风险不存在（C38a）。

### 4.2 真板上的读取方式

```
elab rtt find -p <工程>              → 控制块 @ …（定位方式：ELF 符号 / 指定地址 / RAM 扫描）
elab rtt tail -p <工程> --channel 0
serialmon: transport=rtt             → 同一套波形/触发/录制
```

停核策略沿用 C38k 三态：真板实测**运行态读被 gdb 拒绝 → 自动降级停核轮询**并打印代价说明：

```text
[rtt] 运行态读内存被后端拒绝 → 切到**停核轮询**：每次取一批数据会短暂停核再放开（对时序敏感的控制环有影响）
```

### 4.3 新增用例（9 例，全绿）

| 用例 | 覆盖 |
|---|---|
| `resolve` 报错 | 无 `project` 且无 `ram_image` 时**解析期**报错（不是等到开户才炸） |
| 离线镜像 · 进行 | `ram_image + base` 灌真控制块，读到预置日志 |
| 离线镜像 · 字节环 | 波形管线拿到的字节与源一致 |
| `status.rtt.located` | 会话快照暴露定位结果 |
| capture 布防 | 录制能按触发布防 |
| 活源流式行 | `LiveTarget` 假目标持续写入 → 行投影正确切行 |
| 跨批触发 | 一行被拆两批仍命中，且只产出一条记录 |
| 字节原样进波形 | RTT 字节直接进既有解码/波形链路 |
| capabilities | `transports.kinds` 含 `rtt` 且标 `no_baud` |

---

## 5. 全量回归

```text
$ PYTHONPATH=services python -m pytest tests -q
832 passed, 2 skipped in 32.58s
```

（含新增 9 例；2 个 skip 是既有的环境相关跳过，与本次改动无关。）

---

## 6. 真板 RTT：宿主侧已通，固件侧仍是缺口

### 6.1 缺口（如实）

```text
$ elab rtt find -p stm32f411ceu6
[elab] rtt 未开始：没找到 RTT 控制块 —— ① 固件没链接 RTT（查 _SEGGER_RTT 符号）；…
已试：[{'strategy': 'elf',  'ok': False, 'why': 'ELF 里没有符号 _SEGGER_RTT（411.elf）'},
      {'strategy': 'scan', 'ok': False, 'regions': ['0x20000000+0x20000'], 'hits': []}]
```

即：本仓 F411 的 boot 与 app **都没有链接 SEGGER RTT**，所以真板上没有"固件写 → 主机读"的数据流。
这不是读取通路的问题，是固件侧还没接入（需要按 C38i 保留 SEGGER 版权声明再做）。

### 6.2 把两件事分开验：宿主侧真板取证

`tests/manual/probe_rtt_board.py`（需硬件，手动跑）在目标 RAM 里摆一个符合 SEGGER 规范的
控制块 + up 缓冲，再让 `elab rtt find/tail` 读回来逐字节比对：

```text
$ python tests/manual/probe_rtt_board.py
[1/3] 在 0x2001C000 摆控制块、0x2001C100 放 14 字节探针串…
[2/3] elab rtt find 定位控制块…
      [rtt] 控制块 @ 0x2001c000（定位方式：指定地址，1 up / 0 down，48 字节）
        通道        名称            缓冲        容量      已用    flags
         up[0]     -              0x2001c100 512      14      2
        · 读取方式：停核轮询（已停 2 次）——每次取数会短暂停核
[3/3] elab rtt tail 读回并逐字节比对…
      期望 14 字节: b'RTT-BOARD-OK\r\n'
      实得 14 字节: b'RTT-BOARD-OK\r\n'
[OK] 宿主侧 RTT 读取通路在真板上可用（固件侧仍需链接 SEGGER RTT 才有真实数据）
```

这条证据的含义要说清：**"探针 → 目标 RAM → 控制块解析 → 环形缓冲取值"在真板上是通的**，
唯一缺的是固件侧 `SEGGER_RTT_Write()`。不要把它读成"RTT 在真板上跑通了"。

---

## 7. 未验证 / 限制（如实）

1. **YMODEM 直写 ACTIVE 槽 = 没有回滚资本**：与私有帧协议（走 INACTIVE + 试运行 + 回滚）语义不同。
   YMODEM 没有续传、没有试运行，直写是它唯一诚实的语义，已写进 C40g 与代码注释。
2. **YMODEM 通道只验了单槽场景**：`slots` 双槽配置下走的是 ACTIVE 槽；"给槽 B 一份按槽 B 地址链接的 bin"
   这种用法没做（也不该由 YMODEM 承担）。
3. **RTT 真板吞吐未测**：宿主侧读的是手工摆的静态数据，没有连续流。停核轮询的真实吞吐仍待有 RTT 固件后实测。
4. **RTT 未验证固件版本差异**：以 SEGGER 7.x 的 3/3 通道默认布局为基准。
5. **2 s 邀请窗口偏紧**：真板实测"先起主机再复位"容易错位，可靠做法是"烧录/复位后立刻发"或让主机先进等待态。
   若要给人用得更宽松，可考虑把窗口做成可配（未做）。
6. **`--echo` 只覆盖握手期**：发送阶段的设备回话不在其中（收尾另加 1.5 s 回显）。

---

## 8. 与设计约束的对照

| 约束 | 落在哪 |
|---|---|
| C38a 一条数据通道 | `RttIO` 只做字节；行/解码/波形/触发/录制全在 `serialmon`（§4.1） |
| C38b 三选一 + 回报 | `elab rtt find` 输出定位方式与 `tried`（§6.1 就是失败时的样子） |
| C38d 共享探针会话 | `open_rtt` 把 `DebugSession` 释放挂 `on_close`；烧录与 RTT 不并发 |
| C38k 停核三态 | 真板实测降级并打印代价（§4.2） |
| C38l `transport=rtt` 单源 | 只改 `serialtransport`，`serialmon`/面板都走它 |
| C38m 跨批触发 | `_cap_match_bytes` 尾窗 + 单条记录 |
| C40g 直写 ACTIVE + 向量判据 | `Boot_TryYmodem`（§3 缺陷 1） |
| C40h 末包截断 + 清错误标志 | `ota_ymodem.c` / `ota_flash_hal.c`（§3 缺陷 2、3） |
| C40i 提示语禁字面 `'C'` | `Boot_InviteWindow`（§3 缺陷 5） |

---

## 9. 复现步骤

```bash
# 1) 编译烧录 boot
elab build -p f411_boot && elab flash -p f411_boot

# 2) 烧录后立刻发（boot 的 YMODEM 邀请窗口只有 2s）
elab xfer send -p stm32f411ceu6 --port COM10 --file .work/stm32f411ceu6/411.bin

# 3) 回读校验（不靠"看起来成功"）
openocd -f interface/atlink.cfg -f target/stm32f4x.cfg \
        -c "init" -c "halt" -c "dump_image chk.bin 0x08010000 44320" -c "reset run" -c "shutdown"
cmp chk.bin .work/stm32f411ceu6/411.bin && echo IDENTICAL

# 4) RTT：宿主侧读取通路取证（固件接了 RTT 后可跳过这步）
python tests/manual/probe_rtt_board.py

# 5) RTT 接进 serialmon（离线镜像，无需硬件）
elab rtt find --ram-image ram.bin --base 0x20000000
```

---

## 10. 下一步

1. **固件侧接入 RTT**：按 C38i 保留 SEGGER 声明，先给 boot 加一路 `terminal` 通道，再量 `--halt auto`
   是否降级、降级后真实吞吐 —— 那时 §7.3 才能销账。
2. **2 s 窗口可配**：`OTA_YMODEM_WINDOW_MS` 编译期常量，产线脚本可调大。
3. YMODEM 的 `--echo` 覆盖到发送阶段（现在只到握手期）。
