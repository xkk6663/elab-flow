"""elab.packio —— 适配包清单的**读写叶子**：schema / 校验 / 哈希 / 来源物化。

为什么单独一层（架构审查 2026-12-12，P2-a）
--------------------------------------------
``market``（生成社区索引）只需要"读一个包、校验它、算哈希"，却因为一行
``from . import pkg`` 把"安装 / 卸载 / 启用"整条链路拖进自己的 import 图，
于是 ``pkg ↔ market`` 成环、市场层被迫认识安装器。

这里把清单层抽成叶子（只依赖 ``_yaml`` + 标准库 + ``elab.config``）：

    packio  ←  market  ←  pkg  ←  config（最后一步是登记在案的受控倒置）

本模块**不得** import ``pkg`` / ``market`` / ``skillgen``——门禁在
``tests/test_kernel_layers.py``。``pkg`` 保留同名兼容导出，既有
``pkg.read_manifest`` / ``pkg.tree_hash`` / ``pkg.PackError`` 等调用点无需改动。
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import tarfile
import tempfile
import urllib.request
import zipfile
from contextlib import contextmanager
from pathlib import Path

from . import _yaml
from .errors import ElabError
from .paths import to_fwd


#: 内核自描述 API 版本（STEP_META/KERNEL_PLANS 的握手版本）。
#: 包的 ``requires.kernel_api`` 与此比对；不匹配时安装阶段 fail-fast。
KERNEL_API_VERSION = 1

#: ``pack.yaml`` schema 版本（芯片 YAML 格式的兼容层）。
PACK_SCHEMA_VERSION = 1

PACK_FILE = "pack.yaml"
INSTALL_META = ".installed.json"

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*$")
_SEMVER_RE = re.compile(r"^[0-9]+(?:\.[0-9]+){2}(?:[+-][0-9A-Za-z.+-]+)?$")

#: 适配包**禁止**携带的可执行/预编译/脚本类文件（安全边界，见文档 §7.1）。
#: C 源码（.c/.h）不在其中：它是可审阅源码，由用户工具链现场编译。
_DENY_EXTS = {
    ".exe", ".dll", ".so", ".dylib", ".a", ".lib", ".o", ".obj",
    ".bin", ".hex", ".elf", ".map", ".pyc", ".pyo", ".pyd",
    ".sh", ".bash", ".bat", ".cmd", ".ps1", ".py", ".js", ".mjs",
    ".cjs", ".ts", ".jar", ".class", ".msi", ".apk",
}
_IGNORE_DIRS = {".git", "__pycache__", "node_modules", ".work"}

class PackError(ElabError):
    """适配包相关的可预期错误。"""

# ── 清单读取 / 校验 ────────────────────────────────────────────────
def read_manifest(pack_dir: Path) -> dict:
    path = Path(pack_dir) / PACK_FILE
    if not path.exists():
        raise PackError(f"不是适配包目录（缺少 {PACK_FILE}）：{pack_dir}")
    try:
        man = _yaml.load_file(path) or {}
    except Exception as exc:                       # noqa: BLE001
        raise PackError(f"适配包清单解析失败：{path}：{exc}") from exc
    if not isinstance(man, dict):
        raise PackError(f"适配包清单必须是映射：{path}")
    man["_path"] = to_fwd(path)
    return man


def chip_files(pack_dir: Path) -> list[Path]:
    root = Path(pack_dir) / "chips"
    if not root.is_dir():
        return []
    # 按相对 posix 路径（大小写敏感）排序：Windows 的 Path 比较不区分大小写，
    # 直接用 sorted(paths) 会让索引里的 chips 顺序随平台变化。
    return sorted(root.rglob("*.yaml"),
                   key=lambda p: p.relative_to(root).as_posix())


def refs_in_pack(pack_dir: Path) -> list[str]:
    out = []
    for path in chip_files(pack_dir):
        chip = _yaml.load_file(path) or {}
        if chip.get("id"):
            out.append(f"{chip.get('vendor')}/{chip.get('id')}")
    return out

def _version_tuple(s: str) -> tuple[int, ...]:
    return tuple(int(x) for x in s.split("."))


def _ver_key(version) -> tuple[int, int, int]:
    """容错版本键（``1.2`` / ``v1.2.3-beta`` / ``1.2.3+build`` 都能比较）。"""
    m = re.match(r"^v?([0-9]+)(?:\.([0-9]+))?(?:\.([0-9]+))?", str(version or ""))
    if not m:
        return (-1, -1, -1)
    return tuple(int(g or 0) for g in m.groups())


def _is_newer(latest, local) -> bool:
    """``latest`` 是否比本地版本高（无法解析时按"不新"处理，避免误导）。"""
    return _ver_key(latest) > _ver_key(local)


def _cmp_token(version: int, token: str) -> bool:
    token = token.strip()
    if not token:
        return True
    m = re.match(r"^(>=|<=|>|<|==|=|\^|~)?\s*v?([0-9]+(?:\.[0-9]+)*)$", token)
    if not m:
        raise PackError(f"无法解析版本约束：{token!r}")
    op, rhs_s = m.group(1) or "==", m.group(2)
    rhs = _version_tuple(rhs_s)
    v = (int(version),)
    v = v + (0,) * (len(rhs) - len(v)) if len(rhs) > len(v) else v[: len(rhs)]
    if op in ("==", "="):
        return v == rhs
    if op == ">=":
        return v >= rhs
    if op == "<=":
        return v <= rhs
    if op == ">":
        return v > rhs
    if op == "<":
        return v < rhs
    if op == "^":
        return v >= rhs and v[0] == rhs[0]
    if op == "~":
        return v >= rhs and v[:2] == rhs[:2]
    return False


def satisfies(version: int, spec: str) -> bool:
    """``kernel_api`` 约束：支持空格/逗号分隔的多条件，如 ``>=1 <2``。"""
    tokens = [t for t in re.split(r"[, ]+", str(spec or "")) if t]
    return all(_cmp_token(version, t) for t in tokens) if tokens else True


def check_requires(man: dict) -> list[str]:
    """返回 ``requires`` 的兼容性问题（空列表 = 通过）。"""
    problems: list[str] = []
    req = man.get("requires") or {}
    if not isinstance(req, dict):
        return ["requires 必须是映射"]
    want_schema = req.get("schema_version")
    if want_schema is not None and int(want_schema) != PACK_SCHEMA_VERSION:
        problems.append(
            f"包要求芯片 schema v{want_schema}，内核支持 v{PACK_SCHEMA_VERSION}")
    spec = str(req.get("kernel_api") or f">={KERNEL_API_VERSION}")
    try:
        if not satisfies(KERNEL_API_VERSION, spec):
            problems.append(
                f"包要求 kernel_api {spec}，当前内核内自描述 API 为 "
                f"v{KERNEL_API_VERSION}（请升级内核或固定旧包版本）")
    except PackError as exc:
        problems.append(str(exc))
    return problems

def validate_manifest(man: dict, pack_dir: Path | None = None) -> list[str]:
    """结构 / 安全 / 兼容性校验；返回问题列表（空 = 通过）。"""
    problems: list[str] = []
    if man.get("schema_version") != PACK_SCHEMA_VERSION:
        problems.append(
            f"schema_version 必须为 {PACK_SCHEMA_VERSION}："
            f"{man.get('schema_version')!r}")
    for key in ("name", "vendor", "platform", "version", "license"):
        if not str(man.get(key) or "").strip():
            problems.append(f"缺少必填字段 {key}")
    name = str(man.get("name") or "")
    if name and not _NAME_RE.match(name):
        problems.append(f"name 必须为 vendor/platform 形式（小写，如 st/stm32）：{name!r}")
    elif name:
        vendor, platform = name.split("/", 1)
        if str(man.get("vendor") or "") != vendor:
            problems.append(f"vendor={man.get('vendor')!r} 与 name={name!r} 前缀不一致")
        if str(man.get("platform") or "") != platform:
            problems.append(f"platform={man.get('platform')!r} 与 name={name!r} 后缀不一致")
    ver = str(man.get("version") or "")
    if ver and not _SEMVER_RE.match(ver):
        problems.append(f"version 必须是 semver（如 0.1.0）：{ver!r}")
    status = man.get("status")
    if status not in (None, "official", "community"):
        problems.append(f"status 只能是 official / community：{status!r}")

    problems += check_requires(man)

    if pack_dir is not None:
        files = chip_files(pack_dir)
        if not files:
            problems.append("包内没有任何 chips/**/*.yaml —— 适配包至少应声明一颗芯片")
        for path in files:
            try:
                chip = _yaml.load_file(path) or {}
            except Exception as exc:               # noqa: BLE001
                problems.append(f"芯片文件解析失败：{path}：{exc}")
                continue
            if not chip.get("id"):
                problems.append(f"芯片文件缺少 id：{path}")
            if chip.get("vendor") and chip.get("vendor") != man.get("vendor"):
                problems.append(
                    f"芯片 {chip.get('vendor')}/{chip.get('id')} 的 vendor "
                    f"与包 vendor={man.get('vendor')!r} 不一致")
        problems += audit_dir(pack_dir)
    return problems


def audit_dir(pack_dir: Path) -> list[str]:
    """安全审计：拒绝可执行/预编译/脚本、符号链接与路径逃逸。"""
    problems: list[str] = []
    root = Path(pack_dir)
    for path in sorted(root.rglob("*")):
        if not path.is_file() and not path.is_symlink():
            continue
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            problems.append(f"包内不允许符号链接：{rel}")
            continue
        if path.suffix.lower() in _DENY_EXTS:
            problems.append(f"包内不允许可执行/预编译/脚本文件：{rel}")
    return problems

# ── 内容哈希（确定性）─────────────────────────────────────────────
def tree_hash(pack_dir: Path) -> str:
    """整包内容哈希：按相对路径排序，忽略安装元数据与临时目录。

    ★ 必须按 ``as_posix()`` 字符串**区分大小写**排序：Windows 的 ``Path``
      比较是大小写不敏感的，直接 ``sorted(paths)`` 会让同一个包在 Windows
      与 Linux 上算出不同 sha256（``LICENSE`` / ``README.md`` / ``chips/``
      的相对顺序不同），导致市场索引在 CI（Linux）生成、用户（Windows）
      安装时必然报"内容哈希漂移"。
    """
    h = hashlib.sha256()
    root = Path(pack_dir)
    items = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if rel == INSTALL_META or any(part in _IGNORE_DIRS for part in Path(rel).parts):
            continue
        items.append((rel, path))
    for rel, path in sorted(items, key=lambda kv: kv[0]):
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(hashlib.sha256(path.read_bytes()).hexdigest().encode("ascii"))
        h.update(b"\n")
    return h.hexdigest()


def read_installed_meta(pack_dir: Path) -> dict:
    path = Path(pack_dir) / INSTALL_META
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}

def _find_pack_root(path: Path) -> Path:
    """把"用户给的路径"解析成唯一的包根目录。"""
    path = Path(path).resolve()
    if (path / PACK_FILE).exists():
        return path
    found = sorted(path.rglob(PACK_FILE))
    if len(found) == 1:
        return found[0].parent
    if not found:
        raise PackError(f"目录中没有 {PACK_FILE}：{path}")
    raise PackError(
        f"目录包含 {len(found)} 个适配包，请指定具体包目录：{path}")


# ── 来源物化（本地 / git / 压缩包）──────────────────────────────────
def _git(cmd: list[str]) -> None:
    try:
        subprocess.run(["git", *cmd], check=True, capture_output=True, text=True)
    except FileNotFoundError as exc:
        raise PackError("安装 git 来源需要主机安装 git") from exc
    except subprocess.CalledProcessError as exc:
        raise PackError(f"git 命令失败：{exc.stderr.strip() or exc}") from exc


@contextmanager
def _materialize(source=None, *, local=None, git=None, ref=None, archive=None,
                 subdir="", sha256: str | None = None):
    """把来源变成临时目录（本地目录直接复用），yield ``(path, origin)``。"""
    if local:
        path = Path(local).expanduser()
        if not path.exists():
            raise PackError(f"本地路径不存在：{path}")
        yield (_find_pack_root(path) if path.is_dir() else path), {"type": "local", "path": to_fwd(path)}
        return
    if git:
        url, frag = str(git).split("#", 1) if "#" in str(git) else (str(git), "")
        subdir = subdir or frag
        ref = str(ref or "").strip()
        with tempfile.TemporaryDirectory(prefix="elab-pack-") as td:
            if ref and re.fullmatch(r"[0-9a-f]{40}", ref):
                # 市场索引固定到 commit SHA 以保证可复现；`clone --branch`
                # 不接受 SHA，改为 init + fetch 该提交。
                _git(["init", "--quiet", td])
                _git(["-C", td, "remote", "add", "origin", url])
                _git(["-C", td, "fetch", "--quiet", "--depth", "1", "origin", ref])
                _git(["-C", td, "checkout", "--quiet", "FETCH_HEAD"])
            else:
                cmd = ["clone", "--depth", "1"]
                if ref:
                    cmd += ["--branch", ref]
                cmd += [url, td]
                _git(cmd)
            base = Path(td) / subdir if subdir else Path(td)
            yield _find_pack_root(base), {"type": "git", "url": url,
                                          "ref": ref or "", "subdir": subdir}
        return

    if archive:
        url = str(archive)
        src_sha = sha256
        with tempfile.TemporaryDirectory(prefix="elab-pack-") as td:
            target = Path(td) / "download"
            try:
                with urllib.request.urlopen(url, timeout=30) as resp:  # noqa: S310
                    target.write_bytes(resp.read())
            except Exception as exc:               # noqa: BLE001
                raise PackError(f"下载适配包失败：{url}：{exc}") from exc
            got = hashlib.sha256(target.read_bytes()).hexdigest()
            if src_sha and got != src_sha:
                raise PackError(f"压缩包 sha256 不匹配：期望 {src_sha}，实际 {got}")
            out = Path(td) / "extract"
            out.mkdir()
            _extract_archive(target, out)
            yield _find_pack_root(out), {"type": "archive", "url": url,
                                         "sha256": got}
        return

    if not source:
        raise PackError("缺少包来源（市场名 / 本地路径 / git URL / 压缩包 URL）")

    s = str(source)
    if Path(s).expanduser().exists():
        with _materialize(local=s) as made:
            yield made
    elif s.startswith("git+") or s.rstrip("/").endswith(".git"):
        with _materialize(git=s.replace("git+", "", 1)) as made:
            yield made
    elif s.startswith(("http://", "https://")):
        with _materialize(archive=s, sha256=sha256) as made:
            yield made
    else:
        raise PackError(
            f"无法识别的来源：{s!r}（用市场名，或 --from <目录> / --git <URL> / "
            f"--archive <URL>）")


def _extract_archive(path: Path, out: Path):
    """安全解压 zip / tar.*（拒绝绝对路径与 ``..``）。"""
    def safe(member: str):
        p = Path(member)
        if p.is_absolute() or ".." in p.parts:
            raise PackError(f"压缩包含非法路径：{member}")
        return out / member

    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                target = safe(info.filename)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(zf.read(info))
        return
    try:
        with tarfile.open(path) as tf:
            for member in tf.getmembers():
                if member.isdir():
                    continue
                if not member.isfile():
                    raise PackError(f"压缩包含非普通文件：{member.name}")
                target = safe(member.name)
                target.parent.mkdir(parents=True, exist_ok=True)
                data = tf.extractfile(member)
                if data is not None:
                    target.write_bytes(data.read())
        return
    except tarfile.TarError as exc:
        raise PackError(f"不支持的压缩包格式：{path}") from exc

#: 公开别名：``market`` 等消费方用 ``materialize``，不必跨模块碰下划线名。
materialize = _materialize