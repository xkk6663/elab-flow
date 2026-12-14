/**
 * P5 工具化 —— `elab_*` agent 工具（§6.1 工具表）· **混合门面**。
 *
 * 为什么要门面（2026-11-06）：
 *  - 原来 27 个工具一次性全注册，27 份 schema 常驻 agent 上下文；而且**两头都失衡**：
 *    过度平铺（serial_read/decoded/decode/wait 语义重叠，agent 得自己猜），
 *    过度聚合（elab_frame_profile 一个工具背 12 个动作）。
 *  - 现在是**混合门面**：7 个门面（run / serial / debug / frame / frame_learn / pkg / modbus）
 *    + 1 个单动作工具（adapt）
 *    + 8 个细粒度高频入口（status / guide / log / serial_read / serial_wait /
 *    serial_capture / serial_widget / debug_inspect）= 16 个注册工具。
 *    ★ 工具数量以 `Object.keys(TOOL_CONTRACTS).length` 为准（有守卫测试断言），
 *      本注释与 README 只是导语，不再作为计数事实源。
 *  - 意图树（group → action + 同义词 + 前置条件）在 domain/tools.ts，
 *    `elab_guide` 按 topic 取用 —— agent 找工具的路径从「猜名字」变成「选意图」。
 *
 * 红线：
 *  - **人机共用同一份 plans 解析**（domain/pipeline.ts 的 `resolveRunSteps`）：
 *    写操作全部落到 `POST /api/run`，人按的按钮与 Agent 调的工具有完全相同语义。
 *  - 写操作 actor='agent'（面板会出现蓝色 agent 标，用户可见即可取消，Q11 不预审批）。
 *  - 一律回**结构化**结果（含 run id）；日志不塞工具输出，Agent 需要时用 `elab_log`。
 *  - 串口写 / 适配写盘受 `allowAgentWrite` 门控（默认关，§6.2 规则 6）。
 *  - 工具契约（name/description/parameters）属 **domain**，本文件只提供执行。
 */
import { TOOL_CONTRACTS, callKind } from "../../domain/tools.js";
import { debugAction, debugInspect } from "./debug-ops.js";
import { frameAction, frameLearnAction } from "./frame-ops.js";
import { AGENT_USAGE, agentGuidePayload } from "./guide.js";
import { legacyToolDefinitions } from "./legacy.js";
import { modbusAction } from "./modbus-ops.js";
import { statusSnapshot } from "./overview-ops.js";
import { adaptTool, pkgAction } from "./pkg-ops.js";
import { jsonOutput, makeTool } from "./runtime.js";
import { logTail, runAction } from "./run-ops.js";
import { serialAction, serialCapture, serialRead, serialWait, serialWidget } from "./serial-ops.js";
export { AGENT_USAGE, agentGuidePayload };
/** 工具实现（契约在 domain/tools.ts；这里只管执行）。 */
const IMPLS = {
    elab_status: async (deps) => statusSnapshot(deps),
    elab_guide: async (deps, args) => agentGuidePayload(typeof args?.topic === 'string' ? args.topic : undefined, deps.toolsDisabled?.() ?? []),
    elab_log: async (deps, args) => logTail(deps, args ?? {}),
    elab_run: async (deps, args) => runAction(deps, String(args?.action ?? ''), args ?? {}),
    elab_serial: async (deps, args) => serialAction(deps, String(args?.action ?? ''), args ?? {}),
    elab_serial_read: async (deps, args) => serialRead(deps, args ?? {}),
    elab_serial_wait: async (deps, args) => serialWait(deps, args ?? {}),
    elab_serial_capture: async (deps, args) => serialCapture(deps, args ?? {}),
    elab_serial_widget: async (deps, args) => serialWidget(deps, args ?? {}),
    elab_debug: async (deps, args) => debugAction(deps, String(args?.action ?? ''), args ?? {}),
    elab_debug_inspect: async (deps, args) => debugInspect(deps, args ?? {}),
    elab_frame: async (deps, args) => frameAction(deps, String(args?.action ?? ''), args ?? {}),
    elab_frame_learn: async (deps, args) => frameLearnAction(deps, String(args?.action ?? ''), args ?? {}),
    elab_pkg: async (deps, args) => pkgAction(deps, String(args?.action ?? ''), args ?? {}),
    elab_adapt: async (deps, args) => adaptTool(deps, args ?? {}),
    elab_modbus: async (deps, args) => modbusAction(deps, String(args?.action ?? ''), args ?? {}),
};
/** 面板卡片标题（presentCall；门面标题带动作，agent/用户都看得懂在做什么）。 */
const TITLES = {
    elab_status: '查看 elab 驾驶舱状态',
    elab_guide: '查看 elab 工具树',
    elab_log: 'elab 读日志',
    elab_run: 'elab 执行',
    elab_serial: 'elab 串口',
    elab_serial_read: 'elab 读串口',
    elab_serial_wait: 'elab 等待串口输出',
    elab_serial_capture: 'elab 串口录制',
    elab_serial_widget: 'elab 串口发送组件',
    elab_debug: 'elab 调试',
    elab_debug_inspect: 'elab 读调试数据',
    elab_frame: 'elab 帧协议 profile',
    elab_frame_learn: 'elab 协议自学习',
    elab_pkg: 'elab 芯片包',
    elab_adapt: 'elab 工程接入',
    elab_modbus: 'elab Modbus RTU 主站',
};
/** 门面卡片标题：带上 action（用户看得到「这次到底调了哪个动作」）。 */
function titleFor(contract, args) {
    const base = TITLES[contract.name] ?? contract.name;
    const action = args?.action;
    if (contract.actions !== undefined && typeof action === 'string' && action !== '') {
        return `${base}（${action}）`;
    }
    return base;
}
/**
 * 单个工具的注册定义（批量注册与**运行时逐工具挂/卸**共用同一构造）。
 *
 * @throws 契约没有对应实现（数据/实现脱节，必须在装配期炸出来而不是静默跳过）
 */
