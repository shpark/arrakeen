import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from arrakeen_app.machine import PAGE, TICKS, Machine, parse_stat


class FakeProc:
    """A synthetic /proc folder."""

    def __init__(self, root):
        self.root = Path(root)
        self.system(uptime=1000, busy=0, idle=0)
        (self.root / "loadavg").write_text("0.50 1.25 2.00 1/300 4242\n")
        (self.root / "meminfo").write_text(
            "MemTotal: 1000 kB\nMemFree: 100 kB\nMemAvailable: 400 kB\n"
            "SwapTotal: 50 kB\nSwapFree: 20 kB\n")
        (self.root / "mounts").write_text("/dev/fake / ext4 rw 0 0\nnfs:/x /never nfs rw 0 0\n")

    def system(self, uptime, busy, idle):
        (self.root / "uptime").write_text(f"{uptime:.2f} 0.00\n")
        # The last two numbers are guest time, already part of the first two.
        (self.root / "stat").write_text(
            f"cpu  {busy} 0 0 {idle} 0 0 0 0 {busy} 0\ncpu0 0 0 0 0\ncpu1 0 0 0 0\nintr 1\n")

    def process(self, pid, ppid=1, start=500, ticks=0, pages=10, name="tool"):
        rest = ["S", ppid] + [0] * 9 + [ticks, 0] + [0] * 6 + [start, 0, pages] + [0] * 5
        folder = self.root / str(pid)
        folder.mkdir(exist_ok=True)
        (folder / "stat").write_text(f"{pid} ({name}) {' '.join(map(str, rest))}\n")

    def remove(self, pid):
        (self.root / str(pid) / "stat").unlink()
        (self.root / str(pid)).rmdir()


class MachineTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.proc = FakeProc(folder.name)
        self.machine = Machine(folder.name)

    def test_process_name_with_parentheses(self):
        self.proc.process(7, ppid=3, start=77, ticks=5, pages=2, name="a) R 9 (b c")
        raw = (self.proc.root / "7" / "stat").read_bytes()
        self.assertEqual(parse_stat(raw), (3, 77, 5, 2 * PAGE))

    def test_real_proc_agrees_with_the_system(self):
        with open("/proc/self/stat", "rb") as f:
            self.assertEqual(parse_stat(f.read())[0], os.getppid())

    def test_pid_reuse(self):
        self.proc.process(7, start=500)
        self.machine.sample()
        self.assertTrue(self.machine.alive(7, "500"))
        self.assertFalse(self.machine.alive(8, "500"))
        self.proc.process(7, start=900)
        self.machine.sample()
        self.assertFalse(self.machine.alive(7, "500"))

    def test_tree_usage(self):
        self.proc.process(10, ticks=100, pages=10)
        self.proc.process(11, ppid=10, ticks=100, pages=5)
        self.proc.process(12, ppid=11, ticks=100, pages=1)
        self.proc.process(20, ticks=100, pages=99)
        self.machine.sample()
        self.assertEqual(self.machine.tree_usage(10), (None, 16 * PAGE))
        self.assertIsNone(self.machine.cpu_pct)

        self.proc.system(uptime=1002, busy=30, idle=70)
        self.proc.process(10, ticks=100 + TICKS, pages=10)         # 50 %
        self.proc.process(11, ppid=10, ticks=100 + 2 * TICKS)      # 100 %
        self.proc.remove(12)
        self.proc.process(13, ppid=11, start=1001 * TICKS, ticks=TICKS)  # new: 50 %
        self.proc.process(20, ticks=100 + 2 * TICKS)
        self.machine.sample()
        self.assertEqual(self.machine.tree_usage(10), (200.0, 30 * PAGE))
        self.assertEqual(self.machine.cpu_pct, 30.0)

    def test_too_short_interval_keeps_the_old_rate(self):
        self.proc.process(10)
        self.machine.sample()
        self.proc.system(uptime=1001, busy=50, idle=50)
        self.proc.process(10, ticks=TICKS)
        self.machine.sample()
        self.proc.system(uptime=1001.05, busy=100, idle=50)
        self.proc.process(10, ticks=2 * TICKS)
        self.machine.sample()
        self.assertEqual(self.machine.tree_usage(10)[0], 100.0)
        self.assertEqual(self.machine.cpu_pct, 50.0)

    def test_reused_pid_does_not_inherit_ticks(self):
        self.proc.process(10, start=500, ticks=9000)
        self.machine.sample()
        self.proc.system(uptime=1001, busy=1, idle=1)
        self.proc.process(10, start=1000 * TICKS + 1, ticks=0)
        self.machine.sample()
        self.assertEqual(self.machine.tree_usage(10)[0], 0.0)

    def test_summary(self):
        self.machine.sample()
        result = self.machine.summary()
        self.assertEqual(result["cores"], 2)
        self.assertEqual(result["load"], [0.5, 1.25, 2.0])
        self.assertEqual(result["mem"], {"total": 1024000, "used": 614400, "available": 409600})
        self.assertEqual(result["swap"], {"total": 51200, "used": 30720})
        self.assertEqual([d["path"] for d in result["disk"]], ["/"])
        self.assertGreater(result["disk"][0]["total"], 0)

    def test_network_mounts_are_never_asked(self):
        folder = str(self.proc.root)
        (self.proc.root / "mounts").write_text(f"/dev/fake / ext4 rw 0 0\nnfs:/x {folder} nfs rw 0 0\n")
        with mock.patch("os.statvfs", side_effect=os.statvfs) as asked:
            self.machine.sample()
            self.machine.summary()
        self.assertEqual([call.args[0] for call in asked.call_args_list], ["/"])


if __name__ == "__main__":
    unittest.main()
