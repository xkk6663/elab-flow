"""elab.packimport —— 从厂商 CMSIS-Pack（``.pack`` / PDSC）生成芯片 YAML 草稿。

为什么要它
----------
接一颗新芯片，人肉成本几乎全在"抄事实"：flash/RAM 起止、core 型号、FPU、
SVD 文件名。这些**厂商自己已经写成机器可读的 PDSC**（CMSIS-Pack 描述文件），
每颗芯片都有。抄一遍不但慢，还会抄错（尤其 RAM 有两个 bank 时）。

本模块只做一件事：**把 PDSC 里可确定的事实映射成 ``chips/*.yaml`` 草稿**，
把 PDSC 里不存在的事实（``compiler_defines`` / ``linker.filename`` /
``openocd_target`` / ``ota_layout``）**明确标成 TODO**，绝不猜。

边界（AGENTS.md 规则 5/6/7）
---------------------------
* 产出的是**数据**（``packs/installed/<vendor>/<family>/``），不是代码；
  内核不 import 包内任何文件。
* 只读 PDSC **文本**：``.pack`` 是 zip，但我们用 ``ZipFile.read()`` 直接取那一个
  成员，**不解压任何文件到磁盘** —— 因此没有 Zip Slip 面，也不需要拷别人的 SVD。
* 生成的包**不自动启用**、不自动上传市场。晋升到 ``packs/official/**`` 由人决定。

PDSC 的继承模型（实测 ST DFP）
------------------------------
``<devices>`` → ``<family>`` → ``<subFamily>`` → ``<device>``，每级可覆盖
``processor`` / ``debug(svd)`` / ``memory``。ST 的 pack 里 ``processor`` 在 family、
``debug svd`` 在 subFamily、``memory`` 在 device —— 三级都要读。

与 probe-rs 路线（MICU-OmniProbe）的关键差异
-------------------------------------------
它把 FLM（Keil Flash 算法）抽出来自己执行，因此必须解压整个 pack 并重定位 blob。
我们烧录走 openocd，**flash driver 是 openocd 自己带的**，所以 FLM 只作为
"这个 pack 提供了几个算法"的信息记进报告，不参与生成 —— 省掉整个执行器。

陈旧检测
--------
产物首行固定写 ``# generated-by: elab-packimport/<SCANNER_VERSION>``。
映射规则一改就 bump 版本，``check_dir()`` 会把旧产物标成过期，
避免"内核升级了、用户手里的 YAML 还是旧规则"这种静默漂移。
"""

from __future__ import annotations

import json
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

#: 生成器版本。**改映射规则必须 +1**，否则旧产物不会被判过期。
SCANNER_VERSION = 1
SCANNER_TOOL = "elab-packimport"

GEN_LINE = f"# generated-by: {SCANNER_TOOL}/{SCANNER_VERSION}"
GEN_RE = re.compile(r"^#\s*generated-by:\s*" + re.escape(SCANNER_TOOL) + r"/(\d+)\s*$")

#: PDSC 里表示"没有 FPU"的取值。
NO_FPU = {"", "NO_FPU", "NONE", "NO"}


class PackImportError(ValueError):
    """PDSC / pack 无法解析。"""


# ── 数据模型 ─────────────────────────────────────────────────────────
@dataclass
class Memory:
    name: str
    start: int
    size: int
    access: str = ""


@dataclass
class Device:
    name: str
    family: str
    subfamily: str = ""
    core: str = ""
    core_version: str = ""
    fpu: str = ""
    mpu: str = ""
    arch: str = "arm"
    flash: Memory | None = None
    ram: Memory | None = None
    #: ``<feature type="Memory" name="RAM" n="131072">`` 给出的字节数。
    #: 实测 STM32F4 pack 的 device **只有 FLASH 一条 <memory>**，RAM 只在 feature 里
    #: 有大小、没有起始地址 —— 这是 pack 作者的写法差异，不是我们解析漏了。
    ram_hint: int = 0
    flash_hint: int = 0
    svd: str = ""
    algorithms: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def id(self) -> str:
        return _slug(self.name)


@dataclass
class PackInfo:
    pdsc: str = ""
    name: str = ""
    vendor: str = ""
    version: str = ""
    schema_version: str = ""
    source: str = ""


# ── 小工具 ───────────────────────────────────────────────────────────
def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (text or "").lower())


