"""串口物理身份校验的守卫用例（P1-4）。

要钉死的一件事：**"拿不到"与"不一样"是两种结论**。

    mismatch → 拒跑（插错板了，烧下去就是事故）
    unknown  → 允许但提示（CH340 本来就不报序列号，判错会把正常开发全堵死）

这也是我们和"只写 COM10"的区别：名字相同不代表是同一块板。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "services")):
    if p not in sys.path:
        sys.path.insert(0, p)

from elab import serialport as sp            # noqa: E402


class IdentityStatus(unittest.TestCase):
    def test_unconfigured_passes(self):
        state, detail = sp.identity_status({}, {"vid": 1, "pid": 2})
        self.assertEqual(state, "unconfigured")
        self.assertIn("不校验", detail)

    def test_ok_when_vid_pid_match(self):
        state, _ = sp.identity_status({"vid": "0483", "pid": "374b"},
                                      {"vid": 0x0483, "pid": 0x374B, "sn": ""})
        self.assertEqual(state, "ok")

    def test_ok_accepts_hex_string_forms(self):
        state, _ = sp.identity_status({"vid": 0x0483, "pid": "0x374b"},
                                      {"vid": 0x0483, "pid": 0x374B})
        self.assertEqual(state, "ok")

    def test_vid_mismatch_is_rejected(self):
        state, detail = sp.identity_status({"vid": "0483", "pid": "374b"},
                                           {"vid": 0x2E88, "pid": 0x0003})
        self.assertEqual(state, "mismatch")
        self.assertIn("VID", detail)

    def test_pid_mismatch_is_rejected(self):
        state, detail = sp.identity_status({"vid": "0483", "pid": "374b"},
                                           {"vid": 0x0483, "pid": 0x3748})
        self.assertEqual(state, "mismatch")
        self.assertIn("PID", detail)

    def test_sn_mismatch_is_rejected(self):
        state, detail = sp.identity_status({"vid": "0483", "pid": "374b", "sn": "AAA"},
                                           {"vid": 0x0483, "pid": 0x374B, "sn": "BBB"})
        self.assertEqual(state, "mismatch")
        self.assertIn("SN", detail)

    def test_sn_unavailable_is_partial_ok(self):
        state, detail = sp.identity_status({"vid": "0483", "pid": "374b", "sn": "AAA"},
                                           {"vid": 0x0483, "pid": 0x374B, "sn": ""})
        self.assertEqual(state, "ok")
        self.assertIn("无法核验", detail)
        self.assertIn("SN", detail)

    def test_no_actual_is_unknown_not_mismatch(self):
        state, detail = sp.identity_status({"vid": "0483", "pid": "374b"}, {})
        self.assertEqual(state, "unknown")
        self.assertIn("拿不到", detail)

    def test_only_sn_expected_but_missing_is_unknown(self):
        # 期望里只有 SN（没有 vid/pid），而实际拿不到 SN → 一项都没核验成
        state, _ = sp.identity_status({"sn": "AAA"}, {"vid": 1, "pid": 2, "sn": ""})
        self.assertEqual(state, "unknown")


class PortIdentity(unittest.TestCase):
    def test_identity_omits_missing_fields(self):
        port = sp.Port(name="COM10", device="", kind="usb", vid=0x0483, pid=0x374B,
                       serial_number="")
        self.assertEqual(port.identity(), {"vid": "0483", "pid": "374b"})

    def test_identity_includes_sn(self):
        port = sp.Port(name="COM10", device="", kind="usb", vid=0x0483, pid=0x374B,
                       serial_number="ABC")
        self.assertEqual(port.identity(), {"vid": "0483", "pid": "374b", "sn": "ABC"})

    def test_identity_empty_when_no_usb_info(self):
        self.assertEqual(sp.Port(name="COM1", device="", kind="other").identity(), {})

    def test_str_unchanged(self):
        self.assertIn("COM10", str(sp.Port(name="COM10", device="", kind="usb")))


if __name__ == "__main__":
    unittest.main()
