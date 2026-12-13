"""跨宿主机令牌鉴权（C 批 C6）：/api/* 必须带 Bearer 才能用。

为什么单测（而不是只靠 `_guard_auth` 读代码）：
  * 令牌是**唯一**把「烧录/串口权限」关在本机的手段。默认 loopback 不设令牌，
    所以"设了令牌"这条路径只有测试会走到 —— 一旦漏拦就是静默开放。
  * 判据是 HTTP 状态（401 / 200），不是内部函数返回值：静态资源与 API 走的是
    同一个 handler，只拦 `/api/*` 这件事必须从外部观测。

不 spawn 子进程；`main()` 的启动前校验用参数级调用验证（不真的 bind）。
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

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "services"))

from cockpit import server as srv_mod          # noqa: E402
from elab.config import Config                 # noqa: E402

TOKEN = "t0ken-for-test"


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _get(port: int, path: str, *, headers: dict | None = None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request("GET", path, headers=headers or {})
    r = c.getresponse()
    body = r.read().decode("utf-8")
    c.close()
    return r.status, body


class TestCockpitToken(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.port = _free_port()
        cls.cfg = Config(str(ROOT))
        cls.server = srv_mod.make_server(
            cls.cfg, port=cls.port, verbose=False, log=lambda *a: None, token=TOKEN,
        )
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        time.sleep(0.2)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_api_without_token_is_401(self):
        st, body = _get(self.port, "/api/capabilities")
        self.assertEqual(st, 401, body)
        self.assertIn("Bearer", body)

    def test_api_with_wrong_token_is_401(self):
        st, body = _get(self.port, "/api/capabilities",
                        headers={"Authorization": "Bearer nope"})
        self.assertEqual(st, 401, body)

    def test_api_with_token_is_200(self):
        st, body = _get(self.port, "/api/capabilities",
                        headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(st, 200, body)
        self.assertIn("meta", json.loads(body))

    def test_raw_token_without_bearer_prefix_also_accepted(self):
        """curl -H "Authorization: <token>" 这种写法也认（少一个坑）。"""
        st, body = _get(self.port, "/api/capabilities",
                        headers={"Authorization": TOKEN})
        self.assertEqual(st, 200, body)

    def test_static_is_not_gated(self):
        """静态资源只是前端壳：没有令牌也不该 401（否则页面打不开，连输令牌的地方都没有）。"""
        st, _body = _get(self.port, "/")
        self.assertNotEqual(st, 401)

    def test_main_refuses_non_loopback_without_token(self):
        """对外监听且没令牌 → 启动前拒绝（返回 2），不是"绑上再说"。"""
        rc = srv_mod.main(["--host", "0.0.0.0", "--port", str(_free_port())])
        self.assertEqual(rc, 2)


class TestCockpitNoToken(unittest.TestCase):
    """不设令牌（本机默认）：API 直接可用 —— 不能把本机体验也一起锁死。"""

    @classmethod
    def setUpClass(cls):
        cls.port = _free_port()
        cls.cfg = Config(str(ROOT))
        cls.server = srv_mod.make_server(
            cls.cfg, port=cls.port, verbose=False, log=lambda *a: None, token="",
        )
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        time.sleep(0.2)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_api_open_without_token(self):
        st, body = _get(self.port, "/api/capabilities")
        self.assertEqual(st, 200, body)


if __name__ == "__main__":
    unittest.main()
