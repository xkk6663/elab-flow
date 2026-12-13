"""elab-MCP 的单测：协议形状 + 工具契约 + 错误信封（不起进程、不碰硬件）。

为什么要测 `handle()` 而不是跑 stdio 子进程：
  * 协议层（initialize/tools/list/tools/call）是宿主唯一看到的面，坏在这里
    表现为"工具列表空/调用无响应"，排查成本极高；
  * 业务层用 FakeClient 注入响应，能把"没工程""plan 有 blockers"这类分支
    固定成判据，不受本机是否接着板子影响。
"""

from __future__ import annotations

import io
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "services"))

from elab_mcp import server as mcp                    # noqa: E402


class FakeClient:
    """按路径前缀回放响应；记录调用以便断言。"""

    def __init__(self, routes: dict[str, object] | None = None):
        self.routes = routes or {}
        self.calls: list[tuple[str, str, dict | None]] = []

    def ensure(self, **_kw):
        return None

    def get(self, path: str, **_kw):
        self.calls.append(("GET", path, None))
        for prefix, value in self.routes.items():
            if path.startswith(prefix):
                if isinstance(value, Exception):
                    raise value
                return value
        raise mcp.CockpitError(f"没有为 {path} 配置响应")

    def post(self, path: str, body: dict | None = None, **_kw):
        self.calls.append(("POST", path, body))
        for prefix, value in self.routes.items():
            if path.startswith(prefix):
                if isinstance(value, Exception):
                    raise value
                return value
        raise mcp.CockpitError(f"没有为 {path} 配置响应")


def call(name: str, args: dict | None = None, routes: dict | None = None):
    client = FakeClient(routes)
    res = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                      "params": {"name": name, "arguments": args or {}}}, client)
    assert res is not None
    result = res["result"]
    payload = json.loads(result["content"][0]["text"])
    return result, payload, client


class TestProtocol(unittest.TestCase):
    def test_initialize(self):
        client = FakeClient()
        res = mcp.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize",
                          "params": {"protocolVersion": "2025-06-18"}}, client)
        self.assertEqual(res["result"]["protocolVersion"], mcp.PROTOCOL_VERSION)
        self.assertEqual(res["result"]["serverInfo"]["name"], mcp.SERVER_NAME)
        self.assertIn("tools", res["result"]["capabilities"])

    def test_tools_list(self):
        res = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, FakeClient())
        names = [t["name"] for t in res["result"]["tools"]]
        self.assertEqual(len(names), 10)
        self.assertEqual(len(set(names)), 10)
        for n in names:
            self.assertTrue(n.startswith("elab_"), n)
        # 每条都要有可用的 inputSchema（宿主据此校验参数）
        for t in res["result"]["tools"]:
            self.assertEqual(t["inputSchema"]["type"], "object")
        # 工具表与分发实现必须一一对应（加了工具忘挂 handler = 调用即 AttributeError）
        for t in mcp.TOOLS:
            self.assertTrue(callable(t.get("handler")), t["name"])

    def test_notification_has_no_response(self):
        self.assertIsNone(mcp.handle({"jsonrpc": "2.0",
                                      "method": "notifications/initialized"}, FakeClient()))

    def test_unknown_method(self):
        res = mcp.handle({"jsonrpc": "2.0", "id": 2, "method": "nope"}, FakeClient())
        self.assertEqual(res["error"]["code"], -32601)

    def test_unknown_tool_is_error_envelope(self):
        res, payload, _ = call("elab_nope")
        self.assertTrue(res["isError"])
        self.assertFalse(payload["ok"])

    def test_serve_reads_lines_and_skips_notifications(self):
        fin = io.StringIO(
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n"
            + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
            + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}) + "\n"
            + "not-json\n"
        )
        fout = io.StringIO()
        mcp.serve(FakeClient(), stdin=fin, stdout=fout)
        lines = [json.loads(x) for x in fout.getvalue().splitlines()]
        self.assertEqual(len(lines), 3)                 # ping / tools.list / parse error
        self.assertEqual(lines[0]["result"], {})
        self.assertEqual(lines[2]["error"]["code"], -32700)


