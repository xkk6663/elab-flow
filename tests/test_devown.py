"""外部进程占用检测的守卫用例。

三条不能退让的口径：

1. **不拦自己**：openocd 是我们 spawn 的，父进程 == 本进程 → 必须放行。
   这条错了会变成"一烧录就报自己被占用"，是最丢人的回归。
2. **读不到就说不知道**：进程表拿不到 → ``unknown``，绝不折叠成 ``free``。
3. **名单是主机事实**：默认名单只放真正会独占硬件的程序，编辑器不进来（误报更烦人）。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "services")):
    if p not in sys.path:
        sys.path.insert(0, p)

from elab import devown as dv            # noqa: E402

ME = os.getpid()


class HolderFiltering(unittest.TestCase):
    def test_own_child_is_not_external(self):
        procs = [dv.Proc(pid=ME, ppid=1, name="python.exe"),
                 dv.Proc(pid=4321, ppid=ME, name="openocd.exe")]     # 我们的子进程
        self.assertEqual(dv.holders(procs=procs), [])

    def test_other_process_is_reported(self):
        procs = [dv.Proc(pid=999, ppid=1, name="openocd.exe")]
        got = dv.holders(procs=procs)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0].pid, 999)
        self.assertIn("999", got[0].describe())

    def test_wildcard_and_exe_suffix(self):
        procs = [dv.Proc(pid=1, ppid=2, name="JLinkGDBServerCL.exe"),
                 dv.Proc(pid=2, ppid=2, name="notepad.exe")]
        got = dv.holders(procs=procs)
        self.assertEqual([h.pid for h in got], [1], "通配 + .exe 后缀都要匹配且只匹配该条")

    def test_case_insensitive(self):
        got = dv.holders(procs=[dv.Proc(pid=7, ppid=2, name="OpenOCD.EXE")])
        self.assertEqual(len(got), 1)

    def test_sorted_by_pid(self):
        procs = [dv.Proc(pid=30, ppid=2, name="putty.exe"),
                 dv.Proc(pid=10, ppid=2, name="putty.exe")]
        self.assertEqual([h.pid for h in dv.holders(procs=procs)], [10, 30])


class CheckVerdict(unittest.TestCase):
    def test_free(self):
        res = dv.check(procs=[])
        self.assertEqual(res["state"], "free")
        self.assertEqual(res["reasons"], [])

    def test_busy_has_pid_in_reason(self):
        res = dv.check(procs=[dv.Proc(pid=4242, ppid=1, name="pyocd.exe")])
        self.assertEqual(res["state"], "busy")
        self.assertEqual(res["code"], "device-busy")
        self.assertIn("4242", res["reasons"][0])

    def test_unavailable_is_unknown_not_free(self):
        orig = dv.list_processes

        def boom(**_kw):
            raise dv.Unavailable("读不到进程表")

        dv.list_processes = boom
        try:
            res = dv.check()
        finally:
            dv.list_processes = orig
        self.assertEqual(res["state"], "unknown")
        self.assertEqual(res["code"], "device-owner-unknown")
        self.assertNotEqual(res["state"], "free", "不知道 ≠ 空闲")


class HostNames(unittest.TestCase):
    def test_default_when_absent(self):
        class H:
            data = {}
        self.assertEqual(dv.names_from_host(H()), dv.DEFAULT_HOLDERS)

    def test_override_from_host_yaml(self):
        class H:
            data = {"external_holders": ["Keil", "JLink*"]}
        self.assertEqual(dv.names_from_host(H()), ("Keil", "JLink*"))

    def test_single_string_tolerated(self):
        class H:
            data = {"external_holders": "Keil"}
        self.assertEqual(dv.names_from_host(H()), ("Keil",))


@unittest.skipUnless(sys.platform.startswith("win"), "用改名进程做集成验证，仅 Windows")
class RealProcessTable(unittest.TestCase):
    """用「把 ping.exe 改名成 openocd.exe」冒充外部占用者（照 lynx-imager 的测试手法）。

    这条用例同时验证两件事：真实进程表读得到、**自己的子进程不被误报**。
    """

    def test_real_table_and_child_exclusion(self):
        src = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "ping.exe"
        if not src.exists():
            self.skipTest("找不到 ping.exe")
        tmp = Path(tempfile.mkdtemp(prefix="elab-devown-"))
        fake = tmp / "openocd.exe"
        proc = None
        try:
            shutil.copy2(src, fake)
            proc = subprocess.Popen([str(fake), "-n", "6", "127.0.0.1"],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(1.0)
            dv.clear_cache()
            got = dv.holders(procs=dv.list_processes())
            self.assertNotIn(proc.pid, [h.pid for h in got],
                             "自己 spawn 的同名进程绝不能被当成外部占用")
        finally:
            if proc and proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
