# 干跑验证报告：CMSIS-Pack 导入（elab pkg import-cmsis）

- 日期：2026-11-26
- 范围：`services/elab/packimport.py`（新增）、`elab pkg import-cmsis`（新子命令）、
  `tests/test_packimport.py`（18 例）
- 数据源：**本机已装的 STMicroelectronics DFP pack**（STM32Cube 的官方 pack，非人造 fixture）
- 结论：**可用**。三个真实 pack 共 298 台设备全部解析，0 台连 FLASH 都定位不到；
  生成的包通过内核自己的 `pkg.audit_dir` 安全/结构审计；内存事实与现有手写 YAML 逐值一致。

---

## 1. 被测对象与命令

| pack | 版本 | PDSC 大小 | 设备数 |
|---|---|---|---|
| `STMicroelectronics.stm32f1xx_dfp` | 1.1.0 | 260 KB | 95 |
| `STMicroelectronics.stm32f4xx_dfp` | 1.1.0 | — | 149 |
| `STMicroelectronics.stm32c0xx_dfp` | 1.2.0 | — | 54 |

```bash
elab pkg import-cmsis <pack.pdsc|.pack|目录> --vendor st [--match F103C8] [--dry-run]
elab pkg import-cmsis --check packs/installed/st/stm32      # 生成器版本陈旧检测
```

`--vendor st` 是必要的：PDSC 里 vendor 是全名 `STMicroelectronics`，而包目录用短名。
**不自动截断厂商名**——那是猜。

---

## 2. 结果

| pack | 设备 | 写盘 | 跳过 | 待补字段 | 耗时（含进程启动） |
|---|---|---|---|---|---|
| F1 1.1.0 | 95 | 95 | 0 | 10 | ~1.3 s |
| F4 1.1.0 | 149 | 149 | 0 | 137 | ~1.3 s |
| C0 1.2.0 | 54 | 54 | 0 | 11 | ~1.3 s |

"待补字段" = YAML 里出现 `TODO` 的设备数（当前只可能是 RAM 的 `origin`）。
**它不是失败**，是 pack 没给的事实必须由人补。三个 pack 的差异本身就是结论：

- **F1**：`<device><memory name="RAM">` 齐全 → 95 台里 85 台可直接用；10 台（F105/F107）
  只在 `<feature type="Memory" name="RAM">` 里有大小、没有起始地址 → size 落实、origin 留 TODO。
- **F4**：**149 台里 137 台连 RAM 大小都没有**（`<memory>` 只有 FLASH，`<feature>` 只有 Flash）。
  这是 pack 作者的写法，不是解析漏了。所以 F4 生成的 YAML 必须人工补 RAM。
- **C0**：11 台待补，其余完整。

> 这条差异推翻了"导入器一跑就完事"的预期：**同一厂商不同系列的元数据完整度差很多**。
> 所以 `scan-report.json` 里 `complete` 是逐设备字段，不是统计装饰。

---

## 3. 交叉核对：生成值 vs 现有手写 YAML

这是本次干跑最关键的验证——拿同一颗芯片，比"机器抄的"和"人抄的"。

| 芯片 | 字段 | 生成 | 现有 `packs/official/st/stm32/chips/` | 一致 |
|---|---|---|---|---|
| STM32F103C8 | flash | `0x08000000 / 0x10000`（64K） | `stm32f103xb.yaml`：`0x10000` | ✅ |
| STM32F103C8 | ram | `0x20000000 / 0x5000`（20K） | `0x5000` | ✅ |
| STM32F103C8 | svd | `STM32F103.svd`（从 `SVD/STM32F103.svd` 取 basename） | `STM32F103.svd` | ✅ |
| STM32F411CE | flash | `0x08000000 / 0x80000`（512K） | `stm32f411ceux.yaml`：`0x80000` | ✅ |
| STM32F411CE | ram | `TODO`（F4 pack 未提供） | `0x20000000 / 0x20000`（128K，人抄的） | — 需人工 |

结论：**能确定的字段 100% 对齐；不能确定的字段显式留白，没有一处编造。**
F411 的 RAM 恰好说明这条设计的价值：如果生成器"按 STM32 惯例"写 `0x20000000`，
它会看起来正确、实际上是把人抄的结论伪装成机器事实 —— 那比留 TODO 危险得多。

