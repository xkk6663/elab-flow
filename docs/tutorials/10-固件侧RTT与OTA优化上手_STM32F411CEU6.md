# 固件侧 RTT 与 OTA 优化上手教程（STM32F411CEU6 实机）

> 日期：2026-11-26　硬件：STM32F411CEU6 + DAPLink（SWD 调试线 + 虚拟串口 COM10）  
> 前置阅读：[07-串口面板使用](07-串口面板使用.md)、[06-CLI终端闭环上手](06-CLI终端闭环上手.md)  
> 深入阅读：`docs/reports/验收_固件侧RTT与OTA优化_2026-11-26.md`（全部证据与数据）  
> 本文所有终端截图的**文字内容逐字来自实跑记录**；驾驶舱截图为**实机采集**。

---

## 0. 一句话看懂

| 你要做的事            | 用什么                  | 一步到位的命令                          |
| ---------------- | -------------------- | -------------------------------- |
| 不占串口看日志、发命令      | **固件侧 RTT**（本轮新增）    | `elab rtt tail -p stm32f411ceu6` |
| 远程升级固件           | **YMODEM + 回读校验**    | `elab xfer send …`               |
| 让板子"随时可升级"       | **RTT 邮筒 → 60s 长等待** | `elab rtt send "ota"`            |
| 在驾驶舱里看 RTT 日志/波形 | **transport=rtt**    | 串口面板传输方式选 `rtt`                  |

本轮三项优化的实测成绩：

| 指标               | 修前                   | 修后                            |
| ---------------- | -------------------- | ----------------------------- |
| YMODEM 49 包总耗时   | 9.36 s               | **5.64 s（8.6 KB/s，线上极限 77%）** |
| ACK 延迟 p50       | 127.7 ms             | **56.7 ms**                   |
| `elab rtt` 单条命令  | 30.5 s               | **3.2 s**                     |
| "传完了"能否证明"片子里对了" | **不能**（截断到 70% 仍报成功） | **能**（写后回读 CRC32）             |

---

## 1. 三步准备（真机）

1. 板子插 DAPLink：SWD 口接调试线（RTT/烧录/调试走它），虚拟串口 COM10 留给 YMODEM 与心跳。
2. 构建 + 烧录（boot 与 APP 一起）：

```bash
PYTHONPATH=services python -m elab build -p stm32f411ceu6
PYTHONPATH=services python -m elab flash  -p stm32f411ceu6
```

1. 确认 RTT 活着（< 4 秒）：

```bash
PYTHONPATH=services python -m elab rtt tail -p stm32f411ceu6 --duration 1
```

看到 `[alive] tick=…` 就说明固件侧 RTT 已经在工作。

---

## 2. 第一眼：驾驶舱里的 RTT

打开驾驶舱（双击 `cockpit.cmd`，或 `http://127.0.0.1:8333/`），选中工程 `stm32f411ceu6`。  
运行面板会给出整条链路的体检结果——上一轮真板闭环的记录全部是绿灯：

![驾驶舱运行面板：体检/编译/烧录/调试校验/串口闭环全绿](assets/rtt-ota/cockpit_run.png)

串口面板把「连接方式」切到 **rtt**（下拉里有这一项，来自服务端能力自描述，前端不写死），  
点「打开监视」——日志立刻从调试线流出来，**COM10 一个字节都不占**：

![串口面板 transport=rtt：\[alive\] 心跳以 1Hz 持续流入](assets/rtt-ota/cockpit_rtt_log.png)

状态栏 `监视中：rtt:0@0 · 已收 99 行 / 4 批` 里的 `rtt:0` 就是 RTT 的 up[0]（log 通道）。

---

## 3. 固件侧 RTT 是怎么工作的

### 3.1 一块固定地址的 RAM

三份链接脚本把 RAM 从 128K 缩到 124K，尾部 4K 固定给 RTT 控制块。  
**boot 和 APP 用同一个地址**，所以主机从头到尾盯一块 RAM 就够了：

![RTT 控制块内存布局：控制块/两路上行/一路下行/统计/启动邮筒](assets/rtt-ota/svg_rtt_layout.svg)

关键坑（C38n）：链接脚本里必须用**直接赋值** `_SEGGER_RTT = ORIGIN(RAM) + LENGTH(RAM);`，  
不能用 `PROVIDE` —— `PROVIDE` 只在符号被 C 代码引用时才进符号表，而控制块走绝对地址、  
没有 C 代码引用它，符号会整个消失，`elab rtt find` 就会报"ELF 里没有符号"。

### 3.2 boot → APP 日志连续不断线

复位会清变量，但**不清 RAM**。`ElabRtt_Init()` 幂等：发现上一级固件已经建好了**同构**控制块，  
就沿用它的 WrOff/RdOff，只刷新名字指针。于是"boot 升级过程 → 跳 APP"在主机侧是一段连续日志：

![boot 与 APP 共用控制块，主机读到连续日志](assets/rtt-ota/svg_boot_handoff.svg)

