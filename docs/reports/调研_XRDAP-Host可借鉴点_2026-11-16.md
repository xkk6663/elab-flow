# XRDAP-Host 源码调研：可借鉴点与落地建议

- 调研日期：2026-11-16
- 对象：<https://github.com/Jiu-xiao/XRDAP-Host>（Rust，Apache-2.0，v0.6.4）
- 对照对象：本仓 `services/elab/**` + `cockpit/**` + `packages/dsh-elab-cockpit/**`
- 结论性质：只做源码阅读与能力判定，**未改动任何代码**

---

## 0. 一句话结论

它和我们的重合面是「上位机调试工具」，但**技术路线不同**：它走「自制探针 + 自研 DWARF + 裸总线访问」，我们走「通用 CMSIS-DAP + gdb MI + 串口帧协议」。
所以**代码不宜照搬，设计应当大量借用**——尤其三件我们明显缺的东西：

1. **采样跟不跟得上的「归因二分 + 可执行建议」**（我们有数字没结论）
2. **非阻塞数据通道的正确做法**（数据不驱动重绘、采样循环里泵命令队列）
3. **无硬件模拟器 + 故障注入**（我们的调试侧至今是「真机 or 纯函数单测」二选一）

---

## 1. 对象事实卡

| 项 | 值 |
|---|---|
| 语言 / 规模 | Rust，workspace 三 crate；源码约 300 KB（库 ~200 KB + 工具层 ~150 KB） |
| 许可 | Apache-2.0（与本仓 v4.0.0 起一致，可参考移植，需在 `NOTICE` 注明归属） |
| 活跃度 | 2026-10-19 建仓，2026-11-12 最后推送，7 stars，0 open issue |
| 形态 | **单个可执行文件双模态**：不带参数 → GUI（egui/eframe）；带参数 → CLI（clap） |
| 依赖 | 无图表库，`egui_plot` 自绘；无 gdb/openocd 依赖 |
| 配套 | 自制探针固件 XRDAP-ESP / F103C8 / CH32；协议文档在 XRDAP-Core 仓 |
| 测试 | 全链路无硬件：`xrdap-sim` 模拟探针 + 目标，TCP 提供与真探针**相同的帧格式** |

crate 划分：

```
xrdap/        Rust 库：传输、协议、变量解析、采样、共享（可被第三方依赖）
xrdap-tool/   CLI(src/cli/) + GUI(src/gui/) 两个前端，共用库
xrdap-sim/    测试用探针模拟器，仅作 dev-dependency，不随库发布
```

---

## 2. 它的架构与最值得看的模块

| 模块 | 职责 | 为何值得看 |
|---|---|---|
| `xrdap/src/watch.rs` | 探针端采样的 host 侧：SUB_START / SUB_READ 循环 / **时钟对齐** / **lag 归因** | 全场信息密度最高的一个文件 |
| `xrdap/src/raw/vendor/mod.rs` | 厂商协议 0x80–0x86 编解码、**相位分配**、帧解码 | 相位算法与紧凑帧 |
| `xrdap/src/raw/frame.rs` | 串口 / TCP 帧（`"DAP\0"` + 长度 + 类型） | 与我们的 `serialframes` 同层，可对照 |
| `xrdap/src/dap.rs` | `Probe`：请求响应配对、CMSIS-DAP 命令、ADIv5 初始化 | 请求/响应配对与超时语义 |
| `xrdap/src/expr` + `types.rs` + `elf.rs` | 变量表达式、类型系统、DWARF 解析（各 30 KB 级） | **不建议抄**，但表达式语法值得抄 |
| `xrdap/src/share/` | USB/IP 设备模拟 + OpenOCD `cmsis-dap backend tcp` 服务端 | 所有权契约的范本 |
| `xrdap-tool/src/gui/worker.rs` | 后台线程独占探针，命令通道 + 事件通道 | **采样循环里泵命令队列**的正解 |
| `xrdap-tool/src/gui/series.rs` | 曲线数据：按时间保留窗口 + **按像素 min/max 抽稀** | 可直接移植的算法 |
| `xrdap-tool/src/gui/plot.rs` | 1–4 张图、联动时间轴、A/B 游标、归一化 | 交互设计 |
| `xrdap-sim/src/lib.rs`（44 KB 单文件） | 模拟 CMSIS-DAP / DP / SCS / 目标内存 / 采样定时 / 故障注入 | 无硬件测试的范本 |

