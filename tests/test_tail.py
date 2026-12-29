import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from arrakeen_app import tail as tail_module
from arrakeen_app.tail import Tail


def line(**row):
    return json.dumps(row, separators=(",", ":")).encode() + b"\n"


class TailTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "log.jsonl"
        self.rows = []
        self.restarts = 0

    def append(self, data):
        with open(self.path, "ab") as f:
            f.write(data)

    def read(self, tail):
        def restart():
            self.restarts += 1
            self.rows.clear()
        self.rows.clear()
        changed = tail.read(self.rows.append, restart)
        return changed, [r.get("n") for r in self.rows]

    def test_old_bytes_are_not_read_again(self):
        first = line(n=1) + line(n=2)
        self.append(first)
        tail = Tail(self.path)
        self.assertEqual(self.read(tail), (True, [1, 2]))
        # Spoil everything already read, in place. Reading it again would count corrupt lines.
        with open(self.path, "r+b") as f:
            f.write(b"#" * (len(first) - 1))
        self.append(line(n=3))
        self.assertEqual(self.read(tail), (True, [3]))
        self.assertEqual((tail.corrupt, self.restarts), (0, 0))

    def test_unchanged_file_is_not_opened(self):
        self.append(line(n=1))
        tail = Tail(self.path)
        self.read(tail)
        with mock.patch("builtins.open", side_effect=AssertionError("opened")):
            self.assertEqual(self.read(tail), (False, []))

    def test_half_written_line_is_held_back(self):
        whole = line(n=2, text="é" * 100)
        self.append(line(n=1) + whole[:50])
        tail = Tail(self.path)
        self.assertEqual(self.read(tail), (True, [1]))
        self.append(whole[50:101])
        self.assertEqual(self.read(tail), (True, []))
        self.append(whole[101:-1])
        self.assertEqual(self.read(tail), (True, []))
        self.append(b"\n")
        self.assertEqual(self.read(tail), (True, [2]))
        self.assertEqual(self.rows[0]["text"], "é" * 100)
        self.assertEqual(tail.corrupt, 0)

    def test_corrupt_lines_are_counted(self):
        self.append(b"{broken\n" + line(n=1) + b"\n[1,2]\n\xff\xfe{\n" + b"[" * 200_000 + b"\n"
                    + line(n=2))
        tail = Tail(self.path)
        self.assertEqual(self.read(tail), (True, [1, 2]))
        self.assertEqual(tail.corrupt, 4)

    def test_replaced_file(self):
        self.append(line(n=1))
        tail = Tail(self.path)
        self.read(tail)
        other = self.path.with_suffix(".new")
        other.write_bytes(line(n=7) + line(n=8))
        os.replace(other, self.path)
        self.assertEqual(self.read(tail), (True, [7, 8]))
        self.assertEqual(self.restarts, 1)

    def test_truncated_file(self):
        self.append(line(n=1) + line(n=2) + b'{"half')
        tail = Tail(self.path)
        self.read(tail)
        self.path.write_bytes(line(n=9))
        self.assertEqual(self.read(tail), (True, [9]))
        self.assertEqual((self.restarts, tail.corrupt), (1, 0))

    def test_missing_file(self):
        with self.assertRaises(FileNotFoundError):
            self.read(Tail(self.path))

    def test_a_pipe_is_not_opened(self):
        os.mkfifo(self.path)
        with self.assertRaises(OSError):  # it would hang
            self.read(Tail(self.path))

    def test_unwanted_types_are_not_parsed(self):
        self.append(b'{"type":"big",not json at all' + b"x" * 200 + b"\n"
                    + line(type="small", n=1) + line(other=1, type="big", n=2) + b'{"type":"big"}\n')
        tail = Tail(self.path, wanted=("small",))
        # Type is not the first key in the second one, so that is left to the callback.
        self.assertEqual(self.read(tail), (True, [1, 2]))
        self.assertEqual(tail.corrupt, 0)

    def test_small_chunks_and_long_lines(self):
        self.append(line(type="big", x="y" * 5000) + line(type="small", n=1)
                    + line(type="small", n=2, x="y" * 3000) + line(type="small", n=3))
        with mock.patch.multiple(tail_module, CHUNK=7, MAX_LINE=1000):
            tail = Tail(self.path, wanted=("small",))
            self.assertEqual(self.read(tail), (True, [1, 3]))
        self.assertEqual(tail.corrupt, 1)


if __name__ == "__main__":
    unittest.main()
