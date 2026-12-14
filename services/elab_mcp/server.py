"""elab-MCP —— stdio JSON-RPC 薄客户端（给任意支持 MCP 的 agent 用）。

为什么需要它（而不是让每个 agent 自己写 HTTP）：
  驾驶舱的 HTTP ICD 是**内核面**，能力全但参数多；agent 真正需要的是
  「看状态 → 预览 → 跑 → 等 → 读串口」这几步。本文件把这几步收成 9 个**意图级**
  MCP 工具，一个进程内完成 stdio ↔ loopback HTTP 的翻译。

设计约束（与 kharon-ide 的 `services/kharon_mcp` 同构，故意保持同构）：
  * **stdlib only**：不引 `mcp` SDK，不引 requests —— 服务器要能在裸 Python 上跑。
  * **不做 1:1 叶子映射**：门面 action 在 HTTP 层是多个端点，1:1 搬进来只会
    把 dispatch 复制一遍；这里只保留「一次任务真正会用到的动作」。
  * **错误用 `isError` 信封**：协议错误（未知方法/坏 JSON）走 JSON-RPC error；
    业务失败（没工程/内核没起）走 `isError: true` 的 content，agent 能读到原因。
  * **plan 的 blockers 不算错误**：`elab_plan` 返回 200 + blockers 是正常答案。
  * **无令牌时只允许本机**：跨宿主机必须给 `ELAB_COCKPIT_TOKEN`（见 docs/agent/MCP.md）。

用法（宿主侧配置）：
  command: python
  args: ["-m", "elab_mcp.server"]
  env: { PYTHONPATH: "<repo>/services", ELAB_COCKPIT_URL: "http://127.0.0.1:8333" }

  Windows 便捷入口：仓库根的 `elab-mcp.cmd`。
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

#: MCP 协议版本（2025-06-18 是当前稳定版；宿主按自己的版本协商，这里只回显）。
PROTOCOL_VERSION = "2025-06-18"
SERVER_NAME = "elab-cockpit"
SERVER_VERSION = "4.2.0"

#: 仓库根：services/elab_mcp/server.py → parents[2]
ROOT = Path(__file__).resolve().parents[2]

DEFAULT_URL = "http://127.0.0.1:8333"
TOKEN_ENV = "ELAB_COCKPIT_TOKEN"
URL_ENV = "ELAB_COCKPIT_URL"

#: 拿不到内核自描述时的兜底档位（与 services/elab/flow.py 的三档同义）。
FALLBACK_PLANS: dict[str, list[str]] = {
    "basic": ["build"],
    "triple": ["build", "flash", "debug_verify"],
    "loop": ["doctor", "build", "flash", "debug_verify", "monitor"],
}


class CockpitError(Exception):
    """HTTP 面的业务错误（status != 2xx，或返回体是 error 信封）。"""

    def __init__(self, message: str, *, status: int = 0, code: str = ""):
        super().__init__(message)
        self.status = status
        self.code = code


class CockpitClient:
    """loopback HTTP 客户端（可选用 stdio 服务器自己把驾驶舱拉起来）。

    ``autostart`` 只在**本机地址**上生效：远端驾驶舱不该由 MCP 进程代启，
    否则等于在别人机器上偷偷拉起一个烧录服务。
    """

    def __init__(
        self,
        base_url: str | None = None,
        token: str | None = None,
        *,
        autostart: bool = True,
        python: str | None = None,
        root: Path | None = None,
        log: Callable[[str], None] | None = None,
    ):
        self.base_url = (base_url or os.environ.get(URL_ENV) or DEFAULT_URL).rstrip("/")
        self.token = str(token if token is not None else os.environ.get(TOKEN_ENV, "")).strip()
        self.autostart = autostart
        self.python = python or sys.executable
        self.root = Path(root or ROOT)
        self._log = log or (lambda _m: None)
        self._spawned: subprocess.Popen | None = None

    # ── HTTP ────────────────────────────────────────────────────
    def _headers(self) -> dict[str, str]:
        h = {"Accept": "application/json"}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        return h

    def request(self, method: str, path: str, body: dict | None = None,
                *, timeout: float = 30.0) -> Any:
        data = None
        headers = self._headers()
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base_url + path, data=data,
                                     headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as res:
                raw = res.read().decode("utf-8", "replace")
                return json.loads(raw) if raw.strip() else None
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            code = ""
            message = raw[:400]
            try:
                payload = json.loads(raw)
                err = payload.get("error") or {}
                code = str(err.get("code") or "")
                message = str(err.get("message") or message)
            except Exception:                        # noqa: BLE001
                pass
            if exc.code == 401:
                message += "（需要令牌：设 ELAB_COCKPIT_TOKEN 并带 Bearer）"
            raise CockpitError(message, status=exc.code, code=code) from exc
        except urllib.error.URLError as exc:
            raise CockpitError(f"连不上驾驶舱 {self.base_url}：{exc.reason}") from exc

    def get(self, path: str, *, timeout: float = 30.0) -> Any:
        return self.request("GET", path, timeout=timeout)

    def post(self, path: str, body: dict | None = None, *, timeout: float = 60.0) -> Any:
        return self.request("POST", path, body or {}, timeout=timeout)

    # ── 自启（仅本机）──────────────────────────────────────────
    def _host_port(self) -> tuple[str, int]:
        """从 base_url 解析 (host, port)；不手工切字符串（IPv6 字面量也行）。"""
        parts = urllib.parse.urlsplit(self.base_url)
        try:
            port = int(parts.port or 8333)
        except ValueError as exc:
            raise CockpitError(f"ELAB_COCKPIT_URL 端口不合法：{self.base_url}") from exc
        return (parts.hostname or ""), port

    def _is_loopback(self) -> bool:
        return self._host_port()[0] in ("127.0.0.1", "localhost", "::1")

    def ensure(self, *, wait_s: float = 20.0) -> None:
        """确保驾驶舱可达；本机且没起时自启一个（日志只写 stderr，不污染 stdio）。"""
        if self._alive():
            return
        if not (self.autostart and self._is_loopback()):
            raise CockpitError(f"驾驶舱不可达：{self.base_url}（远端需先手动启动）")
        self._spawn()
        deadline = time.time() + wait_s
        while time.time() < deadline:
            if self._alive():
                return
            time.sleep(0.25)
        raise CockpitError(f"驾驶舱自启超时（{wait_s:.0f}s）：{self.base_url}")

    def _alive(self) -> bool:
        try:
            self.get("/api/capabilities", timeout=2.0)
            return True
        except CockpitError:
            return False

    def _spawn(self) -> None:
        _host, port = self._host_port()
        env = dict(os.environ)
        services = str(self.root / "services")
        env["PYTHONPATH"] = services + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        # 自启只绑本机：跨机访问由用户显式 `--host` + 令牌启动，MCP 不代劳。
        cmd = [self.python, "-m", "cockpit.server", "--port", str(port)]
        self._log(f"[elab-mcp] 自启驾驶舱：{' '.join(cmd)}")
        try:
            self._spawned = subprocess.Popen(
                cmd, cwd=str(self.root), env=env,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            raise CockpitError(f"驾驶舱自启失败（{self.python}）：{exc}") from exc

    def close(self) -> None:
        """只关自己拉起来的那个进程（别人的驾驶舱不动）。"""
        if self._spawned is not None and self._spawned.poll() is None:
            self._spawned.terminate()


# ── 工具实现 ─────────────────────────────────────────────────────

def _brief_run(run: dict) -> dict:
    return {k: run.get(k) for k in ("run", "project", "status", "started_at", "steps", "last_seq")}


def _int_arg(args: dict, key: str, default: int | None = None, *,
             lo: int | None = None, hi: int | None = None) -> int | None:
    """取整数参数：非数字 → `CockpitError`（agent 能读懂），越界 → 夹到区间。

    为什么不用裸 ``int(args.get(k) or 0)``：
      * 宿主把 ``"jobs": "4"``（字符串）传下来时，`_preview` 里的
        ``isinstance(jobs, int)`` 会**静默丢掉**这个参数 —— 预览与执行的并行度
        不一致，`plan_digest` 也就对不上了；
      * 传 ``"abc"`` 时裸 int 抛 ValueError，agent 只看到
        ``ValueError: invalid literal for int()``，不知道是哪个参数。
    """
    raw = args.get(key)
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool):
        raise CockpitError(f"参数 {key} 必须是整数：{raw!r}")
    try:
        val = int(raw)
    except (TypeError, ValueError):
        raise CockpitError(f"参数 {key} 必须是整数：{raw!r}") from None
    if lo is not None:
        val = max(lo, val)
    if hi is not None:
        val = min(hi, val)
    return val


def _projects(client: CockpitClient) -> list[dict]:
    data = client.get("/api/projects")
    return list(data.get("projects") or data.get("cards") or [])


def _require_project(client: CockpitClient, project: str) -> dict:
    cards = _projects(client)
    for c in cards:
        if str(c.get("name") or "") == project:
            return c
    names = [str(c.get("name") or "") for c in cards if c.get("name")]
    raise CockpitError(f"未找到工程「{project}」（可用：{'、'.join(names) or '（无）'}）")


def tool_status(client: CockpitClient, _args: dict) -> dict:
    """总览：工程 + 活动 run + 串口 + 硬件台账（缺项降级为 null，不整体失败）。"""
    client.ensure()
    out: dict[str, Any] = {"ok": True}
    try:
        cards = _projects(client)
        out["projects"] = [
            {"name": c.get("name"), "root": c.get("root"),
             "steps": c.get("steps") or {}, "tools": c.get("tools") or []}
            for c in cards
        ]
    except CockpitError as exc:
        out["projects"] = None
        out.setdefault("warnings", []).append(f"工程列表不可读：{exc}")
    try:
        caps = client.get("/api/capabilities")
        serial = caps.get("serial") or {}
        out["serial"] = {
            "available": serial.get("available") is True,
            "ports": [p.get("name") for p in (serial.get("ports") or [])],
            "monitor": serial.get("monitor"),
            "write_available": serial.get("write_available") is True,
        }
        out["meta"] = caps.get("meta") or {}
    except CockpitError as exc:
        out["serial"] = None
        out.setdefault("warnings", []).append(f"能力表不可读：{exc}")
    try:
        out["active_runs"] = client.get("/api/runs/active").get("active") or []
    except CockpitError:
        out["active_runs"] = []
    try:
        hw = client.get("/api/hardware")
        out["hardware"] = {k: hw.get(k) for k in ("busy", "activities", "reasons", "external")}
    except CockpitError:
        out["hardware"] = None
    return out


def tool_projects(client: CockpitClient, _args: dict) -> dict:
    """工程清单（含每步可用性与原因）—— status 的精简版，给"只想知道有哪些工程"的场景。"""
    client.ensure()
    cards = _projects(client)
    return {"ok": True, "count": len(cards),
            "projects": [{"name": c.get("name"), "root": c.get("root"),
                          "steps": c.get("steps") or {}} for c in cards]}


def _preview(client: CockpitClient, project: str, steps: str,
             *, clean: bool = False, jobs: Any = None) -> dict:
    """`GET /api/plan` 的唯一构造点（`elab_plan` 与 `elab_run` 的 digest 共用）。"""
    qs = [f"project={urllib.parse.quote(project)}"]
    steps = (steps or "").strip()
    if steps:
        qs.append(f"steps={urllib.parse.quote(steps)}")
    if clean:
        qs.append("clean=1")
    if isinstance(jobs, int) and jobs > 0:
        qs.append(f"jobs={jobs}")
    return client.get("/api/plan?" + "&".join(qs))


def tool_plan(client: CockpitClient, args: dict) -> dict:
    """预览将执行的命令（只读）。blockers 是正常答案，不是错误；`digest` 是参数快照。"""
    client.ensure()
    project = str(args.get("project") or "")
    if not project:
        raise CockpitError("需要 project（先调 elab_projects / elab_status）")
    _require_project(client, project)
    return _preview(client, project, str(args.get("steps") or ""),
                    clean=bool(args.get("clean")),
                    jobs=_int_arg(args, "jobs", None, lo=1, hi=64))


def _resolve_steps(client: CockpitClient, plan: str, steps: str) -> list[str]:
    if steps.strip():
        return [s.strip() for s in steps.split(",") if s.strip()]
    try:
        caps = client.get("/api/capabilities")
        for p in ((caps.get("meta") or {}).get("plans") or []):
            if str(p.get("id") or "") == plan and p.get("steps"):
                return [str(s) for s in p["steps"]]
    except CockpitError:
        pass
    return list(FALLBACK_PLANS.get(plan, FALLBACK_PLANS["loop"]))


def tool_run(client: CockpitClient, args: dict) -> dict:
    """发起闭环（plan=basic/triple/loop，或显式 steps）。返回 run id，不阻塞等待。"""
    client.ensure()
    project = str(args.get("project") or "")
    if not project:
        raise CockpitError("需要 project（先调 elab_projects / elab_status）")
    _require_project(client, project)
    plan = str(args.get("plan") or "loop")
    if plan not in FALLBACK_PLANS:
        raise CockpitError(f"plan 必须是 {'/'.join(FALLBACK_PLANS)}：{plan}")
    steps = _resolve_steps(client, plan, str(args.get("steps") or ""))
    jobs = _int_arg(args, "jobs", None, lo=1, hi=64)
    # 参数快照：**发起之前**取（描述"将要跑的这一份"）。预览失败不拦执行，只是少锚点。
    digest: dict | None = None
    try:
        pv = _preview(client, project, ",".join(steps),
                      clean=bool(args.get("clean")), jobs=jobs)
        if isinstance(pv.get("digest"), dict):
            digest = pv["digest"]
    except CockpitError:
        digest = None
    body: dict[str, Any] = {"project": project, "steps": steps, "actor": "agent"}
    if args.get("clean"):
        body["clean"] = True
    if jobs:
        body["jobs"] = jobs
    res = client.post("/api/run", body)
    out = {"ok": True, "run": res.get("run"), "project": project, "plan": plan,
           "steps": steps,
           "note": "进度在驾驶舱面板实时可见；用 elab_run_status 轮询，日志用 elab_log"}
    if digest is not None:
        out["plan_digest"] = digest.get("plan_digest")
        out["digest_fields"] = digest.get("fields")
    return out


def _events_lines(events: list[dict], step: str | None = None) -> list[str]:
    """事件流 → 纯文本行（step 给了就只留该步骤；与 DSH 插件 `elab_log` 同款投影）。"""
    lines: list[str] = []
    for e in events:
        if step and str(e.get("step") or "") != step:
            continue
        topic = str(e.get("topic") or "")
        if topic == "proc/stdout-batch":
            lines.extend(str(x) for x in (e.get("lines") or []))
        elif topic in ("proc/stdout", "proc/stderr"):
            lines.append(str(e.get("line") or ""))
        elif topic == "run/step-enter":
            lines.append(f"▶ 进入 {e.get('step')}")
        elif topic == "run/step-exit":
            lines.append(f"{'✓' if e.get('ok') else '✗'} {e.get('step')} "
                         f"{'完成' if e.get('ok') else '失败：' + str(e.get('detail') or '')}")
    return lines


def tool_run_status(client: CockpitClient, args: dict) -> dict:
    """看 run：不带 run → 活动 run + 历史；带 run → 该 run 的事件尾部。

    ``history`` 是**按需**加大的历史条数：`/api/runs` 会扫盘（内核注释记了
    800 条 ≈ 2s），所以默认只回 10 条，agent 明确要更多才付这个代价。
    """
    client.ensure()
    run = str(args.get("run") or "")
    limit = _int_arg(args, "limit", 80, lo=1, hi=500) or 80
    history = _int_arg(args, "history", 0, lo=0, hi=50) or 0
    project = str(args.get("project") or "")
    if not run:
        active = client.get("/api/runs/active").get("active") or []
        runs = client.get("/api/runs").get("runs") or []
        if project:
            runs = [r for r in runs if str(r.get("project") or "") == project]
        n = history or 10
        out = {"ok": True, "active": active,
               "recent": [_brief_run(r) for r in runs[:n]],
               "history_total": len(runs)}
        if project:
            out["project"] = project
        return out
    qs = f"run={urllib.parse.quote(run)}&from=0"
    events = client.get(f"/api/run-events?{qs}").get("events") or []
    lines = _events_lines(events)
    tail = lines[-limit:]
    out = {"ok": True, "run": run, "total_lines": len(lines), "lines": tail,
           "truncated": len(lines) > len(tail)}
    if not events:
        out["note"] = "该 run 没有事件（run id 可能写错，或产物已被清理）；用不带 run 的调用看当前活动 run"
    return out


def tool_log(client: CockpitClient, args: dict) -> dict:
    """读 run 日志尾部（纯文本行，可按 step 过滤）。run 缺省 = 当前活动 run。"""
    client.ensure()
    run = str(args.get("run") or "")
    if not run:
        active = client.get("/api/runs/active").get("active") or []
        if not active:
            return {"ok": False, "error": "没有进行中的 run（用 elab_run_status 看历史，或先 elab_run）"}
        run = str(active[0].get("run") or "")
        if not run:
            return {"ok": False, "error": "活动 run 没有 run id（内核快照异常）"}
    step = str(args.get("step") or "")
    tail = _int_arg(args, "tail", 200, lo=1, hi=2000) or 200
    qs = f"run={urllib.parse.quote(run)}&from=0"
    events = client.get(f"/api/run-events?{qs}").get("events") or []
    lines = _events_lines(events, step or None)
    return {"ok": True, "run": run, "step": step or None,
            "total": len(lines), "lines": lines[-tail:],
            "truncated": len(lines) > tail}


def tool_cancel(client: CockpitClient, args: dict) -> dict:
    """取消 run（杀整棵进程树）。没给 run 且没有活动 run → 结构化事实（不是错误）。"""
    client.ensure()
    run = str(args.get("run") or "")
    if not run:
        active = client.get("/api/runs/active").get("active") or []
        if not active:
            return {"ok": False, "cancelled": False, "note": "当前没有活动 run，无需取消"}
        run = str(active[0].get("run") or "")
    body: dict[str, Any] = {"reason": str(args.get("reason") or "agent-cancel"),
                            "run": run}
    res = client.post("/api/cancel", body)
    return {"ok": res.get("ok") is True, "cancelled": res.get("ok") is True, "run": run}


def _read_chunks(client: CockpitClient, after: int, direction: str, limit: int) -> dict:
    qs = f"after={after}&dir={direction}&limit={limit}"
    data = client.get(f"/api/serial/monitor/bytes?{qs}")
    chunks = data.get("chunks") or []
    next_after = chunks[-1]["seq"] if chunks else max(int(data.get("chunk_seq") or 0), after)
    text = "".join(
        base64.b64decode(c.get("data_b64") or "").decode("utf-8", "replace")
        for c in chunks
    )
    return {"active": data.get("active") is True, "chunks": chunks, "text": text,
            "next_after": next_after, "gap": data.get("gap") or 0}


MONITOR_ACTIONS = ("open", "close", "pause", "resume", "clear", "status")

# 只回这些字段：`open_session()` 的原始返回值含线参数/RTT/网络目标等大块，
# agent 只需要"开了没有、开在哪个口、还占多久"，其余留给面板。
_MONITOR_KEYS = ("ok", "adopted", "active", "state", "paused", "project", "port",
                 "baud", "backend", "kind", "lease_s", "lease_remaining_s",
                 "down_s", "conn", "reconnects")
_BYTES_KEYS = ("active", "state", "project", "port", "baud", "backend", "kind",
               "epoch", "chunk_seq", "covered", "gap", "paused")


def tool_serial_monitor(client: CockpitClient, args: dict) -> dict:
    """开关串口**监视**会话（只读；不是写串口）。

    没有这个工具时 agent 只能读已有会话的字节 —— 会话得由人先在面板点开，
    远程/无人值守场景就断了（`elab_serial_wait` 的提示曾指向不存在的
    `elab_serial action=monitor`，正是这个缺口）。open 以 ``actor=agent``
    登记、``allow_agent_write=False``：MCP 面永远不拿写串口的权限。
    """
    client.ensure()
    action = str(args.get("action") or "")
    if action not in MONITOR_ACTIONS:
        raise CockpitError(f"action 必须是 {'/'.join(MONITOR_ACTIONS)}：{action}")
    if action == "status":
        snap = client.get("/api/serial/monitor/bytes?after=0&dir=all&limit=0")
        return {"ok": True, **{k: snap.get(k) for k in _BYTES_KEYS if k in snap}}
    body: dict[str, Any] = {"action": action, "actor": "agent",
                            "allow_agent_write": False}
    for key in ("project", "port", "baud", "decoder"):
        if args.get(key) not in (None, ""):
            body[key] = args[key]
    if "lease_s" in args and args["lease_s"] is not None:
        body["lease_s"] = args["lease_s"]        # 显式给 0 = 不限（人的手动会话语义）
    elif action == "open":
        # agent 忘关是这个面最常见的事故：串口被一直占着，后面烧录的 run 全 409。
        # 默认给 5 分钟租约（`elab_serial_read/wait` 每次访问都会续租），
        # 到期内核读线程自己收摊（error="lease_expired"），面板能看到原因。
        body["lease_s"] = 300
    res = client.post("/api/serial/monitor", body)
    if res.get("ok") is False:
        raise CockpitError(str(res.get("error") or f"监视 {action} 失败"))
    out = {k: res.get(k) for k in _MONITOR_KEYS if k in res}
    out["ok"] = True
    if action == "open":
        out["hint"] = ("接着 elab_serial_wait 等 [alive] / elab_serial_read 增量读；"
                       "用完 action=close 让出口（闭环要串口时会等它）")
    return out


def tool_serial_read(client: CockpitClient, args: dict) -> dict:
    """增量读串口字节（rx/tx/all）。没有会话时 active=false，不报错。"""
    client.ensure()
    after = _int_arg(args, "after", 0, lo=0) or 0
    direction = str(args.get("direction") or "all")
    if direction not in ("all", "rx", "tx"):
        raise CockpitError(f"direction 必须是 all/rx/tx：{direction}")
    limit = _int_arg(args, "limit", 500, lo=1, hi=4096) or 500
    out = _read_chunks(client, after, direction, limit)
    return {"ok": True, "after": after, "direction": direction,
            "active": out["active"], "next_after": out["next_after"],
            "gap": out["gap"], "text": out["text"],
            "chunks": [{"seq": c.get("seq"), "dir": c.get("dir"), "len": c.get("len"),
                        "t": c.get("t")} for c in out["chunks"]]}


def tool_serial_wait(client: CockpitClient, args: dict) -> dict:
    """等匹配正则的串口行（判心跳/等日志）。超时返回 matched=false（不是错误）。"""
    client.ensure()
    pattern = str(args.get("pattern") or "")
    if not pattern:
        raise CockpitError("需要 pattern（正则表达式）")
    try:
        rx = re.compile(pattern)
    except re.error as exc:
        raise CockpitError(f"pattern 不是合法正则：{exc}") from exc
    direction = str(args.get("direction") or "rx")
    timeout_ms = _int_arg(args, "timeout_ms", 5000, lo=100, hi=60000) or 5000
    poll_ms = _int_arg(args, "poll_ms", 150, lo=50, hi=2000) or 150
    poll_s = poll_ms / 1000.0
    after = _int_arg(args, "after", 0, lo=0) or 0
    started = time.time()
    acc = ""
    while (time.time() - started) * 1000 < timeout_ms:
        out = _read_chunks(client, after, direction, 500)
        if not out["active"]:
            return {"ok": True, "matched": False, "active": False,
                    "note": "没有监视会话；先 elab_serial_session action=open（或让面板开监视）"}
        acc += out["text"]
        after = out["next_after"]
        m = rx.search(acc)
        if m is not None:
            lo = max(0, m.start() - 200)
            return {"ok": True, "matched": True, "match": m.group(0),
                    "elapsed_ms": int((time.time() - started) * 1000),
                    "context": acc[lo:m.end() + 200], "next_after": after}
        time.sleep(poll_s)
    return {"ok": True, "matched": False,
            "elapsed_ms": int((time.time() - started) * 1000),
            "text": acc[-500:], "next_after": after,
            "note": "超时；可加大 timeout_ms 或先确认设备在输出"}


# ── MCP 工具表 ───────────────────────────────────────────────────

def _schema(props: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props, "required": required or [],
            "additionalProperties": False}


TOOLS: list[dict] = [
    {
        "name": "elab_status",
        "description": "驾驶舱总览：工程与每步可用性、活动 run、串口端口/监视会话、硬件台账。只读，任何时候可调；写操作前先调它拿工程名。",
        "inputSchema": _schema({}),
        "handler": tool_status,
    },
    {
        "name": "elab_projects",
        "description": "工程清单（名字 + 根目录 + 每步可用性与原因）。只读。",
        "inputSchema": _schema({}),
        "handler": tool_projects,
    },
    {
        "name": "elab_plan",
        "description": "预览闭环将执行的计划：每步命令/产物/超时 + blockers（不可用原因）+ plan_digest（参数快照）。只读、不 spawn、不写盘。",
        "inputSchema": _schema({
            "project": {"type": "string", "description": "工程名（必填）"},
            "steps": {"type": "string", "description": "逗号分隔的步骤（缺省 = 工程默认档位）"},
            "clean": {"type": "boolean", "description": "预览 clean 构建"},
            "jobs": {"type": "integer", "description": "并行度 -j"},
        }, ["project"]),
        "handler": tool_plan,
    },
    {
        "name": "elab_run",
        "description": "发起闭环：plan=basic(只编译)/triple(编译+烧录+调试校验)/loop(全闭环)，或 steps 显式指定。返回 run id 与 plan_digest（与 elab_plan 同源）；不阻塞。同一会话单飞。",
        "inputSchema": _schema({
            "project": {"type": "string", "description": "工程名（必填）"},
            "plan": {"type": "string", "enum": ["basic", "triple", "loop"],
                     "description": "档位（默认 loop）"},
            "steps": {"type": "string", "description": "显式步骤（逗号分隔；给了就忽略 plan）"},
            "clean": {"type": "boolean", "description": "先删工作目录（不可逆）"},
            "jobs": {"type": "integer", "description": "并行度 -j"},
        }, ["project"]),
        "handler": tool_run,
    },
    {
        "name": "elab_run_status",
        "description": "看 run：不带 run 返回活动 run + 历史（默认 10 条，可按 project 过滤、history 加到 50）；带 run 返回该 run 的事件尾部（stdout/步骤进出）。只读。",
        "inputSchema": _schema({
            "run": {"type": "string", "description": "run id（缺省 = 当前活动 run）"},
            "limit": {"type": "integer", "description": "事件尾部行数（默认 80，上限 500）"},
            "history": {"type": "integer",
                        "description": "历史条数（默认 10，上限 50；/api/runs 会扫盘，越大越慢）"},
            "project": {"type": "string", "description": "只看某工程的历史 run"},
        }),
        "handler": tool_run_status,
    },
    {
        "name": "elab_log",
        "description": "读 run 日志尾部纯文本（可按 step 过滤）。run 缺省 = 当前活动 run；没有活动 run 时返回 ok=false 与提示。只读。",
        "inputSchema": _schema({
            "run": {"type": "string", "description": "run id（缺省 = 当前活动 run）"},
            "step": {"type": "string", "description": "只看某一步（doctor/build/flash/debug_verify/monitor）"},
            "tail": {"type": "integer", "description": "尾部行数（默认 200，上限 2000）"},
        }),
        "handler": tool_log,
    },
    {
        "name": "elab_cancel",
        "description": "取消当前/指定 run（杀整棵进程树）。人发的 run 也能取消。",
        "inputSchema": _schema({
            "run": {"type": "string", "description": "run id（缺省 = 当前活动 run）"},
            "reason": {"type": "string", "description": "取消原因（记入日志）"},
        }),
        "handler": tool_cancel,
    },
    {
        "name": "elab_serial_session",
        "description": "开/关串口监视会话（只读，不写串口）：open 按工程解析端口并登记 actor=agent（不授予写权），status 看当前会话，close 让出口。无人值守时先 open 再 wait/read。",
        "inputSchema": _schema({
            "action": {"type": "string",
                       "enum": list(MONITOR_ACTIONS),
                       "description": "open/close/pause/resume/clear/status"},
            "project": {"type": "string", "description": "工程名（open 时用于解析端口/波特率）"},
            "port": {"type": "string", "description": "显式端口（缺省按工程 serial.port 解析）"},
            "baud": {"type": "integer", "description": "波特率（缺省按工程配置）"},
            "lease_s": {"type": "number",
                        "description": "租约秒数（open 默认 300；0=不限）。读/wait 会续租，到期自动让出口"},
            "decoder": {"type": "string",
                        "description": "会话级解码器（justfloat/firewater/profile:<id>）"},
        }, ["action"]),
        "handler": tool_serial_monitor,
    },
    {
        "name": "elab_serial_read",
        "description": "增量读串口监视字节（rx/tx/all），返回 text + next_after 游标。没有会话时 active=false。只读。",
        "inputSchema": _schema({
            "after": {"type": "integer", "description": "上次的 next_after（缺省 0）"},
            "direction": {"type": "string", "enum": ["all", "rx", "tx"], "description": "方向（默认 all）"},
            "limit": {"type": "integer", "description": "最多批次数（默认 500，上限 4096）"},
        }),
        "handler": tool_serial_read,
    },
    {
        "name": "elab_serial_wait",
        "description": "等串口出现匹配正则的文本（判心跳/等 OK）。超时 matched=false，不是错误。只读。",
        "inputSchema": _schema({
            "pattern": {"type": "string", "description": "正则表达式（必填，如 \\[alive\\]）"},
            "after": {"type": "integer", "description": "起始游标（缺省 0 = 从环起点）"},
            "direction": {"type": "string", "enum": ["all", "rx", "tx"], "description": "方向（默认 rx）"},
            "timeout_ms": {"type": "integer", "description": "超时毫秒（默认 5000，上限 60000）"},
            "poll_ms": {"type": "integer", "description": "轮询间隔毫秒（默认 150）"},
        }, ["pattern"]),
        "handler": tool_serial_wait,
    },
]

TOOL_INDEX: dict[str, dict] = {t["name"]: t for t in TOOLS}


# ── JSON-RPC 分发 ────────────────────────────────────────────────

def _text(payload: Any, *, is_error: bool = False) -> dict:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
        "isError": is_error,
    }


def _ok(req_id: Any, result: Any) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _err(req_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def handle(request: dict, client: CockpitClient) -> dict | None:
    """处理一条 JSON-RPC 请求。通知（无 id）返回 None（不回包）。"""
    req_id = request.get("id")
    method = str(request.get("method") or "")
    params = request.get("params") or {}

    if method == "initialize":
        return _ok(req_id, {
            "protocolVersion": str(params.get("protocolVersion") or PROTOCOL_VERSION),
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": "elab 驾驶舱（编译/烧录/调试/串口）。先 elab_status 看现场 → "
                            "elab_plan 预览 → elab_run 发起 → elab_run_status 轮询。",
        })
    if method == "ping":
        return _ok(req_id, {})
    if method in ("notifications/initialized", "notifications/cancelled", "initialized"):
        return None
    if method == "tools/list":
        return _ok(req_id, {
            "tools": [{"name": t["name"], "description": t["description"],
                       "inputSchema": t["inputSchema"]} for t in TOOLS],
        })
    if method == "tools/call":
        name = str(params.get("name") or "")
        args = params.get("arguments") or {}
        tool = TOOL_INDEX.get(name)
        if tool is None:
            return _ok(req_id, _text({"ok": False, "error": f"未知工具：{name}"}, is_error=True))
        try:
            result = tool["handler"](client, args)
            return _ok(req_id, _text(result))
        except CockpitError as exc:
            return _ok(req_id, _text({"ok": False, "error": str(exc),
                                       "status": exc.status, "code": exc.code}, is_error=True))
        except Exception as exc:                     # noqa: BLE001
            return _ok(req_id, _text({"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                                     is_error=True))
    if method in ("resources/list", "prompts/list"):
        # 最小实现：宿主探测能力时回空表（比 method not found 更友好）。
        key = "resources" if method == "resources/list" else "prompts"
        return _ok(req_id, {key: []})
    return _err(req_id, -32601, f"未知方法：{method}")


def serve(client: CockpitClient, stdin=None, stdout=None) -> int:
    """stdio 主循环：一行一条 JSON-RPC（MCP stdio 传输是换行分隔，不是 Content-Length）。"""
    fin = stdin or sys.stdin
    fout = stdout or sys.stdout
    for line in fin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except ValueError:
            fout.write(json.dumps(_err(None, -32700, "JSON 解析失败"), ensure_ascii=False) + "\n")
            fout.flush()
            continue
        if isinstance(request, list):                # 批量（2025-03-26 起可选）
            out = [r for r in (handle(item, client) for item in request) if r is not None]
            payload = out
        else:
            payload = handle(request, client)
            if payload is None:
                continue
        fout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        fout.flush()
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="elab_mcp.server",
                                 description="elab 驾驶舱的 MCP stdio 服务器（薄客户端）")
    ap.add_argument("--url", default=os.environ.get(URL_ENV, DEFAULT_URL),
                    help=f"驾驶舱地址（默认 {URL_ENV} 或 {DEFAULT_URL}）")
    ap.add_argument("--token", default=os.environ.get(TOKEN_ENV),
                    help=f"远程访问令牌（默认读 {TOKEN_ENV}）")
    ap.add_argument("--no-autostart", action="store_true",
                    help="不自动拉起驾驶舱（CI / 远端驾驶舱场景）")
    ap.add_argument("--self-test", action="store_true",
                    help="打印工具表并退出（宿主配置前自检）")
    ap.add_argument("--dump-tools", action="store_true",
                    help="以 JSON 打印工具表（name/description/inputSchema）并退出"
                         "（驾驶舱设置页「工具能力」读取；只读、不连内核）")
    args = ap.parse_args(argv)

    if args.dump_tools:
        # ★ 唯一事实源就是 TOOLS；设置页只展示，不复制到别处
        json.dump(
            [
                {
                    "name": t["name"],
                    "description": t["description"],
                    "inputSchema": t["inputSchema"],
                }
                for t in TOOLS
            ],
            sys.stdout,
            ensure_ascii=False,
            indent=2,
        )
        sys.stdout.write("\n")
        return 0

    if args.self_test:
        for t in TOOLS:
            print(f"{t['name']}\t{t['description']}")
        return 0

    client = CockpitClient(args.url, args.token, autostart=not args.no_autostart,
                           log=lambda m: print(m, file=sys.stderr))
    try:
        return serve(client)
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