---

## 3. 能力对照表

| 能力 | XRDAP-Host | elab-flow 现状 | 判定 |
|---|---|---|---|
| 按变量名**读** | 自研 DWARF，任意时刻可读（内核在跑也行） | gdb `-data-evaluate-expression`，**必须停止态**（`debugsession.py:711` 附近、`_require_stopped`） | 有但弱 |
| 按变量名**写** | `motor.kp=1.5`，写完读回 | 只有裸地址 + hex（`debugsession.py:1235 write_memory`） | **缺** |
| globals / statics 浏览 | 有，含命名空间、类静态、函数内 static | 只有 locals/args（`debugsession.py:711`） | **缺** |
| 变量表达式语法 | `a.b`、`m[1].p->out`、`*p`、`(uint32_t***)p`、`0x20000010:u32` | **已有**：`watch_add()` 不校验形状，原样交给 `-data-evaluate-expression`（`_mi_expr` 只做 MI 转义）。地址+类型那类走 `target=memory` | 已有，只缺「一次性求值不落盘」入口 |
| 周期采样归属 | **探针侧**定时，周期与链路 RTT 解耦 | 固件自己发帧（目标侧），PC 侧事件驱动读 | 路线等价、配置权不同 |
| 采样配置 | host 下发「周期+变量表+分频+相位」 | 写死在固件里，host 不能配 | **缺** |
| 分频 / 相位错开 | 有，`assign_phases` 自动摊平每拍字节数 | 无（`serialwidgets.py` 各 widget 独立节拍，会撞拍） | **缺** |
| 实时曲线 | 4 图联动、A/B 游标、归一化、悬停读数 | 单图多通道叠加 + **A/B 游标 + A-B 测量表**（`measure`）+ **每通道独立归一化**（含增益/偏移）+ 缩放/平移/跟随/自动量程/Δ；**无悬停读数** | 有但交互少（少的是分图与悬停，不是游标） |
| 抽稀 | 按像素桶 min/max，**保尖峰**（有单测） | **无抽稀**，窗口内逐点绘制 | **缺** |
| 采样质量可观测 | 5 个计数器 + **lag 归因 + 建议** | fps/interval/error_rate + 三路 gap，**无结论**（`serialmon.py:991`） | 有数字无判断 |
| 时间戳对齐 | min-RTT 中点，**如实报误差（半个 RTT）** | 记 PC 收到时间，固件时间戳未对齐 | **缺** |
| 探针共享 | USB/IP + OpenOCD TCP 后端，可给 Keil/pyOCD/probe-rs | 独占（随机端口 + Job Object，`debugsession.py` openocd 段） | **缺**（成本高） |
| 无硬件测试 | 模拟探针全栈 + 故障注入 | `loop://` / `FakeIO` / 只 3 条 MI 的 `_FakeGdb` | **缺中间层** |
| 协议兼容 | 版本不符直接报错要求升固件 | 同样原则（`capabilities.meta` 缺失=内核过旧） | 一致 |
| CLI/GUI 关系 | 同一二进制两模态 | 一个内核三入口（CLI / 驾驶舱 / 插件） | 我们更强 |

---

## 4. 值得吸收的做法

### A 档：纯 host 侧、低成本、可立即做

#### A1. 采样「跟不跟得上」的归因二分 + 可执行建议 ★最高性价比

**它怎么做**（`xrdap/src/watch.rs`，`Stats::lag()` / `Lag::advice()`）：

```rust
if skipped > 0                    -> Lag::Swd   // 探针跳拍：SWD 读不完一拍
else if dropped > 0
     || backlog * 4 > ring_bytes * 3 -> Lag::Read  // 丢了帧或缓冲超 3/4：读得不够快
else                              -> None
```

配套两句可直接照抄语气的建议：
- `Swd` →「探针跳过了节拍，SWD 跟不上：加长周期、给慢变量加分频，或者减少变量」
- `Read` →「探针丢了帧或缓冲快满，读取跟不上：给变量加分频，或者减少变量」

**本质**：把「采集端瓶颈」和「传输消费端瓶颈」**用计数器分开**，因为两者的处方完全不同。

