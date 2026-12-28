"""Read-only view of /proc and the disks."""

import os
import re

TICKS = os.sysconf("SC_CLK_TCK")
PAGE = os.sysconf("SC_PAGE_SIZE")
MIN_INTERVAL = 0.2  # seconds; a shorter interval gives meaningless CPU rates


def parse_stat(raw):
    """(ppid, start ticks, cpu ticks, rss bytes). The name may hold spaces and parentheses."""
    f = raw[raw.rindex(b")") + 1:].split()
    return int(f[1]), int(f[19]), int(f[11]) + int(f[12]), int(f[21]) * PAGE


class Machine:
    def __init__(self, proc_root="/proc"):
        self.root = str(proc_root)
        self.procs = {}
        self.children = {}
        self.cpu_pct = None
        self._base = None    # (uptime, cpu totals, procs) that the next rates start from
        self._rates = None   # pid -> percent of one core

    def _read(self, name):
        with open(f"{self.root}/{name}", "rb") as f:
            return f.read()

    def sample(self):
        """Read every process once; update CPU rates if enough time has passed."""
        procs, children = {}, {}
        for name in os.listdir(self.root):
            if name.isdigit():
                try:
                    stat = parse_stat(self._read(f"{name}/stat"))
                except (OSError, ValueError, IndexError):
                    continue  # it exited while we were looking
                procs[int(name)] = stat
                children.setdefault(stat[0], []).append(int(name))
        self.procs, self.children = procs, children

        uptime = float(self._read("uptime").split()[0])
        # guest time is already part of user time, so only the first eight fields count
        cpu = [int(x) for x in self._read("stat").split(b"\n", 1)[0].split()[1:9]]
        total, idle = sum(cpu), sum(cpu[3:5])
        if self._base is not None:
            old_uptime, old_total, old_idle, old_procs = self._base
            seconds = uptime - old_uptime
            if seconds < MIN_INTERVAL:
                return
            self._rates = {pid: self._rate(p, old_procs.get(pid), old_uptime, seconds)
                           for pid, p in procs.items()}
            if total > old_total:
                busy = (total - old_total) - (idle - old_idle)
                self.cpu_pct = round(min(100.0, max(0.0, 100 * busy / (total - old_total))), 1)
        self._base = (uptime, total, idle, procs)

    @staticmethod
    def _rate(new, old, old_uptime, seconds):
        if old and old[1] == new[1]:
            ticks = new[2] - old[2]
        elif new[1] / TICKS >= old_uptime - 0.05:
            ticks = new[2]  # born inside the interval
        else:
            ticks = 0
        return max(0.0, 100 * ticks / TICKS / seconds)

    def alive(self, pid, proc_start):
        """True only for the same process, not for a later one that got the same pid."""
        proc = self.procs.get(pid)
        return proc is not None and str(proc[1]) == str(proc_start)

    def tree_usage(self, pid):
        """(cpu percent of one core or None, rss bytes) of a process and its descendants."""
        cpu, rss, todo, seen = 0.0, 0, [pid], set()
        while todo:
            p = todo.pop()
            if p in seen or p not in self.procs:
                continue
            seen.add(p)
            rss += self.procs[p][3]
            cpu += (self._rates or {}).get(p, 0.0)
            todo += self.children.get(p, ())
        known = self._rates is not None and pid in self._rates
        return (round(cpu, 1) if known else None), rss

    def summary(self):
        cores = len(re.findall(rb"^cpu\d", self._read("stat"), re.M))
        load = [float(x) for x in self._read("loadavg").split()[:3]]
        info = {}
        for line in self._read("meminfo").splitlines():
            key, _, value = line.partition(b":")
            if value.split():
                info[key.decode()] = int(value.split()[0]) * 1024
        total, available = info["MemTotal"], info.get("MemAvailable", info.get("MemFree", 0))
        swap = info.get("SwapTotal", 0)
        return {
            "cpuPct": self.cpu_pct, "cores": cores, "load": load,
            "mem": {"total": total, "used": total - available, "available": available},
            "swap": {"total": swap, "used": swap - info.get("SwapFree", 0)},
            "disk": self.disks(),
        }

    def disks(self):
        """The root file system plus other local disks, one entry per device."""
        paths = ["/"]
        try:
            for line in self._read("mounts").decode("utf-8", "replace").splitlines():
                device, path, kind = line.split()[:3]
                path = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), path)
                # Only /dev: asking a dead network mount for its size can hang for ever.
                if (device.startswith("/dev/") and kind not in ("squashfs", "iso9660")
                        and not path.startswith("/boot")):
                    paths.append(path)
        except (OSError, ValueError):
            pass
        out, seen = [], set()
        for path in sorted(set(paths), key=lambda p: (len(p), p)):
            try:
                device, fs = os.stat(path).st_dev, os.statvfs(path)
            except OSError:
                continue
            if device not in seen and fs.f_blocks:
                seen.add(device)
                out.append({"path": path, "total": fs.f_blocks * fs.f_frsize,
                            "used": (fs.f_blocks - fs.f_bfree) * fs.f_frsize})
        return out