`elab rtt find` 看到的三路通道（真板实录）：

![CLI：rtt find 定位控制块与通道](assets/rtt-ota/t_find.png)

`rtt tail` 读到的 boot 段 + APP 段（`jumping to APP...` 紧跟 `[alive]`，就是 3.2 的证据）：

![CLI：rtt tail 连续日志](assets/rtt-ota/t_tail.png)

### 3.3 不止看日志：还能发命令

下行通道 down[0]（256B）是主机写、固件读。固件里的 `ElabRtt_Poll()` 在主循环/任务里轮询，

|                                                 |                       |
| ----------------------------------------------- | --------------------- |
| 收到一行就先提交读指针、再分发给业务钩子（`info` / `stat` / \`led on | off`/`reset`/`ota\`）： |

![CLI：rtt send info 的回包](assets/rtt-ota/t_info.png)

"先提交读指针再执行回调"这条规矩（C38o）是本轮用真板抓出来的血泪教训，见 §5.2。

---

## 4. 用 RTT 触发一次完整 OTA

### 4.1 全链路一张图

![OTA 全链路：RTT 触发 → 邮筒 → 60s 长等待 → YMODEM → 回读校验 → APP 复活](assets/rtt-ota/svg_ota_flow.svg)

### 4.2 触发：不再跟 2 秒窗口赛跑

老办法是"上电后 2 秒内按下 KEY 或敲 `!!!!!`"——人手抢不过这个窗口。  
新办法是让 APP 写一个 RAM 邮筒（`0x2001FFF0` = `'BOOT'+'YMOD'`）再复位，  
boot 起来读到邮筒就进 **60 秒长等待**，见到第一个数据包立即结束窗口（加长无代价）：

```bash
PYTHONPATH=services python -m elab rtt send -p stm32f411ceu6 "ota"
#   或（不依赖 APP 在跑，直接 SWD 写邮筒 + 复位）：
python tests/manual/open_boot_window.py
```

串口上会出现 `RTT request: long YMODEM listen for 60s (no need to race the window)`。

### 4.3 传输与回读校验

```bash
PYTHONPATH=services python -m elab xfer send -p stm32f411ceu6 --port COM10 \
    --file .work/stm32f411ceu6/411.bin
```

![CLI：xfer send 结果（49 包 5.643s ≈ 8.6 KB/s）](assets/rtt-ota/t_xfer.png)

传输完成后 **boot 会把目标区读回来重算 CRC32**（C40j）——这是"传完了"与"片子里对了"  
的区别所在，截断这类事故从此必被抓：

![boot 侧日志：verified=1 + readback CRC](assets/rtt-ota/t_bootlog.png)

### 4.4 验收三件套（不靠固件自述）

```bash
# ① RTT 看 verified=1
PYTHONPATH=services python -m elab rtt tail -p stm32f411ceu6 --duration 1
# ② 串口闭环判据（项目自带，不挑人眼）
PYTHONPATH=services python -m elab monitor -p stm32f411ceu6 --port COM10 --seconds 5
# ③ dump 逐字节比对（tests/manual/probe_rtt_board.py 同族的取证脚本）
```

![CLI：monitor 串口闭环 OK](assets/rtt-ota/t_monitor.png)

### 4.5 驾驶舱里看 RTT 波形（不占串口）

APP 的 100Hz 正弦同时进串口与 RTT evt 通道。在驾驶舱里：  
**串口面板 → 传输方式 rtt → 打开监视 → 视图切「波形」→ 解码器选 FireWater**。

![驾驶舱波形视图：RTT 通道1 的双通道正弦（170 帧 · 2 通道 · 跳过 1）](assets/rtt-ota/cockpit_wave_closeup.png)

> 注：当前面板 UI 还没暴露"RTT 通道号"输入框（服务端参数已支持 `rtt:{channel:1}`）；  
> 通道 0 里刻意**没有**波形行——设计上波形走 evt 通道，log 通道留给纯日志（避免撕裂行混进日志）。  
> UI 补上通道下拉之前，驾驶舱看波形用串口路（见教程 07），本图经服务端参数直开通道 1 实机采集。



---

## 5. 这轮修了什么：三个事故复盘

### 5.1 最危险的：YMODEM 静默截断，三层全报成功

![截断事故：70.3% 写入 + HardFault 取证 + 三层假成功](assets/rtt-ota/svg_bug_truncation.svg)

- 根因一：串口 RX 缓冲 1024B **小于一个 YMODEM-1K 包（1029B）**，DMA 在包中途绕回，读出错位字节流 → **8192**（C40l）。
- 根因二：CRC 失败后只发 NAK 不清 RX，残渣让重发永远错位 → NAK 前 `flush_rx()`（C40m）。
- 兜底：写后回读 CRC32（C40j）——前两条防复发，这一条保证**就算复发也被当场抓住**。

### 5.2 ota 命令被永久重放：一次复位 = 一次重投递

![命令重放 bug：修前死循环 vs 修后先提交读指针](assets/rtt-ota/svg_bug_replay.svg)

实测症状是设备在"APP 消费 ota → 复位 → boot 长等待 → 跳 APP → 又消费 ota"之间空转，  
**任何一次传输都会被下一次复位打断**。修法只有一行：先 `RdOff = rd` 再 `handle_line()`。  
所有"执行后可能不回来"的命令（`reset` / `ota`）都必须走这个顺序。

### 5.3 吞吐只有一半：read(n) 的语义坑

![吞吐对比：5.1 → 8.6 KB/s](assets/rtt-ota/svg_thruput.svg)

ACK 延迟分布极窄（121–129ms）像"固定等待"——因为发完一包只等 1 字节 ACK，  
而 `Chan._fill()` 用 `read(512)` 去取，pyserial 语义是"凑满 512 或超时"。  
**先问 `in_waiting` 再读**（C40k），p50 从 127.7ms 降到 56.7ms。  
同一条教训 modbus 侧早就踩过——这次写进了约束，防止第三次交学费。

### 5.4 顺手：rtt 命令秒级化

![耗时分解：30.5s → 3.2s](assets/rtt-ota/svg_speedup.svg)

两个"白等"：attach 会话还在等一个永不命中的 `main` 断点（15s ×2）；  
停核后又补等一个永远不会变的 stop_seq（2s ×5）。修完 `rtt tail` 30.5s → 3.17s。

---

## 6. 逐条复现清单

```bash
# 1) 构建 + 烧录
PYTHONPATH=services python -m elab build -p stm32f411ceu6
PYTHONPATH=services python -m elab flash  -p stm32f411ceu6