**我们的现状**：`serialmon.py:991 frame_stats()` 已经有 fps、interval mean/p95/max/min、`error_rate`、`half_bytes`、帧环占用、溢出帧数、rx 速率；前端还有三路 gap（行 / 批次 / 解码帧，`useSerialStream.ts` 约 200 行处）。但**没有结论**——`SerialPane.tsx:1517` 的告警条只报「环形缓冲已挤出：行 ≥N / 批次 ≥M」，用户不知道下一步该改什么。

**搬法**：在 `frame_stats()` 返回值里加 `verdict: {kind, why, advice}`，四类归因（比它多一类，因为我们链路更长）：

| kind | 触发条件 | 建议 |
|---|---|---|
| `target_fast` | rx 速率接近波特率上限，或解码吞吐逼近基准 | 降低发送频率 / 固件降采样 |
| `link_error` | `error_rate` 高或 `half_bytes` 增长 | 查线材/共地/降波特率/加校验 |
| `consumer_slow` | `gapLines`/`gapChunks` > 0 | 加大字节环或缩短保留窗口 |
| `panel_lag` | `gapDecoded` > 0 | 提高轮询频率或开抽稀（见 A2） |

**成本**：0.5 天（纯 Python + 前端一行渲染）。**风险**：几乎为零，不改任何既有语义（仍是「只报告不抹平」，只是多给结论）。

#### A2. 按像素桶 min/max 抽稀（保尖峰）

**它怎么做**（`xrdap-tool/src/gui/series.rs`）：`decimated(t0, t1, buckets)`，每个桶保留**最小值点与最大值点**（按出现先后顺序输出），点数本来不多就原样返回。单测断言：10000 点里只有第 5001 点是 100.0，抽稀后**那个尖峰仍在**。调用方传的 `buckets` = 绘图区**像素宽度**（`plot.rs`：`let buckets = ui.available_width() as usize`）。

**为什么这条重要**：抽稀只作用于**显示层**，不动数据；按像素分桶保证「屏幕上有几列像素就最多画几个点」，同时 min/max 让毛刺/抖动不被平均掉。这跟我们「原文为真、只报告不抹平」的哲学是**同一路**，不冲突。

**我们的现状**：`cockpit-ui-core/src/wave.ts` 是共享数学层（坐标映射、Δ、自动量程），但**没有抽稀**；两套 UI 在可视窗口内逐点绘制（`SerialPane.tsx:2032`、`SerialWorkspace.tsx:2165` 各自的 `WaveChart`）。

**搬法**：把 `decimated` 原样写进 `cockpit-ui-core/src/wave.ts`（**必须放共享层**，否则两套薄壳又分叉），`buckets` 传 canvas 宽度，配一条保尖峰单测。

**成本**：0.5 天。**收益**：采样率高时不再掉帧渲染，且尖峰不丢。

#### A3. 游标 A/B + Δt 自动单位 + 顺手算频率

**它怎么做**（`plot.rs` `ui_cursors` + `fmt_dt`）：单击放游标 A，Shift+单击放 B；表格列出每条曲线在 A、B 处的值与 `B−A`；`fmt_dt` 自动在 s/ms/µs 间选单位，**并附上 `1/Δt` 的 Hz**（`"1.500 ms（666.667 Hz）"`）；游标取值走 `Series::value_at` 的**二分**（`partition_point`），O(log n)。

**为什么值**：我们第一关的验收判据就是「相邻心跳间隔 ≈1.000s、每次 `toggles` 严格 +2」。现在只能靠 `elab monitor` 读数字和肉眼估；有游标就能直接量。OTA 阶段耗时、控制信号到响应的延迟、PWM 占空比同理。

**我们的现状**：`WaveChart` 有缩放/平移/跟随/Δ/自动量程，**无双游标测量表**。

**搬法**：先在 `wave.ts` 加 `valueAt(points, t)`（二分），两套壳各加一条游标 UI，测量表共用格式化函数。

**成本**：1 天。

#### A4. 周期写法人类友好化（白捡）

`parse_period` 接受 `1000`（µs）、`500us`、`500µs`、`2.5ms`、`1s`，错误文案直接说「周期 X 写得不对，例如 1000、500us、2ms」。

我们是 `repeat.interval_ms` 只收毫秒整数（`serialwidgets.py:426` 起校验）。加一层同款解析，成本 1 小时。

