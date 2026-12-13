"""串口词汇表（``elab.serialmeta``）回归：形状 + 与 server 的同源身份。

词汇表搬出 HTTP 载体之后，这两条是"搬对了"的最低证据：
  1. ``cockpit.server.SERIAL_META`` **就是** 内核那一份（不是副本）；
  2. 表里前端要用的几个键结构没变（视图/格式/解码器/端点），改结构要过这里。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "services"))

from elab import serialmeta                            # noqa: E402


class SerialMetaTest(unittest.TestCase):
    def test_shape(self) -> None:
        meta = serialmeta.SERIAL_META
        for key in ("views", "formats", "encodings", "eols", "directions", "decoders",
                    "frames", "features", "transports", "widget", "line", "reconnect",
                    "buffer", "log_profiles", "run_yield", "loop"):
            self.assertIn(key, meta, f"SERIAL_META 缺键 {key}")
        self.assertIn("lines", meta["views"])
        self.assertIn("hex", meta["features"])
        self.assertTrue(meta["decoders"], "decoders 不能为空（至少要有 profile）")

    def test_endpoints_are_http_paths(self) -> None:
        """endpoints 是前端直接发的请求路径，必须是 `/api/...`。"""
        frames = serialmeta.SERIAL_META["frames"]
        for name, path in (frames.get("endpoints") or {}).items():
            self.assertTrue(str(path).startswith("/api/"),
                            f"frames.endpoints.{name} 不是 /api 路径：{path}")
        tmpl = frames.get("templates") or {}
        for name in ("list", "import"):
            self.assertTrue(str(tmpl.get(name) or "").startswith("/api/"),
                            f"frames.templates.{name} 不是 /api 路径")

    def test_server_exposes_same_object(self) -> None:
        from cockpit import server as srv  # noqa: PLC0415  局部导入避免全局副作用

        self.assertIs(srv.SERIAL_META, serialmeta.SERIAL_META)


if __name__ == "__main__":
    unittest.main()