---

## 4. 生成物质量

`chips/stm32f103c8.yaml`（真实输出，未编辑）：

```yaml
# chips/stm32f103c8.yaml —— 由 elab-packimport 从厂商 CMSIS-Pack 生成（草稿）
# generated-by: elab-packimport/1
# source: STMicroelectronics.stm32f1xx_dfp.pdsc（stm32f1xx_dfp 1.1.0）
id: stm32f103c8
vendor: st
family: stm32f1
platform: stm32
part: STM32F103C8
core_name: Cortex-M3

core:
  arch: arm
  cpu: cortex-m3
  fpu: none
  std: gnu11

memory:
  flash: { origin: 0x08000000, length: 0x10000 }   # 64K
  ram:   { origin: 0x20000000, length: 0x5000 }   # 20K

debug:
  svd: STM32F103.svd
  device: STM32F103C8
  # TODO openocd_target：… 本机候选：target/stm32f1x.cfg、target/stm32f1x_stlink.cfg
```

三个细节值得记：

1. **`openocd_target` 是候选提示，不是值**。候选来自 `elab.host.yaml:tools.openocd.scripts`
   下 `target/*.cfg` 的前缀匹配——本机实测给出了 `stm32f1x.cfg` 与 `stm32f1x_stlink.cfg` 两个，
   其中该用哪个取决于探针（L0）而不是芯片（L1），所以只能写进注释。
2. **`fpu` 只判 none/hard**。PDSC 只说 `SP_FPU`，说不出 `-mfpu=fpv4-sp-d16` 还是 `fpv5-d16`；
   `expect_flags` 因此留 TODO。
3. **生成物能被内核自己的解析器吃下**（`_yaml.load` 单测断言）：`0x…` 归一成 int，
   与 `ota_layout` / `doctor` 对账用的形状一致。

---

## 5. 安全与边界验证

| 检查 | 方法 | 结果 |
|---|---|---|
| 不解压就无 Zip Slip 面 | zip 里塞 `../../evil.txt` 成员，导入后确认文件未出现在上级目录 | ✅ 通过（只 `ZipFile.read(pdsc)`，不 extract） |
| 生成包能过内核审计 | `pkg.audit_dir(<生成目录>)` | ✅ 0 issues |
| 缺 FLASH 的设备不生成 | fixture `STM32F103_NO_MEM` | ✅ 进 `skipped` 并给原因 |
| 生成器版本陈旧检测 | 把产物版本号改成 `0` 后 `--check` | ✅ 标记"过期"并给重生成理由 |
| 人工文件不误判 | 放一个无 `generated-by` 的 YAML | ✅ 标"外部"，不标过期 |

18 个单测全绿；受影响的串口/监视链路回归 127 例全绿。

---

## 6. 已知不做（刻意的）

| 不做 | 原因 |
|---|---|
| 执行 FLM 烧录算法 | 我们烧录走 openocd，flash driver 由 openocd 提供；ALGORITHM 只记进报告（实测 ST 的 DFP 根本没有 `<algorithm>`） |
| 生成 `compiler_defines` | 只能从 CubeMX 工程确认；按型号推宏（`F103C8`→`STM32F103xB`）会引入静默错误 |
| 生成 `openocd_target` | 属于"探针 × 芯片"的组合事实，不是芯片单独能确定的 |
| 生成 `ota_layout` / `pitfalls` | 前者是产品分区决策，后者只能人写 |
| 自动启用新包 / 自动上架市场 | 生成的是草稿；启用与上架是人/agent 的显式决定（AGENTS 规则 7） |

---

## 7. 后续（未做，记在这里免得忘）

1. 陈旧检测已接 `elab doctor`（`check_pack_generation`：只对带 `generated-by` 的文件告警，
   手写包静默），但**面板/驾驶舱还没有调用点** —— 需要时读 `serialmon`-style 的 HTTP 面即可。
2. 生成的 `pack.yaml` 里 `license: TODO`：`pkg.audit_dir` 不卡这条，但上架市场前必须填。
3. Keil 系 DFP（含 `<algorithm>` 与 `IROM1/IRAM1` 命名）尚未实测——建议下一颗新芯片就用它跑。
