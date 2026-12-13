"""elab.config —— 配置加载与变量插值（L0 主机层 / L1 芯片层 / L4 项目层）。

设计要点
--------
- **唯一主机事实源**：所有主机路径只在 ``elab.host.yaml`` 写一次，
  其余层只允许用 ``${...}`` 引用，禁止各自拼绝对路径。
- **变量插值**：``${ELAB_ROOT}`` = 本目录（elab-flow/）；项目作用域内还可用
  ``${root}`` / ``${work_dir}`` / ``${name}`` / ``${project_name}``。
  未命中的 ``${X}`` 回退到环境变量 ``X``；再未命中则原样保留（便于 doctor 报错）。
- 路径一律输出**正斜杠**形式（cmake / ninja / gcc 均接受），
  需要进 PATH 时另用 :func:`to_os_path`。
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

from . import _yaml
from .errors import ElabError                  # noqa: F401  (兼容导出：config.ElabError)
from .paths import to_fwd, to_os_path          # noqa: F401  (兼容导出：config.to_fwd)

_VAR_RE = re.compile(r"\$\{([^}]+)\}")


def _env_path(name: str) -> str:
    """读路径类环境变量覆盖：空 / 全空白视为未设置（回退 yaml 事实源）。"""
    return (os.environ.get(name) or "").strip()


def _pkg():
    """配置层对数据层的**唯一**入口（受控倒置，架构审查 P2-a）。

    为什么允许这一处倒置：``cfg.packs`` / ``cfg.chips`` / ``cfg.active_pack``
    有 90+ 调用点、20+ 处 ``Config()`` 构造（server 热重载、CLI、adapt、tests），
    把芯片目录整体搬进 ``pkg.catalog`` 的回归面远大于"少一条延迟边"的收益。
    折中是三条硬约束：

      1. 整份模块只允许出现这一个 ``from . import pkg``（由
         ``tests/test_kernel_layers.py`` 钉住，防止各处又长出新的倒置）；
      2. 必须**函数内**导入——``pkg`` 顶层 import 了本模块，放模块顶部即硬环；
      3. 只转发调用，不复制任何包发现 / 启用逻辑（唯一实现在 ``elab.pkg``）。
    """
    from . import pkg
    return pkg


class Config:
    """elab-flow 配置树。

    ``root`` 默认取本文件所在包的上一级（= ``elab-flow/``），
    也可由环境变量 ``ELAB_ROOT`` 覆盖（CI 场景）。
    """

    def __init__(self, root=None):
        if root is None:
            root = os.environ.get("ELAB_ROOT")
        if root is None:
            root = Path(__file__).resolve().parents[2]  # services/elab/config.py -> elab-flow
        self.root = Path(root).resolve()
        self._host = None
        self._chips = None
        self._all_chips = None
        self._pinned_chips: dict[str, dict] = {}
        self._projects = None
        self._packs = None

    # ── L0 主机层 ────────────────────────────────────────────────
    @property
    def host_path(self) -> Path:
        return Path(os.environ.get("ELAB_HOST") or (self.root / "elab.host.yaml"))

    @property
    def host(self) -> dict:
        if self._host is None:
            if not self.host_path.exists():
                raise ElabError(f"找不到主机配置：{self.host_path}")
            self._host = _yaml.load_file(self.host_path) or {}
            self._host["_path"] = to_fwd(self.host_path)
        return self._host

    # ── L1 芯片层：只来自已安装的适配包 ────────────────────────────
    @property
    def pack_roots(self) -> list[Path]:
        """适配包搜索根（见 ``elab.pkg.pack_roots``）。"""
        return _pkg().pack_roots(self)

    @property
    def packs(self) -> dict[str, dict]:
        """已发现的适配包 ``{name: record}``（不校验、不安装）。"""
        if self._packs is None:
            self._packs = _pkg().discover(self)
        return self._packs

    @property
    def active_pack(self) -> dict | None:
        """当前启用的适配包（``packs/installed/active.json``；一次只启用一套）。"""
        return _pkg().active_pack(self, self.packs)

    def _load_chips(self, records: list[dict]) -> dict:
        """从给定包记录加载 ``{ref|id: chip}``（含跨包重复校验）。

        ``records`` 是 ``pkg.discover`` 返回的记录（字段 ``dir`` / ``name``）。
        """
        out: dict[str, dict] = {}
        by_ref: dict[str, str] = {}
        by_id: dict[str, str] = {}
        for rec in records:
            chips_dir = Path(rec["dir"]) / "chips"
            if not chips_dir.is_dir():
                continue
            for path in sorted(chips_dir.rglob("*.yaml")):
                chip = _yaml.load_file(path) or {}
                if "id" not in chip:
                    raise ElabError(f"芯片文件缺少 id：{path}")
                path_s = to_fwd(path)
                ref = f"{chip.get('vendor')}/{chip['id']}"
                if ref in by_ref and by_ref[ref] != path_s:
                    raise ElabError(
                        f"芯片 {ref} 在多个适配包中重复：{by_ref[ref]} 与 {path_s}")
                if chip["id"] in by_id and by_id[chip["id"]] != path_s:
                    raise ElabError(
                        f"芯片 id {chip['id']} 在多个适配包中重复："
                        f"{by_id[chip['id']]} 与 {path_s}")
                by_ref[ref] = path_s
                by_id[chip["id"]] = path_s
                chip["_path"] = path_s
                chip["_pack"] = rec["name"]
                out[ref] = chip
                out.setdefault(chip["id"], chip)
        return out

    @property
    def chips(self) -> dict:
        """返回 ``{ref: chip}``，ref 同时支持 ``vendor/id`` 与裸 ``id``。

        ★ 骨架仓**不再直读根目录 ``chips/``**：芯片数据只来自**当前启用**的
          那个适配包（``packs/installed/active.json``）—— 一次只启用一套，其余
          已装包仍留在本地，切换只需改启用状态。没有启用包时返回空字典，
          这就是"通用工具链"的形态。
        """
        if self._chips is None:
            active = self.active_pack
            self._chips = self._load_chips([active] if active else [])
        return self._chips

    @property
    def all_chips(self) -> dict:
        """**所有已安装包**的芯片视图（只读）。

        ★ 与 ``chips`` 的区别：``chips`` 只含当前启用包（项目运行时口径）；
          ``all_chips`` 供 ``adapt`` 探测使用 —— 接一颗新芯片的第一件事不该先
          切换 active（adapter 产出的是固定包项目，运行时不看 active）。
        """
        if self._all_chips is None:
            self._all_chips = self._load_chips(list(self.packs.values()))
        return self._all_chips

    @property
    def vendor_fingerprints(self) -> list[dict]:
        """**所有已安装包**声明的厂商指纹（adapt 探测器的唯一事实源）。

        ★ 不用 active 包口径：adapt 要在「当前启用 stm32」时也能识别 ESP-IDF
          工程，否则接新芯片前得先切换 active —— 顺序反了。
        """
        out: list[dict] = []
        for rec in self.packs.values():
            man = rec.get("manifest") or {}
            for fp in man.get("vendor_fingerprints") or []:
                if not isinstance(fp, dict):
                    continue
                item = dict(fp)
                item["vendor"] = man.get("vendor") or ""
                item["pack"] = rec.get("name") or ""
                out.append(item)
        return out

    # ── L4 项目层 ────────────────────────────────────────────────
    @property
    def projects(self) -> dict:
        if self._projects is None:
            out: dict[str, dict] = {}
            for path in sorted((self.root / "projects").glob("*.yaml")):
                proj = _yaml.load_file(path) or {}
                if "name" not in proj:
                    raise ElabError(f"项目文件缺少 name：{path}")
                proj["_path"] = to_fwd(path)
                out[proj["name"]] = proj
            self._projects = out
        return self._projects

    # ── 插值 ─────────────────────────────────────────────────────
    def project_ctx(self, proj: dict) -> dict:
        """构造项目作用域插值上下文（已解析的绝对值）。"""
        root = to_fwd(self.resolve(proj["root"], {}))
        build = proj.get("build") or {}
        ctx = {
            "ELAB_ROOT": to_fwd(self.root),
            "root": root,
            "name": proj.get("name", ""),
            "project_name": build.get("project_name", proj.get("name", "")),
        }
        # work_dir 可能自身引用 ${ELAB_ROOT}
        ctx["work_dir"] = to_fwd(self.resolve(build.get("work_dir", ""), ctx))
        return ctx

    def resolve(self, value, ctx: dict | None = None):
        """递归插值 ``${...}``。非字符串原样返回。"""
        if not isinstance(value, str):
            return value
        ctx = ctx or {}

        def sub(m: re.Match) -> str:
            key = m.group(1)
            if key in ctx:
                return str(ctx[key])
            if key == "ELAB_ROOT":
                return to_fwd(self.root)
            if key in os.environ:
                return os.environ[key]
            return m.group(0)

        for _ in range(10):
            new = _VAR_RE.sub(sub, value)
            if new == value:
                break
            value = new
        return value

    def resolve_deep(self, node, ctx: dict | None = None):
        """对整个 dict/list 递归插值。"""
        if isinstance(node, dict):
            return {k: self.resolve_deep(v, ctx) for k, v in node.items()}
        if isinstance(node, list):
            return [self.resolve_deep(v, ctx) for v in node]
        return self.resolve(node, ctx)

    # ── 组合视图 ─────────────────────────────────────────────────
    def resolved_project(self, name: str) -> dict:
        """取项目并完成全部插值（含 host 派生值）。"""
        if name not in self.projects:
            known = ", ".join(sorted(self.projects)) or "(无)"
            raise ElabError(f"未知项目：{name}（可选：{known}）")
        proj = dict(self.projects[name])
        ctx = self.project_ctx(proj)
        proj = self.resolve_deep(proj, ctx)
        proj["_ctx"] = ctx
        return proj

    def chip_of(self, proj: dict) -> dict:
        """按项目解析芯片；项目可写 ``pack: vendor/platform`` **固定包**。

        固定包解析**只读**包目录、不改 ``active.json``：不同项目可以并行
        使用不同适配包（STM32 与 ESP32 不必互相切换）。
        """
        ref = proj.get("chip")
        pinned = str(proj.get("pack") or "").strip()
        if pinned:
            rec = self.packs.get(pinned)
            if not rec:
                raise ElabError(
                    f"项目 {proj.get('name')} 固定包未安装：{pinned}"
                    f"（先执行 elab pkg install {pinned}）")
            cache = self._pinned_chips.get(pinned)
            if cache is None:
                cache = self._load_chips([rec])
                self._pinned_chips[pinned] = cache
            chip = cache.get(ref) or cache.get(str(ref).split("/")[-1])
            if chip:
                return chip
            known = ", ".join(sorted(k for k in cache if "/" in k)) or "(无)"
            raise ElabError(
                f"包 {pinned} 内没有芯片 {ref}（包内芯片：{known}）")
        if ref not in self.chips:
            if not self.packs:
                hint = ("—— 尚未安装任何芯片适配包；先 "
                        "`elab pkg search` 然后 `elab pkg install <vendor>/<platform>`")
            else:
                known = ", ".join(sorted(k for k in self.chips if "/" in k)) or "(无)"
                hint = f"（已安装包中的芯片：{known}）"
            raise ElabError(f"项目 {proj.get('name')} 引用了未知芯片：{ref}{hint}")
        return self.chips[ref]


class Host:
    """L0 主机层的**已解析视图**：把 elab.host.yaml 变成可直接用的路径。

    每个主机路径都可以被环境变量覆盖（DSH 插件的「一键环境包」用这条缝：
    工具解到 ``~/.dsh/elab/env/<id>`` 后只注入环境变量，**不改**仓库里的
    ``elab.host.yaml``）：

    | 变量 | 覆盖 |
    |---|---|
    | ``ELAB_ARM_GCC_ROOT`` | ``toolchains.arm-none-eabi.root``（bin 随之派生） |
    | ``ELAB_CMAKE`` | ``tools.cmake.path`` |
    | ``ELAB_NINJA`` | ``tools.ninja.path`` |
    | ``ELAB_OPENOCD`` | ``tools.openocd.path`` |
    | ``ELAB_OPENOCD_SCRIPTS`` | ``tools.openocd.scripts`` |
    """

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.data = cfg.host
        self.raw = self.data
        self._resolve_env()

    def _resolve_env(self):
        os_name = (self.data.get("host") or {}).get("os", "auto")
        if os_name in (None, "", "auto"):
            if os.name == "nt":
                os_name = "windows"
            else:
                os_name = "macos" if sys.platform == "darwin" else "linux"
        self.os = os_name
        self.is_windows = self.os == "windows"

        ext = (self.data.get("host") or {}).get("exec_ext", "auto")
        if ext in (None, "", "auto"):
            ext = ".exe" if self.is_windows else ""
        self.exec_ext = ext

    # ── 工具链 ───────────────────────────────────────────────────
    def toolchain(self, name: str) -> dict:
        return (self.data.get("toolchains") or {}).get(name) or {}

    @property
    def gcc(self) -> dict:
        return self.toolchain("arm-none-eabi")

    @property
    def gcc_root(self) -> str:
        root = _env_path("ELAB_ARM_GCC_ROOT") or self.gcc.get("root", "")
        return to_fwd(root)

    @property
    def gcc_bin(self) -> str:
        return f"{self.gcc_root}/bin"

    def _gb(self, tool: str) -> str:
        return f"{self.gcc_bin}/{tool}{self.exec_ext}"

    @property
    def cc(self) -> str:
        return self._gb("arm-none-eabi-gcc")

    @property
    def objcopy(self) -> str:
        return self._gb("arm-none-eabi-objcopy")

    @property
    def size(self) -> str:
        return self._gb("arm-none-eabi-size")

    @property
    def gdb(self) -> str:
        spec = (self.data.get("tools") or {}).get("gdb") or {}
        src = spec.get("from", "arm-none-eabi")
        if src == "arm-none-eabi":
            return self._gb("arm-none-eabi-gdb")
        return spec.get("path", "")

    @property
    def gdb_riscv(self) -> str:
        """RISC-V 调试器（ESP-IDF 自带 riscv32-esp-elf-gdb）。"""
        return (_env_path("ELAB_GDB_RISCV")
                or ((self.data.get("tools") or {}).get("gdb_riscv") or {}).get("path", ""))

    # ── ESP-IDF（工程层工具链；主机侧只声明入口路径）────────────────
    @property
    def idf(self) -> dict:
        return (self.data.get("tools") or {}).get("idf") or {}

    @property
    def idf_python(self) -> str:
        return _env_path("ELAB_IDF_PYTHON") or self.idf.get("python", "")

    @property
    def idf_root(self) -> str:
        return _env_path("ELAB_IDF_PATH") or self.idf.get("idf_path", "")

    @property
    def idf_tools_path(self) -> str:
        return _env_path("ELAB_IDF_TOOLS_PATH") or self.idf.get("tools_path", "")

    @property
    def idf_version(self) -> str:
        return _env_path("ELAB_IDF_VERSION") or self.idf.get("version", "")

    @property
    def idf_venv(self) -> str:
        """ESP-IDF 的 Python venv 根（``IDF_PYTHON_ENV_PATH``）。

        idf.py 会逐字符比较它与 ``sys.prefix``，必须保留宿主原生分隔符
        （正斜杠会被判成"不是同一个 venv"）。
        """
        v = _env_path("ELAB_IDF_VENV") or self.idf.get("venv", "")
        if v:
            return v
        py = self.idf_python
        return str(Path(py).parent.parent) if py else ""

    # ── 主机工具 ─────────────────────────────────────────────────
    @property
    def cmake(self) -> str:
        return (_env_path("ELAB_CMAKE")
                or ((self.data.get("tools") or {}).get("cmake") or {}).get("path", "auto"))

    @property
    def cmake_min(self) -> str:
        return ((self.data.get("tools") or {}).get("cmake") or {}).get("min", "3.15")

    @property
    def ninja(self) -> str:
        return (_env_path("ELAB_NINJA")
                or ((self.data.get("tools") or {}).get("ninja") or {}).get("path", ""))

    @property
    def openocd(self) -> str:
        return (_env_path("ELAB_OPENOCD")
                or ((self.data.get("tools") or {}).get("openocd") or {}).get("path", ""))

    @property
    def openocd_scripts(self) -> str:
        return (_env_path("ELAB_OPENOCD_SCRIPTS")
                or ((self.data.get("tools") or {}).get("openocd") or {}).get("scripts", ""))

    @property
    def openocd_esp32(self) -> str:
        """ESP-IDF 自带 OpenOCD（与 ARM 那份是两套脚本，不能混用）。

        ★ 业务代码请改用 ``elab.toolbinding.openocd(host, chip)``：用哪套由**包声明**
          （``debug.tools.openocd``）决定；本属性只作为 Host 的原始取值保留。
        """
        return (_env_path("ELAB_OPENOCD_ESP32")
                or ((self.data.get("tools") or {}).get("openocd_esp32") or {}).get("path", ""))

    @property
    def openocd_esp32_scripts(self) -> str:
        return (_env_path("ELAB_OPENOCD_ESP32_SCRIPTS")
                or ((self.data.get("tools") or {}).get("openocd_esp32") or {}).get("scripts", ""))

    @property
    def probes(self) -> dict:
        return (self.data.get("probes") or {}).get("list") or {}

    def tool(self, name: str) -> dict:
        """按名字取任意主机工具（``tools.<name>``，含环境变量覆盖）。

        ★ 给"包声明工具键"用（架构审查 P1-b）：内核不该知道 ``openocd_esp32``
          这类厂商名，只该知道"芯片包说用哪个 tools 键"。环境覆盖规则与既有
          属性一致：``ELAB_<NAME>`` → ``path``，``ELAB_<NAME>_SCRIPTS`` → ``scripts``。
        """
        spec = (self.data.get("tools") or {}).get(name)
        if not isinstance(spec, dict):
            return {}
        out = dict(spec)
        key = str(name).upper().replace("-", "_")
        if _env_path(f"ELAB_{key}"):
            out["path"] = _env_path(f"ELAB_{key}")
        if _env_path(f"ELAB_{key}_SCRIPTS"):
            out["scripts"] = _env_path(f"ELAB_{key}_SCRIPTS")
        return out

    @property
    def default_probe(self) -> str:
        """新接入工程默认使用哪个探针（L0 的 ``probes.default``）。"""
        return str((self.data.get("probes") or {}).get("default") or "").strip()

    def probe(self, name: str) -> dict:
        return self.probes.get(name) or {}

    @property
    def serial(self) -> dict:
        return self.data.get("serial") or {}

    # ── SVD ─────────────────────────────────────────────────────
    @property
    def svd_roots(self) -> list[str]:
        """SVD 搜索根（L0 声明）。chip.yaml 只写文件名，目录在这里。"""
        return [to_fwd(p) for p in (self.data.get("svd_roots") or [])]

    def resolve_svd(self, name):
        """按文件名在 svd_roots 下查找；也接受 chip.yaml 直接给绝对路径。"""
        if not name:
            return None
        p = Path(str(name))
        if p.is_absolute():
            return to_fwd(p) if p.exists() else None
        for root in self.svd_roots:
            cand = Path(root) / str(name)
            if cand.exists():
                return to_fwd(cand)
        return None

    # ── PATH ─────────────────────────────────────────────────────
    def path_prepend(self) -> list[str]:
        """按 D1 决策，返回需要前置进 PATH 的目录（原生路径形式）。"""
        dirs = []
        if self.gcc.get("prepend_path", True) and self.gcc_root:
            dirs.append(self.gcc_bin)
        return dirs

    def build_env(self) -> dict:
        """构造子进程环境：前置工具链 bin，并注入 ELAB_* 事实。"""
        env = dict(os.environ)
        prepend = [to_os_path(d) for d in self.path_prepend() if d]
        if prepend:
            env["PATH"] = os.pathsep.join(prepend + [env.get("PATH", "")])
        env["ELAB_ARM_GCC_ROOT"] = self.gcc_root
        env["ELAB_ROOT"] = to_fwd(self.cfg.root)
        return env
