"""工具绑定解析（``elab.toolbinding``）—— "哪个 backend 用哪套工具"必须是数据。

架构审查 P1-b 的验收点：

1. **未声明** ``debug.tools`` → 默认 ARM 键（openocd / gdb），行为与改动前一致；
2. **声明了** → 完全按声明取（内核不认识厂商名）；
3. 兼容期：未声明且 backend 是 esp-idf/idf → 沿用历史映射（``LEGACY_ESP_IDF``），
   但只在 toolbinding 一处体现；
4. ``gdb_load``：显式声明优先，其次 ESP-IDF 不 load，其余"没声明 flash.images 才 load"。
"""

from __future__ import annotations

import os
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "services"))

from elab import toolbinding                       # noqa: E402
from elab.config import Host                       # noqa: E402


class FakeHost:
    """同形状假 Host：只提供 ``tool()`` / ``gdb`` / ``gdb_riscv``。"""

    def __init__(self, tools=None, gdb="", gdb_riscv=""):
        self._tools = tools or {}
        self.gdb = gdb
        self.gdb_riscv = gdb_riscv

    def tool(self, name):
        return self._tools.get(name, {})


class BindingTest(unittest.TestCase):
    def test_default_when_nothing_declared(self) -> None:
        chip = {"debug": {"target": "target/stm32f1x.cfg"}}
        b = toolbinding.binding(chip)
        self.assertEqual((b["openocd"], b["gdb"]), ("openocd", "gdb"))
        self.assertFalse(b["declared"])

    def test_declared_tools_win(self) -> None:
        chip = {"debug": {"backend": "esp-idf",
                          "tools": {"openocd": "idf_openocd", "gdb": "idf_gdb"}}}
        b = toolbinding.binding(chip)
        self.assertEqual((b["openocd"], b["gdb"]), ("idf_openocd", "idf_gdb"))
        self.assertTrue(b["declared"])

    def test_legacy_esp_idf_mapping(self) -> None:
        chip = {"debug": {"backend": "esp-idf"}}
        b = toolbinding.binding(chip)
        self.assertEqual(b["openocd"], "openocd_esp32")
        self.assertEqual(b["gdb"], "gdb_riscv")
        self.assertFalse(b["declared"])

    def test_openocd_reads_declared_key(self) -> None:
        host = FakeHost({"idf_openocd": {"path": "C:/idf/openocd.exe",
                                        "scripts": "C:/idf/scripts"}})
        chip = {"debug": {"tools": {"openocd": "idf_openocd"}}}
        got = toolbinding.openocd(host, chip)
        self.assertEqual(got["path"], "C:/idf/openocd.exe")
        self.assertEqual(got["scripts"], "C:/idf/scripts")
        self.assertEqual(got["name"], "idf_openocd")

    def test_openocd_missing_declared_key_is_empty_not_fallback(self) -> None:
        """声明了却没配：给空值让上层报错 —— **不回退**到 ARM 那套（会烧错脚本）。"""
        host = FakeHost({})
        chip = {"debug": {"tools": {"openocd": "idf_openocd"}}}
        got = toolbinding.openocd(host, chip)
        self.assertEqual((got["path"], got["scripts"]), ("", ""))

    def test_gdb_special_keys_use_host_properties(self) -> None:
        host = FakeHost(gdb="C:/arm/gdb.exe", gdb_riscv="C:/idf/gdb.exe")
        self.assertEqual(toolbinding.gdb(host, {"debug": {}}), "C:/arm/gdb.exe")
        self.assertEqual(toolbinding.gdb(host, {"debug": {"backend": "esp-idf"}}),
                         "C:/idf/gdb.exe")

    def test_gdb_custom_key_reads_tool_path(self) -> None:
        host = FakeHost({"my_gdb": {"path": "C:/x/gdb.exe"}})
        chip = {"debug": {"tools": {"gdb": "my_gdb"}}}
        self.assertEqual(toolbinding.gdb(host, chip), "C:/x/gdb.exe")

    def test_gdb_load(self) -> None:
        self.assertFalse(toolbinding.gdb_load({"debug": {"backend": "esp-idf"}}, []))
        self.assertTrue(toolbinding.gdb_load({"debug": {}}, []))
        self.assertFalse(toolbinding.gdb_load({"debug": {}}, [{"path": "a.bin"}]))
        # 显式声明优先于任何推导
        self.assertTrue(toolbinding.gdb_load({"debug": {"gdb_load": True}}, []))
        self.assertFalse(
            toolbinding.gdb_load({"debug": {"gdb_load": False}}, []) is True)


class HostToolTest(unittest.TestCase):
    """真 ``Host.tool()``：按名字取 + 环境变量覆盖（与既有属性同一套约定）。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        cfg = types.SimpleNamespace(
            root=self._tmp.name,
            host={"tools": {"openocd": {"path": "p1", "scripts": "s1"},
                            "idf_ocd": {"path": "p2", "scripts": "s2"}}},
        )
        self.host = Host(cfg)
        self._old = {k: os.environ.get(k) for k in ("ELAB_IDF_OCD", "ELAB_IDF_OCD_SCRIPTS")}

    def tearDown(self) -> None:
        for k, v in self._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def test_reads_declared_spec(self) -> None:
        self.assertEqual(self.host.tool("idf_ocd"), {"path": "p2", "scripts": "s2"})
        self.assertEqual(self.host.tool("nope"), {})

    def test_env_override(self) -> None:
        os.environ["ELAB_IDF_OCD"] = "C:/env/openocd.exe"
        os.environ["ELAB_IDF_OCD_SCRIPTS"] = "C:/env/scripts"
        got = self.host.tool("idf_ocd")
        self.assertEqual(got["path"], "C:/env/openocd.exe")
        self.assertEqual(got["scripts"], "C:/env/scripts")


if __name__ == "__main__":
    unittest.main()
