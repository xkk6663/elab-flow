"""CMSIS-Pack 导入器（elab.packimport）的离线单测。

    python -m unittest tests.test_packimport

覆盖：三级继承 / memory 识别 / svd 取文件名 / 缺 memory 的设备不写盘 /
zip 只读不解压 / 生成器版本陈旧检测 / 渲染不编造 openocd_target。
全部在临时目录里造 PDSC，不碰仓库的 packs/。
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services"))

from elab import packimport as pi  # noqa: E402

PDSC = """<?xml version="1.0" encoding="UTF-8"?>
<package schemaVersion="1.7.29">
  <vendor>TestVendor</vendor>
  <name>Test.DevFamily_DFP</name>
  <version>1.2.3</version>
  <devices>
    <family Dfamily="STM32F1 Series" Dvendor="TestVendor:13">
      <processor Dcore="Cortex-M3" DcoreVersion="r2p0" Dfpu="NO_FPU" Dmpu="MPU"/>
      <subFamily DsubFamily="STM32F103">
        <debug svd="SVD/STM32F103.svd" __ap="0"/>
        <device Dname="STM32F103C8">
          <memory name="FLASH" access="rx" start="0x8000000" size="0x10000"/>
          <memory name="RAM" access="rwx" start="0x20000000" size="0x5000"/>
          <variant Dvariant="STM32F103C8T6"/>
        </device>
        <device Dname="STM32F103RC">
          <memory name="FLASH" access="rx" start="0x8000000" size="0x40000"/>
          <memory name="RAM" access="rwx" start="0x20000000" size="0xC000"/>
          <algorithm name="STM32F10x_256.FLM" start="0x8000000" size="0x40000"/>
        </device>
        <device Dname="STM32F103_NO_MEM"/>
      </subFamily>
    </family>
  </devices>
</package>
"""

PDSC_FPU = PDSC.replace('Dfpu="NO_FPU"', 'Dfpu="SP_FPU"').replace(
    'Dcore="Cortex-M3"', 'Dcore="Cortex-M4"')

#: 实测 STM32F4 pack 的形状：device 只有 FLASH 一条 <memory>，RAM 只在
#: <feature type="Memory" name="RAM" n="…"> 里有大小、没有起始地址。
PDSC_MEM_FEATURE = """<?xml version="1.0" encoding="UTF-8"?>
<package schemaVersion="1.7.29">
  <vendor>TestVendor</vendor>
  <name>F4_DFP</name>
  <releases><release version="1.0.0"/></releases>
  <devices>
    <family Dfamily="STM32F4 Series">
      <processor Dcore="Cortex-M4" Dfpu="SP_FPU"/>
      <subFamily DsubFamily="STM32F405">
        <debug svd="SVD/STM32F405.svd"/>
        <device Dname="STM32F405RG">
          <memory name="FLASH" access="rx" start="0x8000000" size="0x100000"/>
          <feature type="Memory" name="RAM" n="131072"/>
        </device>
      </subFamily>
    </family>
  </devices>