#### A5. 失败事件的「操作归类」语义

**它怎么做**（`worker.rs`）：`Event::Failed { op: Op, msg }`，`Op` ∈ {Connect, Read, Sample, Share, Wifi}；注释写明「失败的是哪一类操作：界面只结束这一类"进行中"的状态」。有单测：Wi-Fi 保存失败只结束 Wi-Fi 操作，**连接仍在**，随后 Halt 仍成功。

**我们的现状**：多为「一个 run 失败即整体失败」。面板上编译失败不该让串口面板置灰，OTA 失败不该让调试面板失能。

**搬法**：自查一遍面板的「进行中」状态归属，别用一个全局 error 位。

**成本**：自检 0.5 天。**收益**：少一批「一失败全灰」的体验问题。

---

### B 档：需要设计，中等成本

#### B1. 按变量名写入（含裸地址 escape hatch）★最应该补的能力

**它怎么做**：`write 变量=值`，支持 `motor.kp=1.5`、`mode=RUN`（枚举名）、`flag=true`；**写完立刻读回并显示读回值**；只写名字末尾几段（`speed`）而对应多个变量时**报错并列出所有全名**；同时保留 `0x20000010:u32` 这种裸地址+类型写法作 escape hatch（没有 ELF 时只能这么写）。

**我们的现状**：`write_memory(addr, value)` 只收裸地址 + 十六进制串（`debugsession.py:1235`），且必须停止态。**问题不是不能写，是没人知道该填哪个地址**。

**关键判断**：**我们不需要自研 DWARF。** xrdap 自研是因为它的探针不走 gdb；我们有 gdb，gdb 自带表达式求值、类型系统、枚举、位域、`-data-evaluate-expression "motor.kp=1.5"` 赋值能力。重造等于主动放弃这些。

**搬法**：
1. 新增 `write_var(name, value)`：MI 赋值 → 读回 → 返回 `{ok, readback, status_text}`；
2. 保留 `write_memory` 作 escape hatch，语法收敛为 `<name | addr:type> = <value>`；
3. 歧义检测：符号搜索命中多个则报错 + 列全名（不要静默取第一个）；
4. **必须过既有闸门**：`allowAgentWrite` + `rev` 乐观锁（这是仓库红线，见 `AGENTS.md` 与记忆）。

**成本**：2–3 天（含闸门与测试）。**收益**：agent 能「按名字改 PID 参数并验证」，调试闭环才真正闭上。

#### B2. 变量浏览器（搜索 + 懒加载树 + 展开成成员）

**它怎么做**：左栏「变量从列表中搜索后添加，或写成表达式添加，结构体和数组展开为成员」；CLI `vars [文字]` 按名字过滤；名字带作用域（`motor::speed`、`Ctrl::pid`、函数内 static 的 `tick::count`）；名字含 `<>`/空格/括号的（模板静态成员、匿名命名空间、lambda）用单引号包裹。

**我们的现状**：`variables(scope="locals"|"args")`（`debugsession.py:711`），**没有 globals/statics**。

**成本**：1–2 天（`-symbol-info-variables` 或 `info variables` + 树 + 搜索）。**价值**：没有它，「按名写」就得让用户背变量名。

#### B3. 采样循环里泵命令队列（而非「先停采集再执行命令」）

**它怎么做**（`worker.rs`）：采样循环 `loop { match rx.try_recv() { Write / Read / PollCore / Core / WifiStatus => 就地执行；Stop => break；其它（Connect/Disconnect/Start） => 存 pending 后 break } ... sampler.poll() }`。效果：**采样进行中仍能在线改参数、停/跑内核**，统计每 250 ms 推一次；`remaining == 0` 才 sleep，否则继续拉（按缓冲余量自适应忙闲）。

**我们的现状**：openocd 独占、串口与调试互斥（N5）。这限制是硬的，但**模式可以搬**：我们 `serialmon` 读线程与 widget 发送线程已经在跑，关键是把「命令队列」放进采集主循环，而不是「暂停采集 → 执行 → 恢复」。

**成本**：以设计讨论为主，落地看具体哪条链路先做。

#### B4. 「数据不驱动重绘」

