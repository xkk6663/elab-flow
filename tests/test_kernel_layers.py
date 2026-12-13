"""内核分层守卫（静态扫描）—— 与工具层的 ``boundary.test.mjs`` 对称。

为什么需要（架构审查 2026-12-12）：分层靠"记得"就会退化。工具层有 CI 门禁，
内核原先只有 ``test_flow_manifest`` 守一条流程清单；这里把**方向**也钉住：

  1. ``flow.py`` 是词汇叶子：只允许 ``from __future__``，不 import 任何 elab 模块；
  2. ``subst.py`` / ``provider.py`` **不得** import ``run``（数据层不依赖编排层）；
  3. ``errors.py`` 是值类型叶子：不 import 任何 elab 模块；
  4. ``debugstore``（持久化）不得 import ``debugsession``（会话运行时）；
  5. ``services/elab/**`` 不得 import ``cockpit``（业务层反向不依赖 HTTP 载体）。

扫描是**源码文本级**的：它拦的是"新写一行 import"，不试图证明运行时无环。
"""

from __future__ import annotations

import ast
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "services"))

ELAB = ROOT / "services" / "elab"

#: 匹配 ``from . import x`` / ``from .x import y`` / ``from elab.x import y`` / ``import elab.x``
_IMPORT_RE = re.compile(r"^\s*(?:from\s+(\.+|elab(?:\.\w+)*)\s+import\s+(.+)|import\s+elab\.(\w+))",
                        re.MULTILINE)


def _imports(path: Path) -> set[str]:
    """文件里引用的 elab 包内模块名（相对 import 视为包内）。"""
    src = path.read_text(encoding="utf-8")
    out: set[str] = set()
    for m in _IMPORT_RE.finditer(src):
        dots, names, direct = m.group(1) or "", m.group(2) or "", m.group(3) or ""
        if direct:
            out.add(direct)
            continue
        if dots:
            # from . import a, b  /  from .pkg import x
            head = dots.lstrip(".")
            if head:
                out.add(head.split(".")[0])
            else:
                for name in names.split(","):
                    token = name.strip().split(" as ")[0].strip()
                    if token and token.isidentifier():
                        out.add(token)
        elif names:
            out.add(names.split(",")[0].strip().split(" as ")[0].strip())
    return out


class KernelLayerTest(unittest.TestCase):
    def test_flow_is_vocabulary_leaf(self) -> None:
        """流程词汇不依赖任何实现模块（否则编排改动会牵动词汇）。"""
        deps = _imports(ELAB / "flow.py")
        self.assertEqual(deps, set(), f"flow.py 应为叶子模块，实际 import：{sorted(deps)}")

    def test_errors_is_value_type_leaf(self) -> None:
        deps = _imports(ELAB / "errors.py")
        self.assertEqual(deps, set(), f"errors.py 应为叶子模块，实际 import：{sorted(deps)}")

    def test_data_layers_do_not_import_run(self) -> None:
        """``subst`` / ``provider`` 是数据/文本层：不得反向依赖编排层 ``run``。"""
        for name in ("subst.py", "provider.py"):
            deps = _imports(ELAB / name)
            self.assertNotIn(
                "run", deps,
                f"{name} 不得 import run（数据层依赖编排层会把 provider↔run 变回环）")

    def test_debugstore_does_not_import_session(self) -> None:
        """持久化层不认识会话运行时（错误类型已下沉 errors.py）。"""
        deps = _imports(ELAB / "debugstore.py")
        self.assertNotIn("debugsession", deps,
                         "debugstore 不得 import debugsession（DebugError 走 elab.errors）")

    def test_kernel_never_imports_cockpit(self) -> None:
        """业务层不得反向依赖 HTTP 载体。"""
        offenders = []
        for path in ELAB.glob("*.py"):
            if "cockpit" in _imports(path):
                offenders.append(path.name)
        self.assertEqual(offenders, [], f"内核模块 import 了 cockpit：{offenders}")

    def test_serialmeta_is_in_kernel_not_server(self) -> None:
        """串口词汇表住在内核（与 flow.py 对称），server 只引用。"""
        src = (ROOT / "cockpit" / "server.py").read_text(encoding="utf-8")
        self.assertNotRegex(src, r"(?m)^SERIAL_META\s*=\s*\{",
                            "cockpit/server.py 不得内联 SERIAL_META（唯一事实源在 elab/serialmeta.py）")
        self.assertRegex(src, r"from\s+elab\.serialmeta\s+import\s+SERIAL_META",
                         "cockpit/server.py 必须从 elab.serialmeta 引用串口词汇表")


# ── 包发现族的分层（架构审查 P2-a，2026-12-12）──────────────────────
#: **延迟**（函数内）导入且闭合成环的边 —— 必须逐条登记，并写清"为什么可以延迟"。
#: 语义：延迟边在 import 期不执行，不会造成 ImportError；它只说明"两个模块
#: 互相用得上"。登记后，新增环会让测试失败，逼作者先想清楚再写。
#: 顶层 import 闭合成环 = 硬环，**不存在豁免**（见 test_no_hard_import_cycle）。
SOFT_EDGES_ALLOWED = {
    ("config", "pkg"): "受控倒置：配置层只经 config._pkg() 单点取包视图",
    ("pkg", "skillgen"): "安装后重生成平台 skill，用时再取",
}


