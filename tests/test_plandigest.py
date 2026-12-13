"""计划参数摘要（``elab.plandigest``）单测：只算不拦，但口径必须诚实。

覆盖：同参数稳定；步骤顺序敏感；端口身份/镜像内容变化可检出；空白填充不改哈希；
镜像缺失不抛（记 ``missing``）；``diff`` 能报出变化字段名。
"""

from __future__ import annotations

import os
import sys
import tempfile
import types
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "services"))

from elab import plandigest  # noqa: E402


class FakeHost:
    def probe(self, name):
        return {"interface": "interface/cmsis-dap.cfg", "target": "target/stm32f1x.cfg"}


def make_plan(tmpdir, name="app", port="COM3", proj=None):
    img = os.path.join(tmpdir, "app.bin")
    with open(img, "wb") as fp:
        fp.write(b"\x01\x02\x03")
    p = types.SimpleNamespace(
        name=name,
        chip={"id": "st/stm32f103c8t6", "debug": {"device": "STM32F103C8"},
              "pack": {"name": "st/stm32", "version": "1.2.0"}},
        proj=proj if proj is not None else {"serial": {"port": port, "baud": 115200},
                                            "flash": {"finish": "reset"}},
        host=FakeHost(),
        probe="cmsis-dap",
        flash_images=[{"path": img, "format": "bin", "address": "0x08000000"}],
    )
    return p, img


class PlanDigestTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def test_stable_and_shape(self):
        plan, _ = make_plan(self.tmp)
        a = plandigest.digest(plan, ("build", "flash"))
        b = plandigest.digest(plan, ("build", "flash"))
        self.assertEqual(a["plan_digest"], b["plan_digest"])
        self.assertTrue(a["plan_digest"].startswith("sha256:"))
        self.assertEqual(len(a["hash"]), 64)
        # 字段齐了：目标 / 链路 / 动作 / 镜像
        self.assertEqual(a["fields"]["chip"], "st/stm32f103c8t6")
        self.assertEqual(a["fields"]["probe"], "cmsis-dap/interface/cmsis-dap.cfg")
        self.assertEqual(a["fields"]["steps"], "build,flash")
        self.assertIn("app.bin|bin|0x08000000|3|", a["fields"]["images"])

    def test_steps_order_matters(self):
        plan, _ = make_plan(self.tmp)
        a = plandigest.digest(plan, ("build", "flash"))
        b = plandigest.digest(plan, ("flash", "build"))
        self.assertNotEqual(a["plan_digest"], b["plan_digest"])
        self.assertIn("steps", plandigest.diff(a, b))

    def test_port_change_detected(self):
        p1, _ = make_plan(self.tmp, port="COM3")
        p2, _ = make_plan(self.tmp, port="COM7")
        a = plandigest.digest(p1, ("flash",))
        b = plandigest.digest(p2, ("flash",))
        self.assertNotEqual(a["plan_digest"], b["plan_digest"])
        self.assertIn("port", plandigest.diff(a, b))

    def test_image_content_change_detected(self):
        plan, img = make_plan(self.tmp)
        a = plandigest.digest(plan, ("flash",))
        with open(img, "wb") as fp:
            fp.write(b"\xff\xfe\xfd")
        b = plandigest.digest(plan, ("flash",))
        self.assertNotEqual(a["plan_digest"], b["plan_digest"])
        self.assertIn("images", plandigest.diff(a, b))

    def test_missing_image_is_not_fatal(self):
        plan, img = make_plan(self.tmp)
        os.remove(img)
        d = plandigest.digest(plan, ("flash",))
        self.assertIn("missing", d["fields"]["images"])
        self.assertIn("|0|", d["fields"]["images"])

    def test_blank_padding_does_not_change_hash(self):
        p1, _ = make_plan(self.tmp, proj={"serial": {"port": "COM3", "baud": 115200}})
        p2, _ = make_plan(self.tmp, proj={"serial": {"port": "COM3", "baud": 115200},
                                          "flash": {}})
        a = plandigest.digest(p1, ("flash",))
        b = plandigest.digest(p2, ("flash",))
        # finish 都是空 → 不进 lines → 哈希一致
        self.assertEqual(a["plan_digest"], b["plan_digest"])

    def test_no_port_means_empty_identity_no_throw(self):
        plan, _ = make_plan(self.tmp, port="")
        d = plandigest.digest(plan, ("flash",))
        self.assertEqual(d["fields"]["port_id"], "")
        self.assertNotIn("port=", "\n".join(d["lines"]))


if __name__ == "__main__":
    unittest.main()
