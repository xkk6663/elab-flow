"""调试/烧录工具的**绑定解析** —— pack 声明用哪个主机工具键，内核照着取。

为什么需要（架构审查 2026-12-12 P1-b）：

``flash.py`` / ``plan.py`` / ``doctor.py`` 里各自写着

    esp_idf = backend in ("esp-idf", "idf")
    openocd = (host.openocd_esp32 or host.openocd) if esp_idf else host.openocd

"哪个 backend 用哪套工具"是**数据**，不是代码。写在代码里的后果：再加一个自带
工具链的厂商，就得改内核并重发版 —— 违反 AGENTS §5「加一颗芯片 = 加一份数据」。
于是把这段判断收敛到本模块**一处**，其余模块只问"这次该用哪个键"。

声明形态（芯片适配包 ``packs/**/pack.yaml`` 的 ``chip.debug``）::

    debug:
      backend: esp-idf
      tools:                      # 可选；缺省 = ARM 默认（openocd / gdb）
        openocd: openocd_esp32
        openocd_scripts: openocd_esp32_scripts   # 仅用于自描述/错误提示
        gdb: gdb_riscv
      gdb_load: false             # 可选；缺省按"有没有 flash.images"推

★ 兼容期：包**未声明** ``tools`` 且 ``backend`` 是 ``esp-idf`` / ``idf`` 时，
  沿用历史映射（``LEGACY_ESP_IDF``），代价是厂商名在本文件出现一次 —— 但它是
  **显式标注的兼容层**，而不是散在三个业务模块里的分支。新包请显式声明 ``tools``，
  届时可删掉 ``LEGACY_ESP_IDF``（见 ``tests/test_toolbinding.py`` 的用例表）。
"""

from __future__ import annotations

#: 默认工具键（ARM/openocd 一套）：与 ``elab.host.yaml`` 的惯用名一致。
DEFAULT_OPENOCD = "openocd"
DEFAULT_GDB = "gdb"

#: ★ 兼容映射：ESP-IDF 自带 OpenOCD/GDB 与 ARM 那套是两份独立安装，不能混用。
#: 只在"包没声明 tools"时生效；包一旦声明，本表不参与。
LEGACY_ESP_IDF_BACKENDS = ("esp-idf", "idf")
LEGACY_ESP_IDF = {"openocd": "openocd_esp32", "gdb": "gdb_riscv",
                  "openocd_scripts": "openocd_esp32_scripts"}


def declared(chip: dict) -> dict:
    """取包声明的 ``debug.tools``（未声明/形状不对 → 空 dict）。"""
    dbg = (chip or {}).get("debug") or {}
    tools = dbg.get("tools")
    return dict(tools) if isinstance(tools, dict) else {}


def binding(chip: dict) -> dict:
    """本次该用哪些主机工具键：``{openocd, gdb, declared}``。

    ``declared=False`` 表示走默认/兼容映射（调用方可据此给出"建议显式声明"的提示）。
    """
    tools = declared(chip)
    backend = str(((chip or {}).get("debug") or {}).get("backend") or "")
    if tools:
        return {"openocd": str(tools.get("openocd") or DEFAULT_OPENOCD),
                "gdb": str(tools.get("gdb") or DEFAULT_GDB),
                "declared": True}
    if backend in LEGACY_ESP_IDF_BACKENDS:
        return {"openocd": LEGACY_ESP_IDF["openocd"],
                "gdb": LEGACY_ESP_IDF["gdb"], "declared": False}
    return {"openocd": DEFAULT_OPENOCD, "gdb": DEFAULT_GDB, "declared": False}


def openocd(host, chip: dict) -> dict:
    """``{name, path, scripts}`` —— 烧录/调试要用的 OpenOCD 与脚本目录。

    ``host`` 需提供 ``tool(name)``（``elab.config.Host``）；测试可传同形状的假对象。
    """
    name = binding(chip)["openocd"]
    spec = host.tool(name) or {}
    return {"name": name,
            "path": str(spec.get("path") or ""),
            "scripts": str(spec.get("scripts") or "")}


def gdb(host, chip: dict) -> str:
    """GDB 可执行文件路径。

    ★ ``gdb`` / ``gdb_riscv`` 两个键保留走 Host 属性：``gdb`` 支持
      ``from: arm-none-eabi`` 的路径探测（``host.gdb`` 会做），泛化的
      ``tool()`` 拿不到这层。其它键一律读 ``tools.<name>.path``。
    """
    name = binding(chip)["gdb"]
    if name == "gdb":
        return host.gdb or ""
    if name == "gdb_riscv":
        return host.gdb_riscv or ""
    return str((host.tool(name) or {}).get("path") or "")


def gdb_load(chip: dict, flash_images) -> bool:
    """GDB 会话是否 ``load`` 镜像。

    显式 ``debug.gdb_load`` 优先；否则沿用旧判据：ESP-IDF 的镜像已由 `idf.py flash`
    烧进 flash，不再 load；其余情况"没有声明 flash.images 才 load"。
    """
    dbg = (chip or {}).get("debug") or {}
    v = dbg.get("gdb_load")
    if isinstance(v, bool):
        return v
    if str(dbg.get("backend") or "") in LEGACY_ESP_IDF_BACKENDS:
        return False
    return not bool(flash_images)