`worker.rs` 的 `send` 闭包：`quiet = Frames | Stats | Core(Ok)` → **不唤醒界面**；界面自己按固定帧率重绘。注释：「采样帧和统计不唤醒界面：界面采样时自己按固定帧率刷新」。

我们目前是 500 ms 轮询，天然等价。但**如果将来把串口流改成 SSE/WebSocket 推送，这条务必照抄**——否则高频帧会把渲染线程拖死。建议直接写进 `useSerialStream.ts` 的注释当设计约束。

#### B5. 探针所有权契约（文档 + 错误文案，不是代码）

**它怎么做**：
- 「探针不仲裁，一次只使用一条连接由使用者保证」——**诚实地划边界**，不在错误的地方做工程；
- 别人在采样时，连接命令得到 `0xFF`，报「探针正在采样」，**不打断别人的采样**；
- 共享期间其它命令一律不执行，明确回「正在共享为 USB DAP，先停止共享」；
- 停止共享后**重新 connect 目标**（因为外部工具可能改过 SWD 时钟、断开过目标）——这一条是真踩过才写得出的；
- `Sampler` 的 `Drop` 自动 stop（RAII），`stop()` 排空缓冲最多 64 轮，**不丢尾巴**。

**我们的现状**：Job Object 杀孤儿（这条我们有，且踩过坑）、随机端口、telnet/tcl disabled。但**没有「所有权」这个显式概念**：用户不知道能不能同时开 Keil。

**搬法**：`docs/design/` 加一节「探针所有权契约」：谁能拿、拿了之后别人得到什么错误文案、归还时做什么（重连目标/恢复时钟）、进程怎么死不留孤儿。成本 0.5 天，能消掉一批「我以为能同时用」的支持问题。

#### B6. 时钟对齐：min-RTT 中点，并如实报误差

**它怎么做**（`watch.rs` `ClockSync`）：每次 SUB_READ 记请求前/后的本机时间，取**中点**与该响应里的探针时间配对 → 得到偏移；窗口 32 次内取**往返最短**的一次作为当前偏移（min-filter，经典做法）；**误差 = 半个往返**，`watch` 结束打印这个误差。CSV 同时给两列：`host_time`（对齐后的 Unix 时间）与 `t`（探针相对时间）。

**我们的现状**：帧时间戳记的是 PC 收到时间（`t_us`）；若固件自带 tick/µs 时间戳，两者并不等价，而我们没做对齐、也没报误差。

**搬法**：若固件心跳/遥测带时间戳（第一关的 `tick` 就是），照此公式对齐；CSV/UI **两列都保留**并**明示误差**。这会让「相邻间隔 ≈1.000s」这个判据从「估算」变成「可标定」。

**成本**：1 天。

#### B7. 失败位图（只抄这个思想）

它每个采样帧带一个**位图**，标明「本拍哪些到期的条目读失败」（省位图 = 全部成功）。我们的 7 类错误（`no_head/bad_length/short/tail_mismatch/checksum/unknown_id/bad_id/field`）是**帧级**的；`field` 这一层其实可以细化为**字段位图**，让「帧好但某个通道的值坏了」这件事被精确定位，而不是整帧记一次 `field` 错误。

**成本**：低。但优先级低于 A 档（我们带宽有 16× 余量，紧凑帧本身不必抄）。

---

### C 档：能力级差距，看清代价再决定

#### C1. 探针侧定时采样 —— 核心能力，但我们做不了（除非换探针）

**它怎么做**：一条 `SUB_START(0x83)` 下发全部配置并**立即开始采样**：

```
83 | period_us:u32 | flags:u8 | item_count:u16 | { item }
item = ap:u8 | id:u16 | size:u8 | base:u32 | derefs_n:u8 | derefs:u16×n | final_off:i16 | div:u16 | phase:u16
```

探针自己按周期读内存，帧里带 `tick` + 探针时间戳；host 只是 `SUB_READ` 批量取。三个后果：
1. **周期不受链路 RTT 影响**；
2. **内核可以继续跑**（这是 gdb live watch 做不到的，gdb 要 stop/continue，破坏实时性）；
3. **固件零改动**（探针偷总线空闲周期）。

**我们为什么做不了**：xrdap 能做是因为**探针固件是自己的**（XRDAP-ESP / F103C8 / CH32）。我们的探针是通用 CMSIS-DAP，固件不归我们改。

