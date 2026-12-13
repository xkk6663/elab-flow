"""elab.flow —— **流程清单**（步骤词汇 + 三档定义）的唯一事实源。

§16 分层解耦：业务词汇属内核，工具层（DSH 插件 / CLI 帮助）只渲染这里的定义，
不自带业务名词 —— 内核改标签、加步骤、调档位，工具层无需改代码。

本模块**芯片无关**：换芯片只改 pack / provider，步骤与档位不变。

为什么从 ``cockpit/server.py`` 挪出来（2026-11-06）：
  - 驾驶舱只是 HTTP 载体，词汇不该挂在载体上（载体可换，词汇不变）；
  - CLI（``elab``）与内核编排（``services/elab``）也能引用同一份，
    不再出现「面板叫 doctor、命令行叫 check」的漂移。

★ 2026-12-12（架构审查 P1-a）：执行侧的步骤清单 ``ALL_STEPS`` 也搬进来了。
  原先它住在 ``run.py``，于是 provider（声明式数据解析）为了拿到"步骤全集"
  反向 import 编排层，成环；而 ``STEP_META`` 与 ``ALL_STEPS`` 本是同一份词汇的
  两种视图，分居两文件只能靠测试"比对两份"防漂移。现在：**一份，两视图**，
  ``run.ALL_STEPS`` 只是别名。

兄弟清单：串口词汇表 ``SERIAL_META`` 也已搬到 ``services/elab/serialmeta.py``
（同一天，P2-c-1）—— 同样是"词汇不该挂在 HTTP 载体上"。
"""

from __future__ import annotations

#: 步骤词汇：step id → 显示标签 + 面板通道。
#: 面板通道取 build / flash / debug / serial 四选一（驾驶舱按通道分流日志）。
STEP_META: dict[str, dict[str, str]] = {
    "doctor":       {"label": "体检",     "channel": "build"},
    "doctor_deep":  {"label": "深度体检", "channel": "build"},
    "build":        {"label": "编译",     "channel": "build"},
    "flash":        {"label": "烧录",     "channel": "flash"},
    "debug_verify": {"label": "调试校验", "channel": "debug"},
    "monitor":      {"label": "串口闭环", "channel": "serial"},
}

#: 可执行的步骤（**顺序即 CLI 帮助里的顺序**）。
#:
#: ★ 2026-12-12 从 ``run.ALL_STEPS`` 挪到这里（架构审查 P1-a）：它和 ``STEP_META``
#:   是同一份词汇的两种视图，分居两文件就要靠测试"比对两份"来防漂移；
#:   合到一处后，"新增步骤"只可能改一个地方。``run.ALL_STEPS`` 保留为别名。
#: 前 5 个与 ``ci/matrix.yaml`` 的 ``steps`` 取值同源（K9：不复制流程），
#: ``monitor`` 是驾驶舱扩展（矩阵里没有，因为它是 §16 判据引擎的入口）。
ALL_STEPS: tuple[str, ...] = (
    "doctor", "doctor_deep", "build", "flash", "debug_verify", "monitor",
)

#: 项目声明的工具步骤前缀（``tool:<name>``，名字定义在 ``projects/*.yaml`` 的 ``tools:``）。
#: ★ 通用机制而非业务：框架只知道"跑项目声明的命令、逐行进事件流"，命令本身与
#:   业务语义全部留在项目 YAML 里 —— 纯度原则不受影响。
TOOL_PREFIX = "tool:"

#: 三档闭环定义：plan id → 标题 + 步骤序列 + 是否需要硬件在位。
#: steps 里的 step id 必须出现在 STEP_META 里（见 ``tests/test_flow_manifest.py``）。
KERNEL_PLANS: list[dict] = [
    {"id": "basic",  "title": "编译", "steps": ["build"],
     "requires_hardware": False},
    {"id": "triple", "title": "三连", "steps": ["build", "flash", "debug_verify"],
     "requires_hardware": True},
    {"id": "loop",   "title": "闭环", "steps": ["doctor", "build", "flash", "debug_verify", "monitor"],
     "requires_hardware": False},
]


def step_label(step: str, override: dict[str, str] | None = None) -> str:
    """步骤显示标签：项目级文案覆盖优先 → 全局 STEP_META → 退化成 step id。

    项目可在 yaml 里写 ``step_labels: {flash: 烧录校验}``（ESP32 等工程改文案
    而不动全局默认），规则只有这一条，工具层与面板共用。
    """
    if override:
        label = override.get(step)
        if isinstance(label, str) and label:
            return label
    meta = STEP_META.get(step)
    if meta is None:
        return step
    return meta.get("label", step)


def step_channel(step: str) -> str:
    """步骤所属面板通道（build / flash / debug / serial）；未知步骤退化为 build。"""
    meta = STEP_META.get(step)
    if meta is None:
        return "build"
    return meta.get("channel", "build")


def plan_steps(plan_id: str) -> list[str]:
    """三档定义的步骤序列；未知 plan 返回空列表。"""
    for plan in KERNEL_PLANS:
        if plan.get("id") == plan_id:
            return list(plan.get("steps") or [])
    return []


def plan_requires_hardware(plan_id: str) -> bool:
    """该档是否需要硬件在位（工具层据此提示用户「先把板子插好」）。"""
    for plan in KERNEL_PLANS:
        if plan.get("id") == plan_id:
            return bool(plan.get("requires_hardware"))
    return False
