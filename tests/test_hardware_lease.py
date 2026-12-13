"""硬件租约台账的守卫用例（离线，纯内存）。

这个文件盯的是三条**容易被"顺手改简单"**的语义：

1. **key 作用域**：两个 COM 口本来就不该互相挡（不同 key 可并发）；
   但全局操作（装驱动 / 环境自检）必须与一切互斥。
2. **RAII**：异常路径必须释放 —— 否则一次崩溃就让之后所有烧录都被拒。
3. **理由**：拒绝时给的是**人可读的一行行话**，不是错误码孤零零一个数字。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "services")):
    if p not in sys.path:
        sys.path.insert(0, p)

from elab import hardware_lease as hl          # noqa: E402


class LeaseBasics(unittest.TestCase):
    def setUp(self):
        self.reg = hl.Registry()

    def test_same_key_conflicts(self):
        with self.reg.acquire("agent", "串口监视", key=hl.serial_key("COM10")):
            with self.assertRaises(hl.Busy) as ctx:
                self.reg.acquire("human", "烧录", key=hl.serial_key("COM10"))
            self.assertEqual(ctx.exception.code, "hardware-busy")
            self.assertTrue(any("串口监视" in r for r in ctx.exception.reasons))

    def test_different_keys_run_together(self):
        a = self.reg.acquire("agent", "串口监视", key=hl.serial_key("COM10"))
        b = self.reg.acquire("agent", "串口监视", key=hl.serial_key("COM11"))
        self.assertTrue(self.reg.is_free(hl.serial_key("COM12")))
        self.assertFalse(self.reg.is_free(hl.serial_key("COM10")))
        a.release()
        b.release()
        self.assertTrue(self.reg.is_free(hl.serial_key("COM10")))

    def test_global_conflicts_with_everything(self):
        with self.reg.acquire("human", "安装驱动", key=hl.GLOBAL_KEY):
            with self.assertRaises(hl.Busy):
                self.reg.acquire("agent", "烧录", key=hl.serial_key("COM10"))
        with self.reg.acquire("agent", "烧录", key=hl.serial_key("COM10")):
            with self.assertRaises(hl.Busy) as ctx:
                self.reg.acquire("human", "安装驱动", key=hl.GLOBAL_KEY)
            self.assertEqual(ctx.exception.key, hl.GLOBAL_KEY)

    def test_probe_key_is_separate_from_serial(self):
        with self.reg.acquire("agent", "调试会话", key=hl.probe_key("stlink", "stm32f1.cfg")):
            with self.assertRaises(hl.Busy):
                self.reg.acquire("agent", "烧录", key=hl.probe_key("stlink", "stm32f1.cfg"))
            # 串口与探针是两种资源：同一块板子上可以监控串口的同时开着调试会话
            self.assertTrue(self.reg.is_free(hl.serial_key("COM10")))


class LeaseLifetime(unittest.TestCase):
    def setUp(self):
        self.reg = hl.Registry()

    def test_release_on_exception(self):
        with self.assertRaises(RuntimeError):
            with self.reg.acquire("agent", "烧录", key="serial:COM10"):
                raise RuntimeError("boom")
        self.assertTrue(self.reg.is_free("serial:COM10"), "异常退出必须释放租约")

    def test_release_is_idempotent(self):
        lease = self.reg.acquire("agent", "烧录", key="serial:COM10")
        lease.release()
        lease.release()
        self.assertTrue(self.reg.is_free("serial:COM10"))

    def test_ttl_expiry_frees_slot(self):
        import time
        self.reg.acquire("agent", "会话", key="serial:COM10", ttl_s=0.2)
        self.assertTrue(self.reg.snapshot()["busy"])
        time.sleep(0.3)
        self.assertTrue(self.reg.is_free("serial:COM10"))
        # TTL 到期的条目下次取快照时就该被清掉
        self.assertEqual(self.reg.snapshot()["activities"], [])

    def test_renew_extends(self):
        lease = self.reg.acquire("agent", "长烧录", key="serial:COM10", ttl_s=0.5)
        lease.renew(30)
        self.assertFalse(lease._act.expired())      # noqa: SLF001 —— 直接验内部时钟
        self.assertFalse(self.reg.is_free("serial:COM10"))


class SnapshotShape(unittest.TestCase):
    def setUp(self):
        self.reg = hl.Registry()

    def test_snapshot_fields_and_reason_text(self):
        with self.reg.acquire("agent", "串口监视", scope="TEST", key=hl.serial_key("COM10")):
            snap = self.reg.snapshot()
        self.assertTrue(snap["busy"])
        self.assertEqual(len(snap["activities"]), 1)
        act = snap["activities"][0]
        for key in ("id", "owner", "operation", "scope", "key", "since", "age_s", "text"):
            self.assertIn(key, act)
        self.assertIn("agent", act["text"])
        self.assertIn("TEST", act["text"])
        self.assertIn("COM10", act["text"])
        self.assertEqual(snap["reasons"], [act["text"]])

    def test_busy_as_dict(self):
        with self.reg.acquire("agent", "烧录", key="serial:COM10"):
            try:
                self.reg.acquire("human", "监视", key="serial:COM10")
            except hl.Busy as busy:
                d = busy.as_dict()
        self.assertEqual(d["code"], "hardware-busy")
        self.assertFalse(d["ok"])
        self.assertEqual(len(d["reasons"]), 1)


class KeyHelpers(unittest.TestCase):
    def test_serial_key_prefers_identity(self):
        plain = hl.serial_key("COM10")
        rich = hl.serial_key("COM10", 0x2E88, 0x0003, "ABC123")
        self.assertEqual(plain, "serial:COM10")
        self.assertIn("2e88:0003", rich)
        self.assertIn("ABC123", rich)
        self.assertNotEqual(plain, rich, "带身份的 key 才算物理身份")

    def test_describe_key(self):
        self.assertEqual(hl.describe_key(None), "全部硬件")
        self.assertEqual(hl.describe_key("serial:COM10"), "串口 COM10")
        self.assertTrue(hl.describe_key("probe:stlink").startswith("探针"))


if __name__ == "__main__":
    unittest.main()