**但能搬一半**：**host 下发采样配置表给固件**（周期 + 变量地址表 + 宽度 + 分频 + 相位），固件按表采样并上报。我们已有 `serialframes` 自定义 profile 与 `framelearn` 自学习协议，加一个**下行配置帧**是可行的。需要固件配合 → P2/P3，但这是我们的强项（我们能改固件）。

**结论**：不是「抄不到」，是「抄需要固件」。要排期就得连固件一起排。

#### C2. 相位错开（assign_phases）—— 这个可以立刻用到别处 ★被低估

**它怎么做**：给「未指定相位的分频条目」自动挑相位，使**平均每拍读取的字节数最平**：
- 已放集合 = 固定相位者 + `div <= 1` 者；
- 待放按 `(div, size)` **降序**处理（大的慢的先放）；
- 对每个候选相位 `p ∈ [0, div)` 算代价：对每个已放 `j`，若 `(p - phase_j) ≡ 0 (mod gcd(div_i, div_j))` 则会同拍到期，`cost += size_j / lcm(div_i, div_j)`（同拍概率 × 字节数）；
- 取代价最小的 `p`，加入已放集合。

依据：两个分频条目同拍到期的比例 = 相位同余（mod gcd）的比例 ÷ lcm。

**为什么对我们有用**：`serialwidgets.py` 的 `repeat` 是**每个组件各自一个节拍**（`skipped` 只统计错拍，见 856–921 行），**没有任何错峰**。用户配 5 个不同周期的发送组件，很容易把它们排到同一拍 → 瞬时突发 → 串口排队 → 目标侧来不及处理 → 表现为「看起来随机偶发」的乱序或丢帧。这正是我们诊断过的那类「偶发」问题的经典根因。

**搬法**：给 repeat 配置加可选 `phase`，实现同款「错峰分配」；纯算法，可完全单测（对照它的测试用例：div = 1,10,10,10,5,100 时三个 div=10 的相位互不相同）。

**成本**：1 天。

#### C3. 模拟探针 / 模拟目标（无硬件闭环）

**它做到什么深度**（`xrdap-sim/src/lib.rs`，44 KB 单文件）：
- CMSIS-DAP 包处理（Info/HostStatus/Connect/Disconnect/Transfer/TransferAbort）；
- DP 寄存器（DPIDR/CTRL-STAT/SELECT/RDBUFF）、SCS（DHCSR/DEMCR/AIRCR/CPUID，遵循 ARMv7-M C1.6 的 DBGKEY/VECTKEY 校验与复位语义）；
- 目标内存模型：Flash 只读 + RAM 可写，越界 → SWD FAULT；
- 厂商命令 0x80–0x86 全实现；采样**真的按单调时钟补帧**；
- **故障注入**：`fail_reads(addr, n)` 造读失败、`skip_every(n)` 造跳拍（模拟 SWD 跟不上）、`set_ring_bytes` + `drop_new` 造缓冲丢帧、`set_features` 裁剪能力位、`set_control_limit`；
- 对外 TCP 用**与真探针相同的帧格式** → 同一份 host 代码连真 probe 或 sim 都行；
- 断言接口：`peek()`（绕过 SWD 直读内存）、`requests()`、`is_sampling()`、`demcr()`。

**我们的现状**：`loop://`（`serialport.py:617`）、`FakeIO`、`_FakeGdb`（只 3 条 MI 命令）、`it_cockpit_server`（真跑 cmake/ninja）。**调试/flash 的 openocd 链路必须有真探针**；设计文档里规划的 `tests/fake_gdb.py` 并未落地。

**我们最划算的等价物**：**假 openocd**。openocd 对上层就是 GDB Remote Serial Protocol 的 TCP server → 写一个 RSP 假服务端，让 `debugsession` 的完整状态机（open → 端口就绪 → reset → halt → bp → continue → close）无硬件跑通。

**关键学习点**：**故障注入是「判定算法可测」的前提**。它之所以能测 `lag` 归因，是因为 sim 能造跳拍和丢帧。我们若只做 happy-path 假 openocd，价值打折一半——要能造「端口没就绪」「reset 超时」「断点设不上」「进程中途死掉」。

**成本**：2–3 天。

#### C4. 探针共享（USB/IP / CMSIS-DAP TCP 后端）

