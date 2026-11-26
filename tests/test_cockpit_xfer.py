"""驾驶舱文件直传入口的单测（POST /api/serial/xfer）。

不碰真串口：patch 掉 transport / ymodem.send，验证 HTTP 闸门、体积/协议校验、
串口互斥、临时文件落盘与清理、失败语义（200 + ok:false）。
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
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "services"))

from cockpit import server as srv_mod          # noqa: E402
from elab.config import Config                 # noqa: E402
from elab import ymodem as ymodem_mod          # noqa: E402


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _Client:
    def __init__(self, port: int):
        self.port = port

    def post(self, path: str, body: bytes, *, headers: dict | None = None):
        h = {"Content-Type": "application/octet-stream", "Content-Length": str(len(body))}
        h.update(headers or {})
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        c.request("POST", path, body=body, headers=h)
        r = c.getresponse()
        payload = r.read().decode("utf-8")
        c.close()
        try:
            return r.status, json.loads(payload)
        except ValueError:
            return r.status, payload


class TestCockpitXfer(unittest.TestCase):
    PAYLOAD = b"\x00YMODEM\xff\x01payload"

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

    def _target(self):
        return SimpleNamespace(label="COMfake", baud=115200, port_spec="COMfake",
                               errors=(), reason="", kind="serial")

    def _patched(self, send_fn):
        """返回一组 patcher：空闲串口 + 假 transport + 指定发送行为。"""
        class _IO:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

        return (
            mock.patch.object(srv_mod.serialmon_mod, "status",
                              return_value={"active": False}),
            mock.patch.object(srv_mod.serialtransport_mod, "resolve",
                              side_effect=lambda *a, **k: self._target()),
            mock.patch.object(srv_mod.serialtransport_mod, "open",
                              side_effect=lambda *a, **k: _IO()),
            mock.patch.object(srv_mod.ymodem_mod, "send", side_effect=send_fn),
        )

    def test_octet_stream_allowed_only_for_xfer(self):
        """二进制 body 只对 xfer 放行，普通写接口仍一律拒（C39a 不退化）。"""
        def capture(*_a, **_k):
            return {"ok": True, "packets": 1}

        patches = self._patched(capture)
        with patches[0], patches[1], patches[2], patches[3]:
            st, out = self.client.post("/api/serial/xfer", self.PAYLOAD,
                                       headers={"X-Elab-File": "fw.bin"})
        self.assertEqual(st, 200, out)
        self.assertTrue(out.get("ok"), out)

        st, out = self.client.post(
            "/api/debug/write-grant", b'{"allow":true}',
            headers={"Content-Type": "application/octet-stream"})
        self.assertEqual(st, 415, out)

    def test_bad_requests(self):
        st, out = self.client.post("/api/serial/xfer?baud=abc", self.PAYLOAD)
        self.assertEqual(st, 400, out)
        self.assertIn("波特率非法", str(out))

        st, out = self.client.post("/api/serial/xfer", b"")
        self.assertEqual(st, 400, out)
        self.assertIn("请求体为空", str(out))

        st, out = self.client.post("/api/serial/xfer", self.PAYLOAD,
                                   headers={"X-Elab-Proto": "zmodem"})
        self.assertEqual(st, 400, out)
        self.assertIn("未知协议", str(out))

    def test_file_landed_in_temp_and_removed(self):
        seen: dict = {}

        def capture(_io, files, **kwargs):
            item = files[0]
            seen["name"] = item.name
            seen["data"] = item.payload()
            seen["path"] = str(item.path)
            seen["proto"] = kwargs.get("proto")
            return {"ok": True, "packets": 3, "retries": 0, "seconds": 0.4}

        patches = self._patched(capture)
        with patches[0], patches[1], patches[2], patches[3]:
            st, out = self.client.post("/api/serial/xfer?project=p1", self.PAYLOAD,
                                       headers={"X-Elab-File": "firmware.bin"})
        self.assertEqual(st, 200, out)
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["file"], "firmware.bin")
        self.assertEqual(out["size"], len(self.PAYLOAD))
        self.assertEqual(out["proto"], "ymodem")
        self.assertEqual(seen["name"], "firmware.bin")
        self.assertEqual(seen["data"], self.PAYLOAD)
        self.assertEqual(seen["proto"], "ymodem")
        self.assertIn("elab-xfer-", seen["path"])
        self.assertFalse(Path(seen["path"]).exists(), "临时文件必须传完即删")

    def test_filename_sanitized(self):
        seen: dict = {}

        def capture(_io, files, **_k):
            seen["name"] = files[0].name
            return {"ok": True, "packets": 1}

        patches = self._patched(capture)
        with patches[0], patches[1], patches[2], patches[3]:
            st, out = self.client.post(
                "/api/serial/xfer", b"abc",
                headers={"X-Elab-File": "../../evil/fw?.bin"})
        self.assertEqual(st, 200, out)
        self.assertEqual(seen["name"], "fw_.bin")

    def test_monitor_busy_rejected(self):
        with mock.patch.object(srv_mod.serialmon_mod, "status",
                               return_value={"active": True, "port": "COMfake"}):
            st, out = self.client.post("/api/serial/xfer", self.PAYLOAD)
        self.assertEqual(st, 409, out)
        self.assertIn("关闭监视", str(out))

    def test_run_busy_rejected(self):
        busy = {"run": "r1", "alive": True, "steps": ["flash"]}
        with mock.patch.object(srv_mod.serialmon_mod, "status",
                               return_value={"active": False}), \
             mock.patch.object(srv_mod.RunManager, "list_active",
                               return_value=[busy]):
            # handler.mgr 是 RunManager 实例；patch 类方法即可影响它
            st, out = self.client.post("/api/serial/xfer", self.PAYLOAD)
        self.assertEqual(st, 409, out)
        self.assertIn("r1", str(out))

    def test_transfer_failure_is_200_ok_false(self):
        def boom(*_a, **_k):
            raise ymodem_mod.XferError("xfer-timeout", "对端一直没回 C")

        patches = self._patched(boom)
        with patches[0], patches[1], patches[2], patches[3]:
            st, out = self.client.post("/api/serial/xfer", self.PAYLOAD)
        self.assertEqual(st, 200, out)
        self.assertFalse(out["ok"])
        self.assertEqual(out["code"], "xfer-timeout")
        self.assertEqual(out["error"], "对端一直没回 C")   # 前端统一读 error


if __name__ == "__main__":
    unittest.main()