def _num(text: str | None) -> int | None:
    """PDSC 的数值有 ``0x1000`` / ``65536`` / ``"16"`` 三种写法。"""
    if text is None:
        return None
    s = str(text).strip()
    if not s:
        return None
    try:
        return int(s, 0)
    except ValueError:
        try:
            return int(float(s))
        except ValueError:
            return None


def _family_slug(name: str) -> str:
    """``STM32F1 Series`` → ``stm32f1``；``STM32F103`` → ``stm32f103``。"""
    s = (name or "").lower()
    s = re.sub(r"\b(series|family|value line|line)\b", "", s)
    return re.sub(r"[^a-z0-9]+", "", s)


def _platform_of(family: str, vendor: str) -> str:
    """``stm32f1`` → ``stm32``；``at32f421`` → ``at32``；猜不出就用 vendor。

    平台是"同一套 SDK/工具链"的聚合口径（一份平台 skill）。厂商命名习惯是
    「字母 + 两位数字系列 + 后续细分」，所以取前缀 `字母+2位数字` 对 ST/Artery/
    GigaDevice/Nordic 都成立；不成立时退到 vendor，并在 YAML 里标 TODO。
    """
    m = re.match(r"([a-z]+\d{2})", family or "")
    return m.group(1) if m else (vendor or "")


def _cpu_of(core: str) -> tuple[str, str]:
    """``Cortex-M4`` → (``arm``, ``cortex-m4``)；``RV32IMAC`` → (``riscv``, ...)。"""
    raw = (core or "").strip()
    low = raw.lower()
    if "riscv" in low or low.startswith("rv"):
        arch = "riscv"
    elif low.startswith("cortex-a"):
        arch = "arm"
    else:
        arch = "arm"
    return arch, re.sub(r"\s+", "", low)


def _fpu_of(dfpu: str) -> str:
    """PDSC 的 ``Dfpu`` 是 ``SP_FPU`` / ``DP_FPU`` / ``NO_FPU``。

    ★ 只能判"有没有硬件 FPU"，判不出 ``-mfpu=`` 具体型号（fpv4-sp-d16 还是
      fpv5-d16）—— 后者跟 core 版本走，PDSC 不直接给，所以留给 TODO。
    """
    return "none" if (dfpu or "").strip().upper() in NO_FPU else "hard"


def _pick_memory(mems: Iterable[Memory], kind: str) -> Memory | None:
    """按名字挑 flash / ram；名字不合习惯时退回 access 位。

    实测：ST 用 ``FLASH`` / ``RAM``，Keil DFP 常用 ``IROM1`` / ``IRAM1``，
    NXP 有 ``Flash`` / ``SRAM_U``。名字里带 RAM 的**必须**先于 access 判断，
    否则 ``RAM`` 的 ``access=rwx`` 也会命中 flash 分支。
    """
    items = list(mems)
    want_flash = kind == "flash"
    keys = ("FLASH", "IROM", "ROM", "CODE") if want_flash else ("RAM", "IRAM", "SRAM", "DATA")
    for m in items:
        up = (m.name or "").upper()
        if any(k in up for k in keys):
            if not want_flash and "FLASH" in up:
                continue
            return m
    for m in items:
        acc = (m.access or "").lower()
        has_exec = "x" in acc
        if want_flash and has_exec:
            return m
        if not want_flash and "w" in acc and not has_exec:
            return m
    return None


# ── 读取 pack / PDSC ─────────────────────────────────────────────────
def read_pdsc_text(path: str | Path) -> tuple[str, str]:
    """返回 ``(pdsc 文本, 来源描述)``。

    * 目录：找其中第一个 ``*.pdsc``
    * ``.pack`` / ``.zip``：只 ``read()`` 那一个成员，**不解压**
    * ``.pdsc``：直接读
    """
    p = Path(path)
    if not p.exists():
        raise PackImportError(f"路径不存在：{p}")
    if p.is_dir():
        hits = sorted(p.glob("*.pdsc")) or sorted(p.glob("*/*.pdsc"))
        if not hits:
            raise PackImportError(f"目录内没有 PDSC：{p}")
        return hits[0].read_text(encoding="utf-8", errors="replace"), hits[0].name
    if p.suffix.lower() in (".pack", ".zip"):
        try:
            with zipfile.ZipFile(p) as zf:
                names = [n for n in zf.namelist() if n.lower().endswith(".pdsc")]
                if not names:
                    raise PackImportError(f"压缩包内没有 PDSC：{p.name}")
                # 顶层那个就是包的描述文件；多个时取路径最短的（字面更"顶层"）
                names.sort(key=lambda n: (n.count("/"), len(n)))
                return zf.read(names[0]).decode("utf-8", "replace"), f"{p.name}!{names[0]}"
        except zipfile.BadZipFile as exc:
            raise PackImportError(f"不是合法的 pack/zip：{p.name}（{exc}）") from exc
    return p.read_text(encoding="utf-8", errors="replace"), p.name