class TestTools(unittest.TestCase):
    def test_status_degrades_when_capabilities_missing(self):
        routes = {
            "/api/projects": {"projects": [{"name": "demo", "steps": {"build": {"ok": True}}}]},
            "/api/capabilities": mcp.CockpitError("内核过旧"),
            "/api/runs/active": {"active": []},
            "/api/hardware": {"busy": False, "activities": [], "reasons": [], "external": []},
        }
        res, payload, _ = call("elab_status", routes=routes)
        self.assertFalse(res["isError"])
        self.assertEqual(payload["projects"][0]["name"], "demo")
        self.assertIsNone(payload["serial"])
        self.assertTrue(any("能力表" in w for w in payload["warnings"]))

    def test_plan_passes_blockers_through_as_success(self):
        plan = {"project": "demo", "steps": [{"step": "flash", "ok": False,
                                              "blockers": ["探针不在位"]}]}
        res, payload, client = call("elab_plan", {"project": "demo"},
                                    {"/api/projects": {"projects": [{"name": "demo"}]},
                                     "/api/plan": plan})
        self.assertFalse(res["isError"])
        self.assertEqual(payload["steps"][0]["blockers"], ["探针不在位"])
        self.assertTrue(any(c[1].startswith("/api/plan?") for c in client.calls))

    def test_plan_unknown_project_is_error_with_choices(self):
        res, payload, _ = call("elab_plan", {"project": "nope"},
                               {"/api/projects": {"projects": [{"name": "demo"}, {"name": "other"}]}})
        self.assertTrue(res["isError"])
        self.assertIn("demo", payload["error"])
        self.assertIn("other", payload["error"])

    def test_run_uses_kernel_plan_steps(self):
        routes = {
            "/api/projects": {"projects": [{"name": "demo"}]},
            "/api/capabilities": {"meta": {"plans": [{"id": "triple",
                                                      "steps": ["build", "flash", "debug_verify"]}]}},
            "/api/run": {"run": "r-abc"},
        }
        res, payload, client = call("elab_run", {"project": "demo", "plan": "triple"}, routes)
        self.assertFalse(res["isError"])
        self.assertEqual(payload["steps"], ["build", "flash", "debug_verify"])
        body = [b for m, p, b in client.calls if p == "/api/run"][0]
        self.assertEqual(body["actor"], "agent")
        self.assertEqual(body["steps"], ["build", "flash", "debug_verify"])

    def test_run_falls_back_when_kernel_has_no_plans(self):
        routes = {
            "/api/projects": {"projects": [{"name": "demo"}]},
            "/api/capabilities": {},
            "/api/run": {"run": "r-1"},
        }
        _, payload, _ = call("elab_run", {"project": "demo", "plan": "basic"}, routes)
        self.assertEqual(payload["steps"], mcp.FALLBACK_PLANS["basic"])

    def test_run_reports_plan_digest_from_preview(self):
        routes = {
            "/api/projects": {"projects": [{"name": "demo"}]},
            "/api/capabilities": {},
            "/api/plan": {"digest": {"plan_digest": "sha256:abcd1234", "fields": {"target": "x"}}},
            "/api/run": {"run": "r-1"},
        }
        _, payload, _ = call("elab_run", {"project": "demo", "plan": "basic"}, routes)
        self.assertEqual(payload["plan_digest"], "sha256:abcd1234")
        self.assertEqual(payload["digest_fields"], {"target": "x"})

    def test_run_survives_preview_failure(self):
        """预览失败（老内核/端点在忙）不该拦住执行 —— digest 缺省即可。"""
        routes = {
            "/api/projects": {"projects": [{"name": "demo"}]},
            "/api/capabilities": {},
            "/api/plan": mcp.CockpitError("预览不可用"),
            "/api/run": {"run": "r-2"},
        }
        res, payload, _ = call("elab_run", {"project": "demo", "plan": "basic"}, routes)
        self.assertFalse(res["isError"])
        self.assertNotIn("plan_digest", payload)
        self.assertEqual(payload["run"], "r-2")

    def test_log_filters_by_step_and_tail(self):
        events = [
            {"topic": "run/step-enter", "step": "build"},
            {"topic": "proc/stdout", "step": "build", "line": "cc main.c"},
            {"topic": "run/step-exit", "step": "build", "ok": True},
            {"topic": "proc/stdout", "step": "flash", "line": "writing 0x0800"},
        ]
        routes = {"/api/run-events": {"events": events}}
        _, payload, _ = call("elab_log", {"run": "r-1", "step": "build"}, routes)
        self.assertEqual(payload["total"], 3)
        self.assertIn("cc main.c", payload["lines"])
        self.assertNotIn("writing 0x0800", "".join(payload["lines"]))
        _, only_tail, _ = call("elab_log", {"run": "r-1", "tail": 1}, routes)
        self.assertEqual(only_tail["lines"], ["writing 0x0800"])
        self.assertTrue(only_tail["truncated"])

    def test_log_without_active_run_is_fact_not_error(self):
        res, payload, _ = call("elab_log", {}, {"/api/runs/active": {"active": []}})
        self.assertFalse(res["isError"])
        self.assertFalse(payload["ok"])
        self.assertIn("没有进行中的 run", payload["error"])

    def test_cancel_without_active_run_is_fact_not_error(self):
        res, payload, _ = call("elab_cancel", {}, {"/api/runs/active": {"active": []}})
        self.assertFalse(res["isError"])
        self.assertFalse(payload["ok"])
        self.assertFalse(payload["cancelled"])

    def test_serial_wait_timeout_is_not_error(self):
        routes = {"/api/serial/monitor/bytes": {"active": True, "chunks": [], "chunk_seq": 5}}
        res, payload, _ = call("elab_serial_wait",
                               {"pattern": "\\[alive\\]", "timeout_ms": 120, "poll_ms": 50},
                               routes)
        self.assertFalse(res["isError"])
        self.assertFalse(payload["matched"])

    def test_serial_read_decodes_text_and_cursor(self):
        import base64
        data = {"active": True, "chunk_seq": 12, "gap": 0, "chunks": [
            {"seq": 10, "dir": "rx", "t": 1.0, "len": 5,
             "data_b64": base64.b64encode(b"hello").decode()},
            {"seq": 12, "dir": "rx", "t": 1.1, "len": 3,
             "data_b64": base64.b64encode(b"\nok").decode()},
        ]}
        _, payload, _ = call("elab_serial_read", {"direction": "rx"}, {"/api/serial/monitor/bytes": data})
        self.assertEqual(payload["text"], "hello\nok")
        self.assertEqual(payload["next_after"], 12)

    def test_plan_accepts_numeric_string_jobs(self):
        """宿主常把数字传成字符串：必须**生效**，不能被 `isinstance(int)` 静默丢掉。"""
        routes = {"/api/projects": {"projects": [{"name": "demo"}]},
                  "/api/plan": {"steps": []}}
        _, _, client = call("elab_plan", {"project": "demo", "jobs": "4"}, routes)
        qs = [p for m, p, b in client.calls if p.startswith("/api/plan?")][0]
        self.assertIn("jobs=4", qs)

    def test_plan_rejects_non_integer_jobs(self):
        routes = {"/api/projects": {"projects": [{"name": "demo"}]}}
        res, payload, _ = call("elab_plan", {"project": "demo", "jobs": "四"}, routes)
        self.assertTrue(res["isError"])
        self.assertIn("jobs", payload["error"])
        self.assertIn("整数", payload["error"])

    def test_run_status_history_and_project_filter(self):
        runs = [{"run": f"r{i}", "project": "demo" if i % 2 == 0 else "other",
                 "status": "ok"} for i in range(12)]
        routes = {"/api/runs/active": {"active": []}, "/api/runs": {"runs": runs}}
        _, payload, _ = call("elab_run_status", {"project": "demo", "history": 3}, routes)
        self.assertEqual(len(payload["recent"]), 3)
        self.assertTrue(all(r["project"] == "demo" for r in payload["recent"]))
        self.assertEqual(payload["history_total"], 6)     # 过滤后的总数，不是 12
        # 不给 history 时默认 10 条（/api/runs 扫盘，默认不付更大代价）
        _, dflt, _ = call("elab_run_status", {}, routes)
        self.assertEqual(len(dflt["recent"]), 10)
        self.assertEqual(dflt["history_total"], 12)

    def test_serial_monitor_open_is_read_only_and_agent_owned(self):
        routes = {"/api/serial/monitor": {"ok": True, "active": True, "project": "demo",
                                          "port": "COM10", "baud": 115200,
                                          "lease_s": 60.0, "line": {...}}}
        res, payload, client = call("elab_serial_session",
                                    {"action": "open", "project": "demo", "lease_s": 60},
                                    routes)
        self.assertFalse(res["isError"])
        self.assertEqual(payload["port"], "COM10")
        self.assertIn("elab_serial_wait", payload["hint"])
        body = [b for m, p, b in client.calls if p == "/api/serial/monitor"][0]
        self.assertEqual(body["action"], "open")
        self.assertEqual(body["actor"], "agent")
        self.assertIs(body["allow_agent_write"], False)   # MCP 永不拿写权
        self.assertEqual(body["lease_s"], 60)

    def test_serial_monitor_status_reads_bytes_snapshot(self):
        data = {"active": True, "state": "live", "project": "demo", "port": "COM10",
                "chunk_seq": 7, "covered": 7, "paused": False, "chunks": []}
        _, payload, _ = call("elab_serial_session", {"action": "status"},
                             {"/api/serial/monitor/bytes": data})
        self.assertEqual(payload["state"], "live")
        self.assertEqual(payload["chunk_seq"], 7)
        self.assertNotIn("chunks", payload)                # status 不搬字节

    def test_serial_monitor_open_defaults_to_lease(self):
        """不给 lease_s 时 open 必须带默认租约 —— 否则 agent 忘关会长期占口。"""
        routes = {"/api/serial/monitor": {"ok": True, "active": True, "port": "COM10"}}
        _, _, client = call("elab_serial_session", {"action": "open", "project": "demo"}, routes)
        body = [b for m, p, b in client.calls if p == "/api/serial/monitor"][0]
        self.assertEqual(body["lease_s"], 300)
        # 显式给 0 = 不限，必须原样透传（不能被默认值吃掉）
        _, _, c2 = call("elab_serial_session", {"action": "open", "project": "demo", "lease_s": 0},
                        routes)
        body2 = [b for m, p, b in c2.calls if p == "/api/serial/monitor"][0]
        self.assertEqual(body2["lease_s"], 0)

    def test_serial_monitor_rejected_open_is_error(self):
        routes = {"/api/serial/monitor": {"ok": False,
                                          "error": "监视已在进行（COM3@115200，state=live）"}}
        res, payload, _ = call("elab_serial_session", {"action": "open", "project": "demo"}, routes)
        self.assertTrue(res["isError"])
        self.assertIn("监视已在进行", payload["error"])

    def test_serial_monitor_rejects_unknown_action(self):
        res, payload, _ = call("elab_serial_session", {"action": "write"})
        self.assertTrue(res["isError"])
        self.assertIn("action 必须是", payload["error"])

    def test_serial_wait_bad_regex_is_error(self):
        res, payload, _ = call("elab_serial_wait", {"pattern": "["})
        self.assertTrue(res["isError"])
        self.assertIn("正则", payload["error"])


