"""What the readers of all programs share."""

import os
import re
import stat
from datetime import datetime
from functools import lru_cache

from .mask import mask
from .tail import Tail

MINUTE = 60_000
HOUR = 60 * MINUTE
DAY = 24 * HOUR
LONG_TOOL = 30_000
AGENT_GAP = 15 * 60_000  # a silent subagent may still run a tool, which takes 10 minutes at most by default
MAX_JSON = 32 << 20


# ---------- values ----------

def clean(text, limit=None):
    """Mask first, then cut: a secret cut in half would no longer be recognised."""
    if not isinstance(text, str) or not text.strip():
        return None
    text = mask(text.encode("utf-8", "replace").decode()).strip()
    if limit and len(text) > limit:
        text = text[:limit - 1] + "…"
    return text


def number(value):
    """A count, id or time as int. Rejects NaN, infinity and what JavaScript cannot hold."""
    ok = isinstance(value, (int, float)) and not isinstance(value, bool)
    return int(value) if ok and 0 <= value <= 2 ** 53 else None


def millis(value):
    try:
        return int(datetime.fromisoformat(value).timestamp() * 1000)
    except (TypeError, ValueError, OverflowError):
        return None


def as_dict(value):
    return value if isinstance(value, dict) else {}


def as_list(value):
    return value if isinstance(value, list) else []


def safe_name(value):
    """Ids from files become parts of paths, so allow nothing that could leave the folder."""
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) else None


def shown_id(value):
    """An id that is safe to print: it must not itself look like a secret."""
    return value if safe_name(value) and _unmasked(value) else None


@lru_cache(maxsize=10_000)  # file names are checked again on every refresh
def _unmasked(value):
    return mask(value) == value


def unescape(text):
    """What the inside of a JSON or JavaScript string stands for, also when the string was cut."""
    text = re.sub(r"\\(?:u([0-9a-fA-F]{4})|x([0-9a-fA-F]{2})|(.))", lambda m:
                  chr(int(m[1] or m[2], 16)) if m[1] or m[2] else
                  {"n": "\n", "r": "\r", "t": "\t", "\n": ""}.get(m[3], m[3]), text, flags=re.S)
    return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")  # joins pairs


def version_key(version):
    return [int(n) for n in re.findall(r"\d+", version)]


def merge_spans(spans):
    """Sorted [start, end] pairs, with the ones that touch or overlap joined."""
    merged = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


# ---------- files ----------

def scan(folder, warn):
    """The entries of a folder. A missing one is normal and has none."""
    try:
        with os.scandir(folder) as entries:
            return list(entries)
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError as error:
        warn("a folder could not be read", error)
        return []


def mtime(entry):
    """When a regular file last changed, epoch ms. None for anything else."""
    try:
        st = entry.stat()
    except OSError:
        return None
    return st.st_mtime * 1000 if stat.S_ISREG(st.st_mode) else None


class LogFile:
    """A followed file. `clear` forgets everything learned from it."""
    wanted = None

    def __init__(self, path):
        self.tail = Tail(path, self.wanted)
        self.clear()

    def clear(self):
        self.bad_rows = 0

    def read(self):
        try:
            self.tail.read(self._row, self.clear)
        finally:
            self.finish()

    def _row(self, row):
        try:
            self.on_row(row)
        except Exception:  # an unexpected shape must cost one row, not the whole file
            self.bad_rows += 1

    def finish(self):
        pass
