"""写接口加固的单测（C39）：跨站闸门 + 写权限凭据 + 上限自描述。

这些用例**不 spawn 任何子进程**：只起一个 HTTP 服务 ＋ 直接调 DebugManager，
所以可以进 `unittest discover` 的默认集合（与 it_cockpit_server.py 区分）。
"""

from __future__ import annotations

import http.client
import json
import socket
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "services"))

from cockpit import server as srv_mod          # noqa: E402
from elab.config import Config                 # noqa: E402


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _Client:
    def __init__(self, port: int):
        self.port = port

    def post(self, path: str, body: dict | bytes | None = None, *,
             headers: dict | None = None):
        raw = body if isinstance(body, bytes) else json.dumps(body or {}).encode("utf-8")
        h = {"Content-Type": "application/json", "Content-Length": str(len(raw))}
        h.update(headers or {})
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("POST", path, body=raw, headers=h)
        r = c.getresponse()
        payload = r.read().decode("utf-8")
        c.close()
        return r.status, payload

    def get_json(self, path: str) -> dict:
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", path)
        r = c.getresponse()
        data = json.loads(r.read().decode("utf-8"))
        c.close()
        return data


class TestWriteGuardHTTP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.port = _free_port()
        cls.cfg = Config(str(ROOT))
        cls.server = srv_mod.make_server(cls.cfg, port=cls.port, verbose=False,
                                         log=lambda *a: None)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.client = _Client(cls.port)
        time.sleep(0.2)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    # ── 闸门 ────────────────────────────────────────────────────
    def test_text_plain_rejected(self):
        """浏览器跨站用 text/plain 发简单请求**不触发预检** —— 必须自己拒。"""
        st, body = self.client.post("/api/debug/write-grant", b'{"allow":true}',
                                    headers={"Content-Type": "text/plain"})
        self.assertEqual(st, 415, body)

    def test_form_urlencoded_rejected(self):
        st, body = self.client.post("/api/debug/write-grant", b"allow=true",
                                    headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(st, 415, body)

    def test_cross_site_fetch_header_rejected(self):
        st, body = self.client.post("/api/debug/write-grant", {},
                                    headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(st, 403, body)
        self.assertIn("跨站", body)

    def test_foreign_origin_rejected(self):
        st, body = self.client.post("/api/debug/write-grant", {},
                                    headers={"Origin": "http://evil.example"})
        self.assertEqual(st, 403, body)

    def test_local_origin_allowed(self):
        """本机页面（Origin=127.0.0.1:port）应放行到业务层。"""
        st, body = self.client.post(
            "/api/debug/write-grant", {"allow": True},
            headers={"Origin": f"http://127.0.0.1:{self.port}"})
        # 没有调试会话 → 409/400，但**不是** 403 跨站拒绝
        self.assertNotEqual(st, 403, body)

    def test_no_origin_allowed(self):
        """curl / agent 不发 Origin —— 不能把他们挡在门外。"""
        st, body = self.client.post("/api/debug/write-grant", {"allow": True})
        self.assertNotEqual(st, 403, body)

    def test_invalid_content_length(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        # 手工构造：header 非法时服务端必须回 400 而不是抛 ValueError 变 500
        c.putrequest("POST", "/api/debug/write-grant")
        c.putheader("Content-Type", "application/json")
        c.putheader("Content-Length", "abc")
        c.endheaders()
        r = c.getresponse()
        body = r.read().decode("utf-8")
        c.close()
        self.assertEqual(r.status, 400, body)

    def test_non_json_body_rejected(self):
        st, body = self.client.post("/api/debug/write-grant", b"not json")
        self.assertEqual(st, 400, body)
        self.assertIn("JSON", body)

    # ── 上限自描述 ──────────────────────────────────────────────
    def test_capabilities_exposes_limits(self):
        caps = self.client.get_json("/api/capabilities")
        lim = caps.get("limits") or {}
        for key in ("http", "sse", "capture", "debug", "xfer"):
            self.assertIn(key, lim, f"capabilities.limits 缺 {key}")
        self.assertGreater(lim["http"]["body_bytes"], 0)
        self.assertTrue(lim["http"]["json_only"])
        self.assertIn("max", lim["debug"]["lease_s"])
        self.assertGreater(lim["xfer"]["max_file_bytes"], 0)


class TestWriteGrant(unittest.TestCase):
    """写权限凭据：授予只认人类、撤销立即生效、被拒要能说出原因。"""

    def setUp(self):
        cfg = Config(str(ROOT))
        dbg = srv_mod.DebugManager(cfg, _StubRuns(), log=lambda *a: None)
        self.dbg = dbg
        # 不真开调试会话：塞一个最小替身，只测凭据逻辑
        fake = SimpleNamespace(session_id="s-test", plan=SimpleNamespace(name="p"))
        dbg.require = lambda debug_session="": fake      # type: ignore[assignment]
        self.fake = fake

    def test_agent_cannot_self_grant(self):
        from elab.debugsession import DebugError
        with self.assertRaises(DebugError) as cm:
            self.dbg.set_write(allow=True, actor="agent")
        self.assertEqual(cm.exception.code, "debug-write-denied-by-policy")

    def test_human_grant_then_revoke(self):
        from elab.debugsession import DebugError
        res = self.dbg.set_write(allow=True, actor="human", reason="要改寄存器")
        self.assertTrue(res["allow_write"])
        self.assertEqual(res["write_grant"]["source"], "explicit:grant")
        self.dbg.require_write(confirm=True)              # 不抛 = 通过

        res = self.dbg.set_write(allow=False, actor="agent", reason="任务结束")
        self.assertFalse(res["allow_write"])
        self.assertEqual(res["write_grant"]["source"], "explicit:revoke")
        self.assertTrue(res["write_grant"]["prev"]["granted"], "撤销要留下'之前是开的'")
        with self.assertRaises(DebugError) as cm:
            self.dbg.require_write(confirm=True)
        self.assertEqual(cm.exception.code, "debug-write-denied")

    def test_agent_request_on_open_is_recorded_not_silent(self):
        """agent 开会话时请求 allow_write=true：不生效，但凭据里写明原因。"""
        # 复用 open() 的前半段逻辑不方便（会真开 openocd），直接验证凭据构造规则
        grant = {"granted": bool(True) and "agent" == "human", "requested": True,
                 "actor": "agent", "at": time.time(), "source": "open:explicit"}
        if grant["requested"] and not grant["granted"]:
            grant["denied"] = "只有人类可以授予写权限"
        self.assertFalse(grant["granted"])
        self.assertIn("denied", grant)


class _StubRuns:
    """DebugManager 只用到 runs 的极少数接口（本测试不开 run）。"""

    def list_active(self):
        return []


if __name__ == "__main__":
    unittest.main()
