"""模板替换与路径计算 —— **纯文本/路径层**，不认识"步骤"，也不认识"编排"。

为什么单独成模块（架构审查 2026-12-12 P1-a）：

* 这两件事原先住在 ``run.py``，而 ``provider.py``（声明式数据解析器）为了做
  ``${...}`` 替换与 runs 目录计算，不得不反向 ``import run`` —— 数据层依赖编排层，
  正是 AGENTS §5「provider 只是数据」被侵蚀的形态，也让 ``provider ↔ run`` 成了环。
* 这里只依赖 ``config``（读 L0 主机事实源），因此 provider / plan / flash / CLI
  都能直接引用，**没有任何方向问题**。

``subst`` 只做三件事：
  1. ``sub_text``：项目模板变量 + ``${env:NAME}`` + ``${host:...}``，解析到稳定为止；
  2. ``host_value``：``${host:...}`` 的单次解析（Host 属性优先，其次 yaml 点路径）；
  3. ``runs_dir_for``：运行产物目录（``cockpit.runs_dir`` 可覆盖）。

★ 报错类型是 ``SubstError``（``ElabError`` 子类）。``run.py`` 另有一层包装把
  它转成 ``RunError``，保持既有调用方的 ``except RunError`` 语义不变。
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from .config import Config, ElabError, Host, to_fwd


class SubstError(ElabError):
    """模板/路径解析失败（未知模板、未定义环境变量、未定义主机事实源）。"""


#: ``${env:NAME}`` 模板（``tools.<name>.env`` → 进程环境依次查找）。
ENV_REF_RE = re.compile(r"\$\{env:([A-Za-z_][A-Za-z0-9_]*)\}")
#: ``${host:tools.idf.python}`` —— 引用 L0 主机事实源，项目 YAML 不写死路径。
HOST_REF_RE = re.compile(r"\$\{host:([^}]+)\}")

#: ``${host:...}`` 的短名 → Host 属性（Host 属性已含环境变量覆盖）。
HOST_ALIASES: dict[str, str] = {
    "idf.python": "idf_python",
    "idf.path": "idf_root",
    "idf.idf_path": "idf_root",
    "idf.root": "idf_root",
    "idf.tools_path": "idf_tools_path",
    "idf.version": "idf_version",
    "idf.venv": "idf_venv",
    "gdb_riscv": "gdb_riscv",
    "gdb_riscv.path": "gdb_riscv",
    "openocd_esp32": "openocd_esp32",
    "openocd_esp32.path": "openocd_esp32",
    "openocd_esp32.scripts": "openocd_esp32_scripts",
}


def runs_dir_for(cfg: Config) -> Path:
    """运行产物目录（技术方案 §4.3.4）。

    可在 ``elab.host.yaml`` 用 ``cockpit.runs_dir`` 覆盖；默认 ``.work/.cockpit/runs``。
    """
    override = ((cfg.host or {}).get("cockpit") or {}).get("runs_dir")
    if override:
        return Path(cfg.resolve(override, {"ELAB_ROOT": to_fwd(cfg.root)}))
    return Path(cfg.root) / ".work" / ".cockpit" / "runs"


def host_value(cfg: Config, key: str) -> str:
    """``${host:...}`` → L0 主机事实源（Host 属性优先，其次 yaml 点路径）。"""
    host = Host(cfg)
    attr = HOST_ALIASES.get(key) or key.replace("-", "_").replace(".", "_")
    if hasattr(host, attr):
        val = getattr(host, attr)
        if isinstance(val, str) and val.strip():
            return val
    node = cfg.host
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            node = None
            break
        node = node[part]
    if isinstance(node, str) and node.strip():
        return cfg.resolve(node)
    raise SubstError(f"未定义的主机事实源 ${{host:{key}}}（见 elab.host.yaml）")


def sub_text(s: str, subs: dict, env_spec: dict, name: str,
             cfg: Config | None = None) -> str:
    """项目模板变量 + ``${env:NAME}`` + ``${host:...}``。

    三者可能互相嵌套（如 ``IDF_PATH: "${host:tools.idf.idf_path}"``），
    故解析到稳定为止；命中不到就 fail-fast，不把 ``${...}`` 漏给子进程。
    """
    for k, v in subs.items():
        s = s.replace("${" + k + "}", v)

    def _repl(m: re.Match) -> str:
        key = m.group(1)
        if key in env_spec:
            return str(env_spec[key])
        if key in os.environ:
            return os.environ[key]
        raise SubstError(f"tools.{name} 引用了未定义环境变量 ${{env:{key}}}")

    def _host_repl(m: re.Match) -> str:
        if cfg is None:
            raise SubstError(f"tools.{name} 无法解析 ${{host:{m.group(1)}}}（缺少配置上下文）")
        return host_value(cfg, m.group(1))

    for _ in range(10):
        new = ENV_REF_RE.sub(_repl, s)
        new = HOST_REF_RE.sub(_host_repl, new)
        if new == s:
            break
        s = new
    # ★ fail-fast：未知命名空间不允许漏给子进程（技术方案 §4.5.4）。
    #   ``${json_args:...}`` 是整段 argv 展开，留到 _expand_json_args 处理。
    bad = re.search(r"\$\{(?!json_args:)[^{}]+\}", s)
    if bad:
        raise SubstError(
            f"tools.{name} 引用了未知模板 {bad.group(0)}"
            f"（可用：项目变量 / ${{env:...}} / ${{host:...}} / ${{chip.*}}）")
    return s