export function buildToolDefinition(contract, deps) {
    const impl = IMPLS[contract.name];
    if (impl === undefined)
        throw new Error(`工具 ${contract.name} 没有实现`);
    return makeTool({
        name: contract.name,
        description: contract.description,
        parameters: contract.parameters,
        output: jsonOutput,
        presentCall: (args) => ({
            card: 'generic',
            kind: callKind(contract, args),
            title: titleFor(contract, args),
        }),
        async execute(args) {
            return impl(deps, args ?? {});
        },
    });
}
/** 旧名别名的注册定义（`mode='both'` 过渡期用；卡片标废弃）。 */
export function buildLegacyDefinition(legacy, deps) {
    return makeTool({
        name: legacy.name,
        description: legacy.description,
        parameters: legacy.parameters,
        output: jsonOutput,
        presentCall: () => ({ card: 'generic', kind: legacy.kind, title: `${legacy.name}（已废弃）` }),
        async execute(args) {
            return legacy.execute(deps, args ?? {});
        },
    });
}
/**
 * 注册全部 elab_* 工具（autoExposeTools=true 时由入口调用）。
 *
 * @param mode 注册面模式（默认 facade = 只注册新工具）。
 */
export function registerElabTools(register, deps, mode = 'facade') {
    const disposers = [];
    const add = (definition) => {
        try {
            disposers.push(register(definition));
        }
        catch (error) {
            deps.warn(`dsh-elab-cockpit: 工具注册失败 ${String(error)}`);
        }
    };
    // ① 新工具（门面 + 细粒度）
    for (const contract of Object.values(TOOL_CONTRACTS)) {
        try {
            add(buildToolDefinition(contract, deps));
        }
        catch (error) {
            deps.warn(`dsh-elab-cockpit: 工具 ${contract.name} 构造失败，已跳过（${String(error)}）`);
        }
    }
    // ② 旧名别名（默认不注册；过渡期用）
    if (mode !== 'facade') {
        for (const legacy of legacyToolDefinitions())
            add(buildLegacyDefinition(legacy, deps));
    }
    return () => {
        for (const d of disposers) {
            try {
                d();
            }
            catch {
                /* ignore */
            }
        }
    };
}