def _attr(el, *keys: str, default: str = "") -> str:
    for k in keys:
        v = el.get(k)
        if v:
            return v
    return default


def _memories(el) -> list[Memory]:
    out: list[Memory] = []
    for m in el.findall("memory"):
        start, size = _num(m.get("start")), _num(m.get("size"))
        if start is None or not size:
            continue
        out.append(Memory(name=_attr(m, "name", "id"), start=start, size=size,
                          access=_attr(m, "access")))
    return out


def _feature_sizes(el) -> dict[str, int]:
    """从 ``<feature type="Memory" name="RAM" n="…">`` 取字节数（兜底来源）。

    ★ 只当提示用：``n`` 是大小，**不含起始地址**。写进 YAML 时 size 落实、origin 留 TODO，
      绝不把 0x20000000 这种"STM32 惯例"当事实写死（AT32/GD32 也常用，但那是猜）。
    """
    out: dict[str, int] = {}
    for f in el.findall("feature"):
        if (f.get("type") or "").lower() != "memory":
            continue
        name = (f.get("name") or "").lower()
        n = _num(f.get("n"))
        if not n:
            continue
        if "flash" in name:
            out.setdefault("flash", n)
        elif "ram" in name or "sram" in name:
            out.setdefault("ram", n)
    return out


def _debug_svd(el) -> str:
    dbg = el.find("debug")
    if dbg is None:
        return ""
    raw = _attr(dbg, "svd")
    if not raw:
        return ""
    # PDSC 里是包内相对路径（SVD/STM32F103.svd）；我们的 chips yaml 只记文件名，
    # 目录由 elab.host.yaml:svd_roots 提供（L0 主机事实源）。
    return raw.replace("\\", "/").rsplit("/", 1)[-1]