**它怎么做**：`share usbip` 把串口或 Wi-Fi 上的探针**模拟成 USB CMSIS-DAP v2 设备**（USB/IP 协议），挂载后 Keil / pyOCD / probe-rs / OpenOCD 当普通 USB 探针用；`share openocd` 在 3241 提供 OpenOCD 的 `cmsis-dap backend tcp`。共享期间探针归客户端；客户端断开时若还在采样就停采样；读写出错则断开客户端并等下一个。

**诚实结论**：
- **USB/IP 成本极高**（要自己实现 USB 设备枚举与端点模拟），我们没有必要；
- **CMSIS-DAP TCP 后端转发**是中间形态，但 openocd 的 `cmsis-dap backend tcp` **需要 master 编译版**（0.12.0 没有），Windows 还依赖特定提交 `e89e73839d53`，否则启动等十几秒并反复 `error reading header`——这个坑很实际；
- **真正该抄的是契约（B5），不是实现。**

---

## 5. 不建议照搬

| 项 | 原因 |
|---|---|
| 自研 ELF/DWARF 解析器（`elf.rs` + `types.rs` + `expr/` 共 ~70 KB） | 它是被逼的（探针不走 gdb）。我们有 gdb，重造等于放弃表达式求值/类型/枚举/位域 |
| 单二进制双模态（无参数=GUI） | 它的形态是桌面工具。我们三入口（CLI / 驾驶舱 / 插件）是**对的**，因为 agent 要调；为了像它而合并是倒退 |
| 紧凑帧（差分 + LEB128） | 我们带宽有 16× 余量（192 KB/s vs 115200 的 11.5 KB/s），现在抄是过度设计。只抄「失败位图」思想 |
| USB/IP 共享 | 见 C4，成本与收益不匹配 |
| 「不做协议兼容分支」 | 这条**我们已经有了**（`capabilities.meta` 缺失 = 内核过旧，不在工具层写死兼容），可引为佐证，无需新学 |

---

## 6. 建议落地顺序

| 批次 | 内容 | 性质 | 预估 |
|---|---|---|---|
| 第 1 批 | A1 lag 归因 + A2 抽稀 + A3 游标 + A4 周期解析 | 纯 host，零风险，可独立验收 | 2.5 天 |
| 第 2 批 | B1 按名写 + B2 变量浏览器 | 走 gdb，天然能做；需过写闸门 | 4–5 天 |
| 第 3 批 | C2 repeat 相位错峰 + B5 所有权契约（文档） | 纯算法 + 文档，收益/成本比高 | 1.5 天 |
| 第 4 批 | C3 假 openocd（含故障注入） | 补测试中间层 | 2–3 天 |
| 待定 | C1 host 下发采样配置表 | 需固件配合，连固件一起排 | — |

前三批都不触碰固件、不触碰既有协议语义，也不会破坏「旧 profile 解码逐字不变」这条红线。

---

## 7. 想自己深入看的话

优先级从高到低：

1. `xrdap/src/watch.rs` —— 全文 600 行左右，`Stats::lag` / `Lag::advice` / `ClockSync` / `Sampler::poll_interval` 四处看完就够。
2. `xrdap-tool/src/gui/worker.rs` —— 直接搜 `Cmd::Start`，看采样循环如何 `try_recv` 泵命令。
3. `xrdap-tool/src/gui/series.rs` —— 全文 120 行，含保尖峰单测。
4. `xrdap/src/raw/vendor/mod.rs` —— 搜 `assign_phases` 与 `decode_frames`。
5. `xrdap-sim/src/lib.rs` —— 搜 `skip_every` / `fail_reads` / `advance`。
6. `docs/cli.md` 的「计数器」一节 —— 五个计数器与两类建议的最终表述（可直接借文案）。

---

## 8. 法务

两边都是 Apache-2.0（本仓 v4.0.0 起），**参考移植代码可行**，但：

- 移植的代码片段需在根 `NOTICE` 增加一条归属（参照已有的 Lissio 移植条目写法）；
- 若整文件级移植（如 `series.rs` 的抽稀算法），在文件头注明来源与许可；
- 只需对 v4.0.0 及以后的版本生效，**不影响 v1.0.0–v3.1.0 的 MIT 历史授权**。