def _edges() -> dict[tuple[str, str], dict[str, int]]:
    """``(src, dst) -> {"top": n, "lazy": n}``（相对 import 也算包内）。"""
    out: dict[tuple[str, str], dict[str, int]] = {}
    for path in ELAB.glob("*.py"):
        name = path.stem
        tree = ast.parse(path.read_text(encoding="utf-8"))

        def hit(dst: str, lazy: bool) -> None:
            key = (name, dst)
            rec = out.setdefault(key, {"top": 0, "lazy": 0})
            rec["lazy" if lazy else "top"] += 1

        def visit(node, in_func: bool) -> None:
            for ch in ast.iter_child_nodes(node):
                if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    visit(ch, True)          # 函数体内的 import 是延迟的
                elif isinstance(ch, ast.ImportFrom):
                    targets: set[str] = set()
                    if ch.level:             # 相对：from .pkg import x / from . import pkg
                        if ch.module:
                            targets.add(ch.module.split(".")[0])
                        else:
                            targets.update(a.name.split(".")[0] for a in ch.names)
                    elif ch.module and ch.module.startswith("elab."):
                        targets.add(ch.module.split(".")[1])
                    for t in targets:
                        if t != name:
                            hit(t, in_func)
                elif isinstance(ch, ast.Import):
                    for a in ch.names:
                        if a.name.startswith("elab."):
                            t = a.name.split(".")[1]
                            if t != name:
                                hit(t, in_func)
                else:
                    visit(ch, in_func)

        visit(tree, False)
    return out


def _reachable(edges, only_top: bool = False) -> dict[str, set[str]]:
    """传递闭包：``a -> {b | a 可达 b}``。"""
    graph: dict[str, set[str]] = {}
    for (a, b), kinds in edges.items():
        if only_top and kinds["top"] == 0:
            continue
        graph.setdefault(a, set()).add(b)
    out: dict[str, set[str]] = {}
    for start in graph:
        seen: set[str] = set()
        stack = list(graph[start])
        while stack:
            node = stack.pop()
            if node in seen:
                continue
            seen.add(node)
            stack.extend(graph.get(node, ()))
        out[start] = seen
    return out


class PackDiscoveryLayeringTest(unittest.TestCase):
    """``packio ← market ← pkg ← config``：环只能以登记过的延迟边存在。"""

    def test_packio_is_manifest_leaf(self) -> None:
        """清单叶子不得反向认识安装器 / 市场 / 生成器。"""
        deps = _imports(ELAB / "packio.py")
        self.assertEqual(deps & {"pkg", "market", "skillgen"}, set(),
                         f"packio 必须只依赖 _yaml/config，实际 import：{sorted(deps)}")

    def test_market_does_not_import_installer(self) -> None:
        """市场只读清单与算哈希，不认识 install / remove / set_active。"""
        deps = _imports(ELAB / "market.py")
        self.assertNotIn("pkg", deps,
                         "market 不得 import pkg（清单能力走 elab.packio）")

    def test_market_only_depends_on_vocabulary(self) -> None:
        """市场层只依赖词汇叶子 + 清单层，不依赖配置树（否则又会被卷进环）。"""
        deps = _imports(ELAB / "market.py")
        self.assertNotIn("config", deps,
                         "market 不得 import config（ElabError 走 elab.errors，路径走 elab.paths）")
        self.assertTrue(deps <= {"packio", "errors", "paths", "_yaml"},
                        f"market 的依赖超出词汇/清单层：{sorted(deps)}")

    def test_paths_is_value_leaf(self) -> None:
        """``paths.py`` 是纯函数叶子：不 import 任何 elab 模块。"""
        self.assertEqual(_imports(ELAB / "paths.py"), set(),
                         "paths.py 应只依赖标准库（os）")

    def test_pkg_keeps_manifest_reexports(self) -> None:
        """``pkg.read_manifest`` 等兼容导出必须仍指向同一份实现。"""
        from elab import packio, pkg
        for name in ("read_manifest", "validate_manifest", "refs_in_pack",
                     "tree_hash", "satisfies", "PackError"):
            self.assertIs(getattr(pkg, name), getattr(packio, name),
                          f"pkg.{name} 必须与 packio.{name} 是同一对象")

    def test_config_has_single_pack_seam(self) -> None:
        """配置层只允许一处 ``from . import pkg``，且必须在函数体内。"""
        src = (ELAB / "config.py").read_text(encoding="utf-8")
        hits = re.findall(r"(?m)^(\s*)from \. import pkg\b", src)
        self.assertEqual(len(hits), 1,
                         f"config.py 里 from . import pkg 应恰好 1 处，实际 {len(hits)} 处")
        self.assertTrue(hits[0], "该 import 必须在函数体内（模块顶部会与 pkg 成硬环）")

    def test_no_hard_import_cycle(self) -> None:
        """**顶层** import 构成的图必须无环（延迟边不算——它在 import 期不执行）。"""
        edges = _edges()
        reach = _reachable(edges, only_top=True)
        hard = sorted((a, b) for (a, b), kinds in edges.items()
                      if kinds["top"] and a in reach.get(b, set()))
        self.assertEqual(hard, [],
                         f"出现硬 import 环（顶层 import 互相依赖）：{hard}")

    def test_lazy_cycles_are_registered(self) -> None:
        """每个闭合环的延迟边都必须登记在 SOFT_EDGES_ALLOWED，且登记不许腐化。"""
        edges = _edges()
        reach = _reachable(edges)
        closing = {(a, b) for (a, b), kinds in edges.items()
                   if kinds["top"] == 0 and a in reach.get(b, set())}
        unregistered = sorted(closing - set(SOFT_EDGES_ALLOWED))
        self.assertEqual(unregistered, [],
                         f"出现未登记的延迟环边：{unregistered}（确认无副作用后登记并写理由）")
        stale = sorted(set(SOFT_EDGES_ALLOWED) - closing)
        self.assertEqual(stale, [], f"登记已失效（不再是环边），请从白名单删除：{stale}")


if __name__ == "__main__":
    unittest.main()