def parse_pdsc(text: str, *, source: str = "") -> tuple[PackInfo, list[Device]]:
    """解析 PDSC，按 ``family → subFamily → device`` 三级继承展开成设备列表。"""
    import xml.etree.ElementTree as ET

    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise PackImportError(f"PDSC 不是合法 XML：{exc}") from exc
    if root.tag != "package":
        raise PackImportError(f"PDSC 根元素应为 <package>，实际 {root.tag!r}")

    def _text(tag: str) -> str:
        el = root.find(tag)
        return (el.text or "").strip() if el is not None else ""

    # 版本不在顶层 <version>：STM32Cube 的 DFP 只在 <releases><release version=…> 里给。
    # ★ 不能用 `el.find(...) or Element()` 兜底 —— Element 的真值等于"有没有子元素"，
    #   空 <release/> 会被判为 False 然后被兜底吞掉。
    version = _text("version")
    if not version:
        rel = root.find("releases/release")
        version = _attr(rel, "version") if rel is not None else ""

    info = PackInfo(
        name=_text("name"),
        vendor=_text("vendor"),
        version=version,
        schema_version=_attr(root, "schemaVersion"),
        source=source,
    )

    devices: list[Device] = []
    holder = root.find("devices")
    if holder is None:
        raise PackImportError("PDSC 没有 <devices> 段")

    # 有些 pack 的 device 直接挂在 <devices> 下（无 family）
    def _inherit(*els) -> dict:
        got = {"core": "", "core_version": "", "fpu": "", "mpu": "", "svd": "",
               "memories": []}
        for el in els:
            if el is None:
                continue
            proc = el.find("processor")
            if proc is not None:
                got["core"] = got["core"] or _attr(proc, "Dcore")
                got["core_version"] = got["core_version"] or _attr(proc, "DcoreVersion")
                got["fpu"] = got["fpu"] or _attr(proc, "Dfpu")
                got["mpu"] = got["mpu"] or _attr(proc, "Dmpu")
            got["svd"] = got["svd"] or _debug_svd(el)
        return got

    def _close(dev_el, family_name: str, sub_name: str, chain: list) -> None:
        inh = _inherit(*chain)
        name = _attr(dev_el, "Dname", "Dvariant")
        if not name:
            return
        mems = _memories(dev_el)
        dev = Device(
            name=name,
            family=_family_slug(family_name) or _family_slug(name[:9]),
            subfamily=sub_name,
            core=inh["core"],
            core_version=inh["core_version"],
            fpu=inh["fpu"],
            mpu=inh["mpu"],
            svd=inh["svd"] or _debug_svd(dev_el),
            algorithms=[_attr(a, "name") for a in dev_el.findall("algorithm")
                        if _attr(a, "name")] or
                       [_attr(a, "name") for a in (chain[0].findall("algorithm") if chain else [])
                        if _attr(a, "name")],
        )
        dev.arch, _ = _cpu_of(dev.core)
        dev.flash = _pick_memory(mems, "flash")
        dev.ram = _pick_memory(mems, "ram")
        hints = _feature_sizes(dev_el)
        dev.ram_hint = hints.get("ram", 0)
        dev.flash_hint = hints.get("flash", 0)
        if not dev.core:
            dev.warnings.append("processor 缺失：core.cpu 待补")
        if dev.flash is None:
            dev.warnings.append("memory 里找不到 FLASH：memory.flash 待补")
        if dev.ram is None:
            if dev.ram_hint:
                dev.warnings.append(
                    f"RAM 仅有 <feature> 大小（{dev.ram_hint // 1024}K），起始地址需人工补")
            else:
                dev.warnings.append("memory 里找不到 RAM：memory.ram 待补")
        if not dev.svd:
            dev.warnings.append("debug 里没有 svd：debug.svd 待补")
        devices.append(dev)

    for fam in holder.findall("family"):
        fam_name = _attr(fam, "Dfamily", "Dname")
        subs = fam.findall("subFamily")
        if subs:
            for sub in subs:
                sub_name = _attr(sub, "DsubFamily", "Dname")
                for dev_el in sub.findall("device"):
                    _close(dev_el, fam_name, sub_name, [fam, sub])
                for var in sub.findall("variant"):
                    _close(var, fam_name, sub_name, [fam, sub])
        for dev_el in fam.findall("device"):
            _close(dev_el, fam_name, "", [fam])
    for dev_el in holder.findall("device"):
        _close(dev_el, _attr(dev_el, "Dfamily") or "", "", [])

    if not devices:
        raise PackImportError("PDSC 里解析出 0 个设备（结构可能不在已知模型内）")
    return info, devices


# ── 渲染 chips/*.yaml ───────────────────────────────────────────────
def _hex(n: int) -> str:
    """地址用 8 位（可读、对齐），长度用最短形式（与现有 chips yaml 一致）。"""
    return f"0x{n:08X}"


def _len(n: int) -> str:
    return f"0x{n:X}"