</package>
"""


class ParseTests(unittest.TestCase):
    def test_three_level_inheritance(self):
        info, devs = pi.parse_pdsc(PDSC, source="t.pdsc")
        self.assertEqual(info.vendor, "TestVendor")
        self.assertEqual(info.version, "1.2.3")
        by = {d.name: d for d in devs}
        self.assertIn("STM32F103C8", by)
        c8 = by["STM32F103C8"]
        # processor 来自 family，svd 来自 subFamily
        self.assertEqual(c8.core, "Cortex-M3")
        self.assertEqual(c8.arch, "arm")
        self.assertEqual(c8.svd, "STM32F103.svd")   # 去掉了 SVD/ 前缀
        self.assertEqual(c8.family, "stm32f1")      # Dfamily 归一化
        self.assertEqual((c8.flash.start, c8.flash.size), (0x08000000, 0x10000))
        self.assertEqual((c8.ram.start, c8.ram.size), (0x20000000, 0x5000))
        self.assertEqual(c8.fpu, "NO_FPU")
        self.assertEqual(pi._fpu_of(c8.fpu), "none")

    def test_variant_is_not_expanded_into_device(self):
        """variant 是封装/订货号，不是新芯片 —— 生成 95 个型号文件没意义。"""
        _info, devs = pi.parse_pdsc(PDSC, source="t.pdsc")
        self.assertNotIn("STM32F103C8T6", [d.name for d in devs])

    def test_device_without_memory_is_flagged(self):
        _info, devs = pi.parse_pdsc(PDSC, source="t.pdsc")
        bad = [d for d in devs if d.name == "STM32F103_NO_MEM"][0]
        self.assertIsNone(bad.flash)
        self.assertTrue(any("FLASH" in w for w in bad.warnings))

    def test_algorithm_recorded_but_not_used(self):
        _info, devs = pi.parse_pdsc(PDSC, source="t.pdsc")
        rc = [d for d in devs if d.name == "STM32F103RC"][0]
        self.assertEqual(rc.algorithms, ["STM32F10x_256.FLM"])

    def test_fpu_hard_detected(self):
        _info, devs = pi.parse_pdsc(PDSC_FPU, source="t.pdsc")
        c8 = [d for d in devs if d.name == "STM32F103C8"][0]
        self.assertEqual(c8.core, "Cortex-M4")
        self.assertEqual(pi._fpu_of(c8.fpu), "hard")

    def test_ram_size_from_feature_without_start(self):
        """ST F4 的写法：RAM 只有 <feature> 大小。size 落实、origin 必须留 TODO。"""
        info, devs = pi.parse_pdsc(PDSC_MEM_FEATURE, source="f4.pdsc")
        rg = devs[0]
        self.assertIsNone(rg.ram)
        self.assertEqual(rg.ram_hint, 131072)
        self.assertTrue(any("起始地址需人工补" in w for w in rg.warnings))
        text = pi.render_chip_yaml(rg, info, vendor="st")
        self.assertIn("ram:   { origin: TODO, length: 0x20000 }", text)
        # flash 正常，不能被 RAM 的 TODO 带偏
        self.assertIn("flash: { origin: 0x08000000, length: 0x100000 }", text)
        # 有 flash 就必须能生成（不能因为 RAM 缺 origin 就整台跳过）
        self.assertNotIn("FLASH 定位缺失", text)

    def test_bad_xml_rejected(self):
        with self.assertRaises(pi.PackImportError):
            pi.parse_pdsc("<package><devices>", source="t.pdsc")
        with self.assertRaises(pi.PackImportError):
            pi.parse_pdsc("<notpackage/>", source="t.pdsc")


class RenderTests(unittest.TestCase):
    def setUp(self):
        self.info, self.devs = pi.parse_pdsc(PDSC, source="Test.pdsc")
        self.c8 = [d for d in self.devs if d.name == "STM32F103C8"][0]

    def test_yaml_has_generated_by_and_no_fake_facts(self):
        text = pi.render_chip_yaml(self.c8, self.info)
        self.assertIn(pi.GEN_LINE, text)
        self.assertIn("id: stm32f103c8", text)
        self.assertIn("platform: stm32", text)
        self.assertIn("flash: { origin: 0x08000000, length: 0x10000 }", text)
        self.assertIn("svd: STM32F103.svd", text)
        # 关键：没有 openocd_target 就不许写一个假的
        self.assertNotIn("openocd_target: target/", text)
        self.assertIn("TODO openocd_target", text)
        # 待补字段必须显式列出，不能悄悄留空
        for key in ("compiler_defines", "linker.filename", "ota_layout", "pitfalls"):
            self.assertIn(key, text)

    def test_yaml_parses_with_kernel_loader(self):
        """生成的 YAML 必须能被内核自己的解析器吃下（否则等于没生成）。"""
        from elab import _yaml
        text = pi.render_chip_yaml(self.c8, self.info)
        data = _yaml.load(text)
        self.assertEqual(data["id"], "stm32f103c8")
        # 内核解析器会把 0x… 归一成 int（这正是 ota_layout / doctor 对账要的形状）
        self.assertEqual(data["memory"]["flash"]["origin"], 0x08000000)
        self.assertEqual(data["memory"]["flash"]["length"], 0x10000)
        self.assertEqual(data["core"]["cpu"], "cortex-m3")

    def test_pack_yaml_is_valid_for_loader(self):
        from elab import _yaml
        data = _yaml.load(pi.render_pack_yaml(self.info, vendor="testvendor", platform="stm32"))
        self.assertEqual(data["name"], "testvendor/stm32")
        self.assertEqual(data["vendor_fingerprints"], [])


class ImportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="elab-packimport-"))
        self.pdsc = self.tmp / "Test.pdsc"
        self.pdsc.write_text(PDSC, encoding="utf-8")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_import_writes_yaml_and_report(self):
        out = self.tmp / "pack"
        rep = pi.import_pack(self.pdsc, out, openocd_scripts=None)
        self.assertEqual(rep["counts"]["devices"], 3)
        self.assertEqual(rep["counts"]["written"], 2)   # 缺 memory 的那台跳过
        self.assertEqual(rep["counts"]["skipped"], 1)
        self.assertTrue((out / "chips" / "stm32f103c8.yaml").exists())
        self.assertTrue((out / "pack.yaml").exists())
        saved = json.loads((out / "scan-report.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["generated_by"]["version"], pi.SCANNER_VERSION)
        self.assertEqual(saved["skipped"][0]["part"], "STM32F103_NO_MEM")

    def test_match_and_max(self):
        rep = pi.import_pack(self.pdsc, self.tmp / "p2", match="F103RC")
        self.assertEqual(rep["counts"]["selected"], 1)
        rep = pi.import_pack(self.pdsc, self.tmp / "p3", max_devices=1)
        self.assertEqual(rep["counts"]["selected"], 1)

    def test_dry_run_writes_nothing(self):
        out = self.tmp / "dry"
        rep = pi.import_pack(self.pdsc, out, dry_run=True)
        self.assertEqual(rep["counts"]["written"], 0)
        self.assertFalse(out.exists())

    def test_read_from_zip_without_extracting(self):
        """``.pack`` 只 read 那一个成员：压缩包里带 ``../`` 成员也不落盘。"""
        zpath = self.tmp / "Test.pack"
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr("Test.pdsc", PDSC)
            zf.writestr("../../evil.txt", "x")
            zf.writestr("SVD/STM32F103.svd", "<device/>")
        text, src = pi.read_pdsc_text(zpath)
        self.assertIn("<family", text)
        self.assertIn("Test.pack!Test.pdsc", src)
        self.assertFalse((self.tmp.parent / "evil.txt").exists())

    def test_openocd_candidates_are_hints_only(self):
        scripts = self.tmp / "scripts"
        (scripts / "target").mkdir(parents=True)
        (scripts / "target" / "stm32f1x.cfg").write_text("", encoding="utf-8")
        (scripts / "target" / "stm32f4x.cfg").write_text("", encoding="utf-8")
        hints = pi.openocd_target_candidates(scripts, "stm32f1")
        self.assertIn("target/stm32f1x.cfg", hints)
        self.assertNotIn("target/stm32f4x.cfg", hints)
        self.assertEqual(pi.openocd_target_candidates(None, "stm32f1"), [])


class StaleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="elab-stale-"))
        self.out = self.tmp / "pack"
        pi.import_pack(
            self._write_pdsc(), self.out)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_pdsc(self) -> Path:
        p = self.tmp / "Test.pdsc"
        p.write_text(PDSC, encoding="utf-8")
        return p

    def test_fresh_is_not_stale(self):
        rep = pi.check_dir(self.out)
        self.assertEqual(rep["stale"], 0)
        self.assertGreaterEqual(len(rep["files"]), 2)

    def test_older_generator_marked_stale(self):
        f = self.out / "chips" / "stm32f103c8.yaml"
        text = f.read_text(encoding="utf-8").replace(
            f"{pi.SCANNER_TOOL}/{pi.SCANNER_VERSION}", f"{pi.SCANNER_TOOL}/0")
        f.write_text(text, encoding="utf-8")
        rep = pi.check_dir(self.out)
        self.assertEqual(rep["stale"], 1)
        self.assertTrue([r for r in rep["files"] if r["stale"]][0]["reason"])

    def test_hand_written_file_is_unknown_not_stale(self):
        (self.out / "chips" / "manual.yaml").write_text("id: manual\n", encoding="utf-8")
        rep = pi.check_dir(self.out)
        self.assertEqual(rep["unknown"], 1)
        self.assertEqual(rep["stale"], 0)


class DoctorTests(unittest.TestCase):
    """doctor 里那条"生成器版本"检查（P0-3 的调用点）。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="elab-packgen-"))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _pack(self, version: int) -> Path:
        pack = self.tmp / "packs" / "installed" / "tv" / "plat"
        (pack / "chips").mkdir(parents=True, exist_ok=True)
        (pack / "chips" / "x.yaml").write_text(
            f"# generated-by: {pi.SCANNER_TOOL}/{version}\nid: x\n", encoding="utf-8")
        return pack

    def test_stale_pack_is_warned(self):
        from elab.config import Config
        from elab.doctor import Report, check_pack_generation

        self._pack(pi.SCANNER_VERSION - 1)
        rep = Report()
        check_pack_generation(Config(self.tmp), rep)
        msgs = [m for _lvl, _code, m in rep.items]
        self.assertTrue(any("旧版生成器" in m for m in msgs), msgs)
        self.assertEqual(rep.errors, [])

    def test_current_pack_is_ok(self):
        from elab.config import Config
        from elab.doctor import Report, check_pack_generation

        self._pack(pi.SCANNER_VERSION)
        rep = Report()
        check_pack_generation(Config(self.tmp), rep)
        self.assertTrue(any("一致" in m for _l, _c, m in rep.items))

    def test_hand_written_pack_is_silent(self):
        """官方包是人手写的（没有 generated-by），doctor 不该说它"过期"。"""
        from elab.config import Config
        from elab.doctor import Report, check_pack_generation

        pack = self.tmp / "packs" / "installed" / "st" / "stm32"
        (pack / "chips").mkdir(parents=True)
        (pack / "chips" / "manual.yaml").write_text("id: manual\n", encoding="utf-8")
        rep = Report()
        check_pack_generation(Config(self.tmp), rep)
        self.assertEqual(rep.items, [])


if __name__ == "__main__":
    unittest.main()