class TestClientBasics(unittest.TestCase):
    def test_host_port_and_loopback(self):
        c = mcp.CockpitClient("http://127.0.0.1:8400", autostart=False)
        self.assertEqual(c._host_port(), ("127.0.0.1", 8400))
        self.assertTrue(c._is_loopback())
        c6 = mcp.CockpitClient("http://[::1]:8401", autostart=False)
        self.assertEqual(c6._host_port(), ("::1", 8401))
        self.assertTrue(c6._is_loopback())
        remote = mcp.CockpitClient("http://192.168.1.5:8333", autostart=False)
        self.assertEqual(remote._host_port(), ("192.168.1.5", 8333))
        self.assertFalse(remote._is_loopback())

    def test_ensure_refuses_remote_autostart(self):
        c = mcp.CockpitClient("http://192.168.1.5:8333", autostart=True)
        with self.assertRaises(mcp.CockpitError) as ctx:
            c.ensure(wait_s=1)
        self.assertIn("远端需先手动启动", str(ctx.exception))


class TestLayering(unittest.TestCase):
    """MCP 面与内核之间唯一的合法缝隙是 HTTP —— 源码里不许出现内核 import。"""

    def test_no_kernel_imports(self):
        import re
        src = (ROOT / "services" / "elab_mcp" / "server.py").read_text(encoding="utf-8")
        mods = re.findall(r"^\s*(?:from|import)\s+(elab(?:\.[\w.]+)?)\b", src, re.M)
        self.assertEqual(mods, [], f"elab_mcp 不许 import 内核模块：{mods}")

    def test_stdlib_only(self):
        """`stdlib only` 是文档里的承诺（宿主机器上不必 pip install 任何东西）。

        承诺只写在文档里会漂：有人顺手 `import requests` 或 `import mcp`，
        本地装了包照样绿，换一台干净机器启动即崩。这里按 import 根模块白名单卡死。
        """
        import re
        src = (ROOT / "services" / "elab_mcp" / "server.py").read_text(encoding="utf-8")
        roots = {m.split(".")[0] for m in
                 re.findall(r"^\s*(?:from|import)\s+([A-Za-z_][\w.]*)", src, re.M)}
        allowed = {"__future__", "argparse", "base64", "json", "os", "pathlib", "re",
                   "subprocess", "sys", "time", "typing", "urllib"}
        self.assertEqual(roots - allowed, set(), "elab_mcp 只许 stdlib")

    def test_no_cockpit_imports(self):
        """也不许直接 import 驾驶舱：两个进程之间只走 HTTP（同机也不能短路）。"""
        import re
        src = (ROOT / "services" / "elab_mcp" / "server.py").read_text(encoding="utf-8")
        mods = re.findall(r"^\s*(?:from|import)\s+(cockpit(?:\.[\w.]+)?)\b", src, re.M)
        self.assertEqual(mods, [], f"elab_mcp 不许 import cockpit：{mods}")

    def test_fallback_plans_match_kernel(self):
        """兜底档位必须与内核 `KERNEL_PLANS` 逐字一致。

        MCP 源码不能 import 内核（上面那条门禁），所以把"防漂移"放在测试层：
        内核改档位而 MCP 兜底没跟 → 这里立刻红。表在源码里只是离线兜底，
        一旦内核可达，`_resolve_steps` 仍以 `capabilities.meta.plans` 为准。
        """
        from elab.flow import KERNEL_PLANS
        kernel = {p["id"]: list(p["steps"]) for p in KERNEL_PLANS}
        self.assertEqual(mcp.FALLBACK_PLANS, kernel)


if __name__ == "__main__":
    unittest.main()