def render_chip_yaml(dev: Device, info: PackInfo, *, vendor: str = "",
                     openocd_candidates: list[str] | None = None) -> str:
    """把一台设备渲染成 ``chips/<id>.yaml`` 草稿。

    只写**从 PDSC 能确定的事实**；不能确定的写 TODO 注释，不写假值。
    ``vendor`` 用于 CLI 覆盖（PDSC 的 vendor 常是全名，如 ``STMicroelectronics``）。
    """
    vendor = (vendor or info.vendor or "").lower()
    platform = _platform_of(dev.family, vendor)
    lines: list[str] = [
        f"# chips/{dev.id}.yaml —— 由 {SCANNER_TOOL} 从厂商 CMSIS-Pack 生成（草稿）",
        GEN_LINE,
        f"# source: {info.source or info.pdsc}"
        + (f"（{info.name} {info.version}）" if info.name else ""),
        "# ★ 本文件只含 PDSC 可确定的事实；标 TODO 的字段必须人工补齐才能上板。",
        "",
        f"id: {dev.id}",
        f"vendor: {vendor}",
        f"family: {dev.family}",
        f"platform: {platform}",
        f"part: {dev.name}",
        f"core_name: {dev.core or 'TODO'}",
        "",
        "core:",
        f"  arch: {dev.arch}",
        f"  cpu: {_cpu_of(dev.core)[1] or 'TODO'}",
        f"  fpu: {_fpu_of(dev.fpu)}",
        "  std: gnu11",
        "",
        "memory:",
    ]
    if dev.flash:
        lines.append(f"  flash: {{ origin: {_hex(dev.flash.start)}, "
                     f"length: {_len(dev.flash.size)} }}   # {dev.flash.size // 1024}K")
    elif dev.flash_hint:
        lines.append(f"  flash: {{ origin: TODO, length: {_len(dev.flash_hint)} }}"
                     f"   # {dev.flash_hint // 1024}K（来自 <feature>，origin 待补）")
    else:
        lines.append("  flash: { origin: TODO, length: TODO }")
    if dev.ram:
        lines.append(f"  ram:   {{ origin: {_hex(dev.ram.start)}, "
                     f"length: {_len(dev.ram.size)} }}   # {dev.ram.size // 1024}K")
    elif dev.ram_hint:
        lines.append(f"  ram:   {{ origin: TODO, length: {_len(dev.ram_hint)} }}"
                     f"   # {dev.ram_hint // 1024}K（来自 <feature>，origin 待补）")
    else:
        lines.append("  ram:   { origin: TODO, length: TODO }")

    lines += ["", "# ── 调试 ──────────────────────────────────────────────"]
    if dev.svd:
        lines.append(f"debug:\n  svd: {dev.svd}\n  device: {dev.name}")
    else:
        lines.append(f"debug:\n  svd: TODO\n  device: {dev.name}")
    todo_target = "# TODO openocd_target：PDSC 不含该事实，从 openocd scripts/target/ 里按 family 选一个"
    if openocd_candidates:
        todo_target += "；本机候选：" + "、".join(openocd_candidates[:6])
    lines.append("  " + todo_target)

    lines += [
        "",
        "# ── 待人工补齐（PDSC 里没有这些事实，不要凭空填）─────────────",
        "# compiler_defines : CubeMX 工程的编译宏（如 STM32F103xB），影响 adapt 的宏探测",
        "# linker.filename  : 链接脚本归工程（owner: project），由工程事实决定",
        "# ota_layout       : 产品分区决策（boot/app/slots），与芯片无关",
        "# pitfalls         : 实测踩过的坑，只能人写",
    ]
    if _fpu_of(dev.fpu) == "hard":
        lines.append("# expect_flags     : FPU 只判出 hard；-mfpu=/-mfloat-abi= 需按 core 版本补")
    else:
        lines.append("# expect_flags     : 需按 core 补 -mcpu（FPU 为 none）")
    lines.append("")
    return "\n".join(lines)


def render_pack_yaml(info: PackInfo, *, vendor: str, platform: str) -> str:
    """生成包清单骨架（``pack.yaml``）。

    ``vendor_fingerprints`` 是**工程指纹**（CubeMX 的 gen_dir / 宏变量名），
    PDSC 不可能提供，必须人工填 —— 否则 ``elab adapt`` 探测不到这颗芯片的工程。
    """
    name = f"{vendor}/{platform}"
    return "\n".join([
        f"# {name}/pack.yaml —— 由 {SCANNER_TOOL} 生成（草稿）",
        GEN_LINE,
        f"# source: {info.source or info.pdsc}",
        "",
        "schema_version: 1",
        f"name: {name}",
        f"vendor: {vendor}",
        f"platform: {platform}",
        f"version: {info.version or '0.0.1'}",
        "license: TODO",
        "status: community",
        f"description: 由 {info.name or info.pdsc} 生成的芯片参数（待补工程指纹）",
        "",
        "requires:",
        '  kernel_api: ">=1 <2"',
        "  schema_version: 1",
        "",
        "# TODO vendor_fingerprints：adapt 探测靠它认工程，PDSC 不提供。示例：",
        "#   - generator: stm32cubemx",
        "#     gen_dir: stm32cubemx",
        "#     syms_var: MX_Defines_Syms",
        '#     project_glob: "*.ioc"',
        "vendor_fingerprints: []",
        "",
    ])


