"""USB 驱动三态的守卫用例（离线：PnP 设备表用注入的假表）。

钉死的是判据本身 —— **Service 名 + ConfigManagerErrorCode**，不是"设备在不在"：

    err=28        → 设备在、没驱动（这是"装驱动"的信号，不是"板子没插"）
    service=WinUSB → 被 Zadig 换过驱动（keil 能用、openocd 找不到，就在这一格）
    service=期望值 且 err=0 → 唯一算 ok 的组合
    查不到表       → unknown（绝不折叠成 missing，否则会误导人去重装）
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "services")):
    if p not in sys.path:
        sys.path.insert(0, p)

from elab import drivers as drv            # noqa: E402


def row(dev_id="USB\\VID_1F3A&PID_EFE8\\5&1A2B", service="usbUDisc", err=0,
        name="Allwinner FEL", present=True):
    return {"DeviceID": dev_id, "Name": name, "Service": service,
            "ConfigManagerErrorCode": err, "Status": "OK", "Present": present}


SPEC = drv.Spec(vid=0x1F3A, pid=0xEFE8, want_service="usbUDisc",
                label="全志 FEL 驱动", pack="allwinner/a64")


class IdParsing(unittest.TestCase):
    def test_parse_variants(self):
        for text in ("1f3a", "1F3A", "0x1f3a", 0x1f3a, "0X1F3A"):
            self.assertEqual(drv.parse_id(text), 0x1F3A, text)

    def test_reject_garbage(self):
        for bad in (None, "", "xyz", "0x1ffff", -1):
            self.assertIsNone(drv.parse_id(bad), repr(bad))

    def test_spec_from_nested_and_flat(self):
        nested = drv.spec_from_dict({"match": {"vid": "1f3a", "pid": "efe8"},
                                     "want_service": "usbUDisc", "label": "FEL"})
        flat = drv.spec_from_dict({"vid": "1f3a", "pid": "efe8", "service": "usbUDisc"})
        self.assertEqual((nested.vid, nested.pid), (0x1F3A, 0xEFE8))
        self.assertEqual(flat.want_service, "usbUDisc")

    def test_spec_requires_vid_and_pid(self):
        self.assertIsNone(drv.spec_from_dict({"vid": "1f3a"}))
        self.assertIsNone(drv.spec_from_dict({"match": {"vid": "zz", "pid": "efe8"}}))


class ProbeVerdicts(unittest.TestCase):
    def test_ok(self):
        r = drv.probe(SPEC, [row()])
        self.assertEqual(r["state"], "ok")
        self.assertEqual(r["code"], "driver-ok")

    def test_device_present_without_driver_is_missing(self):
        r = drv.probe(SPEC, [row(service=None, err=28)])
        self.assertEqual(r["state"], "missing")
        # 关键区别：设备**在**（present），所以这不是"没插板"
        self.assertTrue(r["devices"][0]["present"])

    def test_zadig_winusb_is_wrong_binding(self):
        r = drv.probe(SPEC, [row(service="WinUSB", err=0)])
        self.assertEqual(r["state"], "wrong-binding")
        self.assertIn("WinUSB", r["devices"][0]["why"])

    def test_other_service_is_wrong_binding(self):
        r = drv.probe(SPEC, [row(service="usbccgp")])
        self.assertEqual(r["state"], "wrong-binding")

    def test_empty_service_is_wrong_binding(self):
        r = drv.probe(SPEC, [row(service="")])
        self.assertEqual(r["state"], "wrong-binding")

    def test_absent_device_is_missing_without_rows(self):
        r = drv.probe(SPEC, [row(dev_id="USB\\VID_0483&PID_3748\\x")])
        self.assertEqual(r["state"], "missing")
        self.assertEqual(r["devices"], [])

    def test_disabled_is_wrong_binding(self):
        r = drv.probe(SPEC, [row(err=22)])
        self.assertEqual(r["state"], "wrong-binding")
        self.assertIn("禁用", r["devices"][0]["why"])

    def test_table_unavailable_is_unknown(self):
        orig = drv.pnp_table

        def boom():
            raise drv.PnpUnavailable("没有 PowerShell")

        drv.pnp_table = boom
        try:
            r = drv.probe(SPEC, None)
        finally:
            drv.pnp_table = orig
        self.assertEqual(r["state"], "unknown")
        self.assertNotEqual(r["state"], "missing", "查不到 ≠ 没插")

    def test_match_is_prefix_based(self):
        # 设备 ID 大小写不同、后缀不同，仍要命中（同一个 VID/PID）
        r = drv.probe(SPEC, [row(dev_id="usb\\vid_1f3a&pid_efe8\\9&XYZ")])
        self.assertEqual(r["state"], "ok")


class InstallPlan(unittest.TestCase):
    def test_argv_keeps_path_as_single_arg(self):
        argv = drv.install_argv(r"C:\Program Files\drv\usbdrv.inf")
        self.assertEqual(argv, ["pnputil", "/add-driver",
                                r"C:\Program Files\drv\usbdrv.inf", "/install"])

    def test_argv_requires_inf(self):
        with self.assertRaises(ValueError):
            drv.install_argv("")

    def test_exit_codes(self):
        self.assertTrue(drv.explain_exit(0)[0])
        self.assertTrue(drv.explain_exit(3010)[0])
        self.assertIn("重启", drv.explain_exit(3010)[1])
        self.assertFalse(drv.explain_exit(1223)[0])
        self.assertIn("取消", drv.explain_exit(1223)[1])
        self.assertFalse(drv.explain_exit(8)[0])

    def test_stage_whitelist(self):
        spec = drv.Spec(vid=1, pid=2, inf="a.inf", files=("a.inf", "a.sys", "a.cat"))
        self.assertEqual(drv.files_to_stage(spec), ("a.inf", "a.sys", "a.cat"))
        self.assertEqual(drv.files_to_stage(drv.Spec(vid=1, pid=2, inf="a.inf")),
                         ("a.inf",))


class PackSpecs(unittest.TestCase):
    def test_specs_flattened_from_packs(self):
        class Cfg:
            packs = {
                "allwinner/a64": {"manifest": {"drivers": [
                    {"match": {"vid": "1f3a", "pid": "efe8"},
                     "want_service": "usbUDisc", "label": "FEL"}]}},
                "st/stm32": {"manifest": {}},
                "broken": {"manifest": {"drivers": "not-a-list"}},
            }
        specs = drv.specs_from_cfg(Cfg())
        self.assertEqual(len(specs), 1)
        self.assertEqual(specs[0].pack, "allwinner/a64")

    def test_packs_unreadable_is_not_fatal(self):
        class Cfg:
            @property
            def packs(self):
                raise RuntimeError("包全坏了")
        self.assertEqual(drv.specs_from_cfg(Cfg()), [])


if __name__ == "__main__":
    unittest.main()
