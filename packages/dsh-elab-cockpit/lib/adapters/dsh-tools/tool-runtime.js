/**
 * 工具运行时 —— `elab_*` 工具的**热插拔**控制器（设置页开关的后端）。
 *
 * 为什么不是"注册一把梭"（`registerElabTools` 保留，供旧路径/测试用）：
 *   宿主 0.3 的 `ctx.tools.register(def)` 返回精确 disposer，且每次挂/卸都
 *   发 `tools/change`；系统提示的 tools provider 每个 agent 步重读注册面
 *   （`dsh-tools/lib/index.js:457`）。所以**关掉一个工具 = agent 下一步的
 *   声明里就没有它**，不需要重启 DSH、也不影响正在跑的调用（调用按发起时
 *   的 root 结算）。
 *
 * 红线：
 *  - 名字/契约仍只来自 `domain/tools.ts`（+ 旧名表）；这里只决定挂不挂。
 *  - 状态是进程内事实，不查宿主（`ctx.tools.get/getAll` 在无 root 时会抛
 *    `TOOL_REGISTRY_UNAVAILABLE`——实测）。
 *  - 全部关掉是合法的（用户明确点），但 `note()` 会告诉 agent 别再调；
 *    真正的风险提示在设置页。
 */
import { TOOL_CONTRACTS } from "../../domain/tools.js";
import { legacyToolDefinitions } from "./legacy.js";
import { buildLegacyDefinition, buildToolDefinition, } from "./tools.js";
/** 建注册面：`name -> () => definition`（旧名只在 both 模式出现）。 */
function definitionBuilders(deps, mode) {
    const builders = new Map();
    for (const contract of Object.values(TOOL_CONTRACTS)) {
        builders.set(contract.name, () => buildToolDefinition(contract, deps));
    }
    if (mode !== 'facade') {
        for (const legacy of legacyToolDefinitions()) {
            builders.set(legacy.name, () => buildLegacyDefinition(legacy, deps));
        }
    }
    return builders;
}
/**
 * 建一个工具运行时并立即注册初始启用集。
 *
 * @param register 宿主注册函数（`ctx.tools.register`），返回精确 disposer
 * @param deps 工具执行依赖（与 `registerElabTools` 同一形状）
 */
export function createToolRuntime(register, deps, opts = {}) {
    const mode = opts.mode ?? 'facade';
    const builders = definitionBuilders(deps, mode);
    const enabled = new Set();
    const disposers = new Map();
    let disposed = false;
    const mount = (name) => {
        const build = builders.get(name);
        if (build === undefined)
            throw new RangeError(`未知工具：${name}`);
        const dispose = register(build());
        disposers.set(name, dispose);
        enabled.add(name);
    };
    const unmount = (name) => {
        const dispose = disposers.get(name);
        if (dispose === undefined)
            return;
        disposers.delete(name);
        enabled.delete(name);
        try {
            dispose();
        }
        catch (error) {
            deps.warn(`dsh-elab-cockpit: 注销工具 ${name} 失败：${String(error)}`);
        }
    };
    // 初始集：全部 - 持久化停用
    const off = new Set((opts.disabled ?? []).filter((n) => builders.has(n)));
    for (const name of builders.keys()) {
        if (off.has(name))
            continue;
        try {
            mount(name);
        }
        catch (error) {
            deps.warn(`dsh-elab-cockpit: 工具 ${name} 注册失败，已跳过（${String(error)}）`);
        }
    }
    const state = () => ({
        enabled: [...enabled].sort(),
        disabled: [...builders.keys()].filter((n) => !enabled.has(n)).sort(),
    });
    return {
        mode,
        names: () => [...builders.keys()].sort(),
        isKnown: (name) => builders.has(name),
        isEnabled: (name) => enabled.has(name),
        state,
        setEnabled(name, next) {
            if (disposed)
                throw new Error('工具运行时已释放');
            if (!builders.has(name))
                throw new RangeError(`未知工具：${name}`);
            const current = enabled.has(name);
            if (current === next)
                return { changed: false, enabled: current };
            if (next) {
                mount(name); // 抛错时状态不变
            }
            else {
                unmount(name);
            }
            return { changed: true, enabled: next };
        },
        note() {
            const { disabled } = state();
            if (disabled.length === 0)
                return '';
            return `- 已由用户在设置页停用：${disabled.join('、')}（不要调用；被要求时请让用户在「设置 → ELAB 驾驶舱 → 工具能力」开启）。`;
        },
        dispose() {
            disposed = true;
            for (const name of [...disposers.keys()])
                unmount(name);
        },
    };
}