# 2) RTT 体检（<4s）
PYTHONPATH=services python -m elab rtt find -p stm32f411ceu6
PYTHONPATH=services python -m elab rtt tail -p stm32f411ceu6 --duration 1

# 3) 双向命令
PYTHONPATH=services python -m elab rtt send -p stm32f411ceu6 "info"
PYTHONPATH=services python -m elab rtt send -p stm32f411ceu6 "led on"

# 4) 让板子进 60s 长等待（两种入口等价）
PYTHONPATH=services python -m elab rtt send -p stm32f411ceu6 "ota"
#   或：python tests/manual/open_boot_window.py

# 5) 传输（预期 ~5.6s / 8.6 KB/s，0 重发）
PYTHONPATH=services python -m elab xfer send -p stm32f411ceu6 --port COM10 \
    --file .work/stm32f411ceu6/411.bin

# 6) 验收
PYTHONPATH=services python -m elab rtt tail -p stm32f411ceu6 --duration 1    # verified=1
PYTHONPATH=services python -m elab monitor -p stm32f411ceu6 --port COM10 --seconds 5
# 吞吐归因工具（把"主机写"与"设备应答"分开计时）：
python tests/manual/probe_ymodem_ack.py COM10 .work/stm32f411ceu6/411.bin
```

---

## 7. 常见问题

**Q：`rtt tail` 开头打印"运行态读被后端拒绝 → 切到停核轮询"，是故障吗？**  
不是。openocd 的 CMSIS-DAP 不支持后台内存访问，停核轮询是如实声明的代价（L6）。  
对时序敏感的控制环请用串口采集波形。

**Q：传输完想看 boot 段日志，读到的是 `[alive]` 心跳？**  
RTT log 缓冲 2048B 是**丢新**环形，[alive] 心跳会把 boot 段挤出去（L2）。  
想看某次传输的完整日志，**传输后立刻** `rtt tail`，或先 `log off` 只留关键行。

**Q：`stat` 里 `evt_ovf` 数字巨大？**  
evt 通道 1024B，100Hz 波形**必然溢出**——"满则丢新、不覆盖未读"是设计行为，  
宁可丢也不让主机读到撕裂行（L1）。要长期抓波形请走串口或加大 `ELAB_RTT_UP1_SZ`。

**Q：固件里 `ElabRtt_Printf` 打不出小数？**  
刻意为之（L3）：boot 32K 分区里 `vsnprintf` 一个函数吃 5KB。只支持  
`%s %c %u %d %x %X` + 宽度/补零，小数请自行放大成整数再打。

**Q：boot 编出来 90%+？**  
boot 必须 `-Os`（L4）。`-O0` 会到 97%，`projects/f411_boot.yaml` 里已注明。

**Q：30s 窗口来不及起传输？**  
窗口现在是 60s（`OTA_BOOT_YMODEM_WAIT_MS`，C40n）；见到数据包立即结束，加长无代价。  
另外两条入口别混用：`rtt send "ota"` 自身 ~5s，人再切命令起 `xfer send` 要留量。

**Q：YMODEM 还能再快吗？**  
波特率 115200 下 8.6 KB/s = 线上极限 77%，剩下是每包 ~18ms 停等往返（L5）。  
再快要上 230400 或换 YMODEM-g（无停等）——不在本轮范围。