# ── 主流程 ───────────────────────────────────────────────────────────
def openocd_target_candidates(scripts_dir: str | Path | None, family: str) -> list[str]:
    """在 openocd ``scripts/target/`` 里按 family 前缀找候选 cfg（**只提示，不替人选**）。

    ST 的命名是 ``stm32f1`` → ``stm32f1x.cfg``：把 family 末位数字换写成 ``x``
    就是最常见的那个。找不到就返回空表，绝不编造 cfg 名。
    """
    if not scripts_dir:
        return []
    target_dir = Path(scripts_dir) / "target"
    if not target_dir.is_dir():
        return []
    base = family.rstrip("0123456789")
    tail = family[len(base):]
    hints: list[str] = []
    if base:
        for cfg in sorted(target_dir.glob("*.cfg")):
            name = cfg.stem.lower()
            if name.startswith(base) and tail and name[len(base):].startswith(tail[:1]):
                hints.append(f"target/{cfg.name}")
            elif base and name.startswith(base) and not tail:
                hints.append(f"target/{cfg.name}")
    return hints


def import_pack(path: str | Path, out_dir: str | Path | None = None, *,
                out_root: str | Path | None = None,
                vendor: str = "", platform: str = "",
                match: str = "", max_devices: int = 0,
                openocd_scripts: str | Path | None = None,
                dry_run: bool = False) -> dict:
    """把 pack 里匹配的设备写成 ``chips/*.yaml`` + ``scan-report.json``。

    ``out_dir`` 为空时按 ``out_root/<vendor>/<platform>`` 推导（即
    ``packs/installed/<vendor>/<platform>``）—— 调用方不必先解析一遍再决定路径。

    返回报告 dict（结构稳定，供 CLI / agent 直接吃）。
    """
    text, source = read_pdsc_text(path)
    info, devices = parse_pdsc(text, source=source)
    if not info.vendor and not vendor:
        raise PackImportError("PDSC 没有 <vendor>，请用 --vendor 指定")
    vendor = (vendor or info.vendor).lower()

    picked = [d for d in devices if not match or match.lower() in d.name.lower()]
    if max_devices and len(picked) > max_devices:
        picked = picked[:max_devices]

    plat = platform or _platform_of(picked[0].family, vendor) if picked else platform

    entries: list[dict] = []
    written: list[str] = []
    skipped: list[dict] = []
    if out_dir is None:
        if out_root is None:
            raise PackImportError("import_pack 需要 out_dir 或 out_root 之一")
        out_dir = Path(out_root) / vendor / (plat or vendor)
    out_root_path = Path(out_dir)
    chips_dir = out_root_path / "chips"

    for dev in picked:
        # flash 是烧录的硬前提：连 FLASH 都定位不了的设备只进报告，不写半个 YAML。
        # RAM 缺 origin 可以接受（size 来自 <feature>，人工补一个地址即可）。
        if dev.flash is None and not dev.flash_hint:
            skipped.append({"id": dev.id, "part": dev.name,
                            "reason": "；".join(dev.warnings) or "FLASH 定位缺失"})
            entries.append(_entry(dev, None))
            continue
        yaml_text = render_chip_yaml(
            dev, info, vendor=vendor,
            openocd_candidates=openocd_target_candidates(openocd_scripts, dev.family))
        rel = f"chips/{dev.id}.yaml"
        if not dry_run:
            chips_dir.mkdir(parents=True, exist_ok=True)
            (out_root_path / rel).write_text(yaml_text, encoding="utf-8")
            written.append(rel)
        entries.append(_entry(dev, rel))

    if not dry_run:
        out_root_path.mkdir(parents=True, exist_ok=True)
        (out_root_path / "pack.yaml").write_text(
            render_pack_yaml(info, vendor=vendor, platform=plat or vendor), encoding="utf-8")
        report = _report(info, vendor, plat, devices, picked, entries, written, skipped,
                         source, out_dir=out_root_path)
        (out_root_path / "scan-report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    else:
        report = _report(info, vendor, plat, devices, picked, entries, written, skipped,
                         source, out_dir=out_root_path)
    return report


def _entry(dev: Device, rel: str | None) -> dict:
    return {
        "id": dev.id,
        "part": dev.name,
        "family": dev.family,
        "core": dev.core,
        "fpu": _fpu_of(dev.fpu),
        # 只有两个地址都落地才算"可直接用"；否则 YAML 里有 TODO，必须人工补。
        # ★ 实测 STM32F4 的 DFP 连 RAM 的 <feature> 都没有 —— 149 个设备全部落这里，
        #   不是解析漏了，是 pack 只给了 FLASH。报告必须让这件事显式可见。
        "complete": bool(dev.flash and dev.ram),
        "flash": ({"start": _hex(dev.flash.start), "size": _len(dev.flash.size)}
                  if dev.flash else
                  ({"start": None, "size": _len(dev.flash_hint)} if dev.flash_hint else None)),
        "ram": ({"start": _hex(dev.ram.start), "size": _len(dev.ram.size)}
                if dev.ram else
                ({"start": None, "size": _len(dev.ram_hint)} if dev.ram_hint else None)),
        "svd": dev.svd,
        "algorithms": dev.algorithms,
        "yaml": rel,
        "warnings": dev.warnings,
    }


def _report(info, vendor, platform, devices, picked, entries, written, skipped, source,
            *, out_dir: Path | None = None) -> dict:
    needs_edit = [e for e in entries if e["yaml"] and not e["complete"]]
    warn = []
    if not any(e["algorithms"] for e in entries):
        warn.append("pack 未提供 FLM 算法（ST 的 CubeMX DFP 就没有）："
                    "烧录依赖 openocd 自带 flash driver，属预期")
    if skipped:
        warn.append("有设备连 FLASH 都定位不到，未生成 YAML（见 skipped）")
    if needs_edit:
        warn.append(f"{len(needs_edit)} 个设备的 RAM 起始地址或 FLASH 缺失，"
                    f"YAML 内为 TODO（pack 未提供该事实，需查数据手册补）")
    if written:
        warn.append("pack.yaml 的 vendor_fingerprints 为空：adapt 探测不到工程，需人工补")
    return {
        "generated_by": {"tool": SCANNER_TOOL, "version": SCANNER_VERSION},
        "source": source,
        "out": str(out_dir) if out_dir else None,
        "pack": {"name": info.name, "vendor": vendor, "version": info.version,
                 "schema_version": info.schema_version, "platform": platform},
        "counts": {"devices": len(devices), "selected": len(picked),
                   "written": len(written), "skipped": len(skipped),
                   "needs_edit": len(needs_edit)},
        "warnings": warn,
        "devices": entries,
        "skipped": skipped,
    }


# ── 陈旧检测（P0-3）────────────────────────────────────────────────
def version_of(text: str) -> int | None:
    """从 YAML 首几行取 ``generated-by`` 版本；没有该行 = ``None``（非本工具产物）。"""
    for line in text.splitlines()[:8]:
        m = GEN_RE.match(line.strip())
        if m:
            return int(m.group(1))
    return None


def check_dir(path: str | Path) -> dict:
    """扫描目录内 ``chips/*.yaml``，标出生成器版本过期的文件。"""
    root = Path(path)
    chips = root / "chips"
    rows: list[dict] = []
    stale = 0
    unknown = 0
    for f in sorted(chips.glob("*.yaml")) if chips.is_dir() else []:
        v = version_of(f.read_text(encoding="utf-8", errors="replace"))
        if v is None:
            unknown += 1
            rows.append({"file": str(f.relative_to(root)), "generated_by": None,
                         "stale": False, "reason": "非本工具生成（人工维护的芯片文件）"})
        elif v < SCANNER_VERSION:
            stale += 1
            rows.append({"file": str(f.relative_to(root)), "generated_by": v,
                         "stale": True,
                         "reason": f"生成器已升级到 {SCANNER_VERSION}，映射规则可能已变，建议重新生成"})
        else:
            rows.append({"file": str(f.relative_to(root)), "generated_by": v, "stale": False})
    return {"dir": str(root), "current": SCANNER_VERSION,
            "stale": stale, "unknown": unknown, "files": rows}


def render_report(report: dict) -> str:
    """人读的报告（CLI 非 ``--json`` 时用）。"""
    c = report["counts"]
    p = report["pack"]
    out = [f"[elab] pack：{p['name'] or '?'} v{p['version'] or '?'}"
           f"（vendor={p['vendor']}，platform={p['platform'] or '?'}）",
           f"[elab] 设备：{c['devices']} 个，选中 {c['selected']}，"
           f"写盘 {c['written']}，跳过 {c['skipped']}，"
           f"待补字段 {c.get('needs_edit', 0)}"]
    if report.get("out"):
        out.append(f"[elab] 输出：{report['out']}")
    if report["warnings"]:
        out.append("[elab] 提示：")
        out += [f"  · {w}" for w in report["warnings"]]
    if report["skipped"]:
        out.append("[elab] 跳过：")
        out += [f"  · {s['part']}：{s['reason']}" for s in report["skipped"][:10]]
    return "\n".join(out)
