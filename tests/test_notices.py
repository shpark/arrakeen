import contextlib
import json
import os
import random
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from arrakeen_app import notices
from arrakeen_app.notices import DAY, NoticeError, Store

HOUR = 3600 * 1000
SECRET = "gh" + "p_" + "a1B2c3D4" * 5  # assembled here, not a real one


class StoreCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        self.now = 1_800_000_000_000
        self.reports = []
        self.store = Store(self.dir, self.reports.append, lambda: self.now, lock_timeout=0.2)
        self.file = self.dir / "notices.json"

    def post(self, title="Read the report", kind="read", **options):
        return self.store.post(kind, title, **options)

    def refused(self, reason, call, *arguments, **options):
        before = self.file.read_bytes() if self.file.exists() else None
        with self.assertRaises(NoticeError) as caught:
            call(*arguments, **options)
        self.assertEqual(caught.exception.reason, reason)
        self.assertNotIn("\n", str(caught.exception))
        self.assertEqual(self.file.read_bytes() if self.file.exists() else None, before)
        return str(caught.exception)

    def temporary_files(self):
        return list(self.dir.glob(".notices-*"))


class PostTest(StoreCase):
    def test_shape_and_mode(self):
        old = os.umask(0)
        self.addCleanup(os.umask, old)
        notice = self.post(body="a\nb", key="report", priority="low", source="demo",
                           links=["https://example.com/a?b=1#c"])
        self.assertEqual(notice, {
            "key": "report", "kind": "read", "title": "Read the report", "body": "a\nb",
            "priority": "low", "links": ["https://example.com/a?b=1#c"], "source": "demo",
            "createdAt": self.now, "updatedAt": self.now, "count": 1, "status": "open",
            "doneAt": None, "snoozedUntil": None})
        self.assertEqual(self.store.snapshot(), {"v": 1, "notices": [notice], "problem": None})
        for name in ("notices.json", "notices.lock"):
            self.assertEqual(stat.S_IMODE((self.dir / name).stat().st_mode), 0o600)
        self.assertEqual(self.temporary_files(), [])

    def test_same_key_updates(self):
        first = self.post(key="k")
        self.now += HOUR
        same = self.post(key="k", source="another session")
        self.assertEqual((same["count"], same["updatedAt"]), (2, first["updatedAt"]))
        self.assertEqual(same["source"], "another session")
        changed = self.post("New title", key="k", kind="todo")
        self.assertEqual((changed["count"], changed["updatedAt"], changed["createdAt"]),
                         (3, self.now, first["createdAt"]))
        self.assertEqual(self.store.read(), [changed])

    def test_derived_key(self):
        key = self.post("Read  the Report.")["key"]
        self.assertEqual(self.post("read the report")["key"], key)
        self.assertRegex(key, "^read-read-the-report-[0-9a-f]{12}$")
        self.assertNotEqual(self.post("read the report", kind="todo")["key"], key)
        self.assertNotEqual(self.post("보고서 읽기")["key"], self.post("메일 읽기")["key"])
        self.assertEqual(self.post("again", key=key)["key"], key)

    def test_done_notice_reopens_only_when_changed(self):
        self.post(key="k", body="one")
        self.store.act("k", "done")
        same = self.post(key="k", body="one", source="other")
        self.assertEqual((same["status"], same["count"]), ("done", 2))
        for change in ({"body": "two"}, {"body": "two", "priority": "high"},
                       {"body": "two", "links": ["https://example.com"]}):
            self.now += 1
            changed = self.post(key="k", **change)
            self.assertEqual((changed["status"], changed["doneAt"], changed["updatedAt"]),
                             ("open", None, self.now))
            self.store.act("k", "done")

    def test_snoozed_notice(self):
        self.post(key="k")
        until = self.now + HOUR
        self.store.act("k", "snooze", until)
        self.assertEqual(self.post(key="k")["snoozedUntil"], until)
        self.assertEqual(self.post(key="k", body="new")["snoozedUntil"], until)
        self.assertIsNone(self.post(key="k", body="new", priority="high")["snoozedUntil"])
        self.store.act("k", "snooze", until)  # already high: no rise
        self.assertEqual(self.post(key="k", body="x", priority="high")["snoozedUntil"], until)

    def test_text_is_masked_and_cleaned(self):
        # The control character would hide the secret from the mask.
        notice = self.post(f"Rotate {SECRET}\nnow\x07\u202e", body=f"a\r\n\x1b{SECRET[:9]}\0"
                           f"{SECRET[9:]}\tb\ud800\u2028c", source=f"s {SECRET}", key="k")
        self.assertEqual(notice["title"], "Rotate [masked] now")
        self.assertEqual(notice["body"], "a\n[masked]\tb\nc")
        self.assertEqual(notice["source"], "s [masked]")
        self.assertNotIn(SECRET.encode(), self.file.read_bytes())
        self.refused("refused", self.post, key=SECRET)
        message = self.refused("refused", self.post, links=[f"https://example.com/?key={SECRET}"])
        self.assertNotIn(SECRET, message)

    def test_limits(self):
        self.post("t" * 200, body="b" * 4000, source="s" * 100, key="k" * 100,
                  links=[f"https://example.com/{i}" for i in range(5)])
        for options in ({"title": "t" * 201}, {"title": " \n\x07 "}, {"body": "b" * 4001},
                        {"source": "s" * 101}, {"key": "k" * 101}, {"key": ""}, {"key": "a b"},
                        {"key": "-a"}, {"key": "a\n"}, {"kind": "x"}, {"priority": "urgent"},
                        {"links": [f"https://example.com/{i}" for i in range(6)]}):
            with self.subTest(options=options):
                self.refused("refused", self.post, **options)

    def test_links(self):
        for link in ("http://example.com", "javascript:alert(1)", "file:///etc/hosts", "", "//x",
                     " https://example.com"):
            with self.subTest(link=link):
                self.assertIn("Only https", self.refused("refused", self.post, links=[link]))
        for link in ("https://", "https://user:pw@example.com", "https://a.example\\@b.example",
                     "https://example.com/a b", "https://example.com/\n", "https://[::1]/",
                     "https://example.com/" + "x" * 2000, "https://example.com/\u202ex"):
            with self.subTest(link=link):
                self.assertIn("plain https", self.refused("refused", self.post, links=[link]))
        self.assertIn("port", self.refused("refused", self.post, links=["https://example.com:99999/"]))
        # A secret in an address that is itself a part of the link.
        inner = quote(f"https://example.com/?{'pass' + 'word'}=short-one", safe="")
        for link in (f"https://example.com/?next={inner}",
                     "https://example.com/" + "".join(f"%{ord(c):02x}" for c in SECRET)):
            with self.subTest(link=link):
                self.assertIn("secret", self.refused("refused", self.post, links=[link]))
        link = "HTTPS://example.com:8443/a@b?q=100%25%20done"
        self.assertEqual(self.post(links=[link, link])["links"], [link])

    def test_old_done_notices_go(self):
        self.post(key="open")
        self.post(key="done")
        self.store.act("done", "done")
        self.now += 30 * DAY - 1
        self.assertEqual(len(self.store.read()), 2)
        self.now += 1
        self.assertEqual([n["key"] for n in self.store.read()], ["open"])
        self.post(key="new")
        self.assertEqual([n["key"] for n in json.loads(self.file.read_bytes())["notices"]],
                         ["open", "new"])

    def test_full(self):
        with mock.patch.object(notices, "MAX_NOTICES", 3):
            for key in "abc":
                self.post(key=key)
            self.assertIn("open notices", self.refused("unavailable", self.post, key="d"))
            self.assertEqual(self.post(key="a")["count"], 2)  # updating still works
            for key in "ba":
                self.now += 1
                self.store.act(key, "done")
            self.post(key="d")
            self.assertEqual([n["key"] for n in self.store.read()], ["a", "c", "d"])
        self.assertEqual(notices.MAX_NOTICES, 1000)


class ActionTest(StoreCase):
    def test_every_action_and_its_undo(self):
        original = self.post(key="k")
        until = self.now + HOUR

        def step(action, until=None):
            before = self.store.read()[0]
            self.now += 1
            after, token = self.store.act("k", action, until)
            self.assertNotEqual(after, before)
            undone, none = self.store.act("k", "undo", undo_token=token)
            self.assertEqual((undone, none), (before, None))
            self.refused("conflict", self.store.act, "k", "undo", undo_token=token)  # only once
            return self.store.act("k", action, until)[0]

        self.assertEqual(step("snooze", until)["snoozedUntil"], until)
        self.assertIsNone(step("unsnooze")["snoozedUntil"])
        step("snooze", until)
        done = step("done")  # its undo brought the snooze back
        self.assertEqual((done["status"], done["doneAt"], done["snoozedUntil"]),
                         ("done", self.now, None))
        self.assertEqual(step("reopen"), original)

    def test_nothing_to_do(self):
        original = self.post(key="k")
        for action in ("reopen", "unsnooze"):
            self.assertEqual(self.store.act("k", action), (original, None))
        done, token = self.store.act("k", "done")
        self.now += 1
        self.assertEqual(self.store.act("k", "done"), (done, None))
        self.assertEqual(self.store.act("k", "undo", undo_token=token)[0], original)

    def test_undo_after_a_change(self):
        self.post(key="k")
        for change in (lambda: self.post(key="k", body="new"), lambda: self.post(key="k", body="new"),
                       lambda: self.store.act("k", "reopen")):
            token = self.store.act("k", "done")[1]
            change()
            self.assertIn("changed since",
                          self.refused("conflict", self.store.act, "k", "undo", undo_token=token))
        self.refused("conflict", self.store.act, "k", "undo")

    def test_refusals(self):
        self.post(key="k")
        self.refused("unknown", self.store.act, "x", "done")
        self.refused("refused", self.store.act, "k", "delete")
        for until in (None, "1", True, self.now, self.now - 1, self.now + 1.5, float("nan"),
                      self.now + 367 * DAY):
            with self.subTest(until=until):
                self.refused("refused", self.store.act, "k", "snooze", until)
        self.store.act("k", "done")
        for action in ("snooze", "unsnooze"):
            self.refused("conflict", self.store.act, "k", action, self.now + HOUR)


class FileTest(StoreCase):
    def test_damaged_file_is_kept(self):
        good = self.post(key="k")
        entry = json.loads(self.file.read_bytes())["notices"][0]
        damaged = [b"", b"{", b"\xff\xfe", b"[" * 100_000, b"[]", b'{"v":1}', b'{"v":1,"notices":[1]}',
                   *(json.dumps({"v": 1, "notices": [{**entry, **change}]}).encode()
                     for change in ({"links": ["javascript:x"]}, {"status": "x"}, {"title": None}, {"title": "\ud800"},
                                    {"status": "done"}, {"count": "1"}, {"undo": {}}))]
        for number, content in enumerate(damaged):
            with self.subTest(content=content[:80]):
                self.file.write_bytes(content)
                self.assertIn("damaged", self.store.snapshot()["problem"])
                self.assertEqual(self.file.read_bytes(), content)  # reading changes nothing
                self.assertEqual(self.post(key="k"), good)
                kept = sorted(self.dir.glob("notices.damaged-*"))
                self.assertEqual(len(kept), number + 1)
                self.assertEqual(kept[-1].read_bytes(), content)
                self.assertIn(kept[-1].name, self.reports[-1])
                self.assertIn(kept[-1].name, self.store.snapshot()["problem"])

    def test_unusable_file(self):
        self.file.mkdir()
        self.refused_without_file(self.store.read)
        self.refused_without_file(self.post)
        self.file.rmdir()
        os.mkfifo(self.file)
        self.refused_without_file(self.store.read)
        self.file.unlink()
        self.file.symlink_to(self.dir / "elsewhere")
        self.refused_without_file(self.post)

    def refused_without_file(self, call):
        with self.assertRaises(NoticeError) as caught:
            call()
        self.assertEqual(caught.exception.reason, "unavailable")
        self.assertTrue(self.store.snapshot()["problem"])

    def test_disk_full_changes_nothing(self):
        self.post(key="k")
        with mock.patch("os.fsync", side_effect=OSError(28, "No space left on device")):
            self.assertIn("No space left", self.refused("unavailable", self.post, key="new"))
        self.assertEqual(self.temporary_files(), [])

    def test_lock_wait_is_bounded(self):
        with self.store._locked():
            start = time.monotonic()
            self.assertIn("locked", self.refused("unavailable", self.post))
            self.assertLess(time.monotonic() - start, 1)
            self.assertEqual(self.store.read(), [])  # readers do not wait
        self.post()


WRITER = """
import sys
from arrakeen_app.notices import Store
store, me = Store(sys.argv[1], lock_timeout=60), sys.argv[2]
for i in range(25):
    if i % 2:
        store.post("todo", f"Shared {i % 5}", f"from {me}, {i}", key=f"shared-{i % 5}")
    else:
        store.post("read", f"Own {me} {i}", "x" * 500, key=f"own-{me}-{i}")
"""
READER = """
import json, sys
from arrakeen_app.notices import Store
store, rounds, most = Store(sys.argv[1]), 0, 0
print("ready", flush=True)
while True:
    try:
        text = open(sys.argv[1] + "/notices.json", encoding="utf-8").read()
    except FileNotFoundError:
        continue
    count = len(json.loads(text)["notices"])
    assert count >= most, "a notice got lost"
    assert not store.snapshot()["problem"]
    most, rounds = count, rounds + 1
    if any(n["key"] == "stop" for n in json.loads(text)["notices"]):
        print(rounds)
        break
"""
HANGS_WHILE_WRITING = """
import os, sys, time
from arrakeen_app import notices
def write_half(fd):
    os.ftruncate(fd, os.fstat(fd).st_size // 2)
    print("writing", flush=True)
    time.sleep(60)
os.fsync = write_half
notices.Store(sys.argv[1]).post("todo", "Never arrives", key="lost")
"""
WRITES_FOREVER = """
import itertools, sys
from arrakeen_app.notices import Store
store = Store(sys.argv[1])
for i in itertools.count():
    store.post("todo", "Many", f"{i} " + "x" * 3000, key="many")
    if not i:
        print("writing", flush=True)
"""


class ProcessTest(StoreCase):
    def start(self, code, *arguments):
        process = subprocess.Popen([sys.executable, "-c", code, str(self.dir), *arguments],
                                   cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True)
        self.addCleanup(self.stop, process)
        return process

    def stop(self, process):
        """SIGTERM ends Python at once, without any cleanup."""
        if process.poll() is None:
            process.terminate()
        with contextlib.suppress(ValueError):  # already read to the end
            process.communicate(timeout=10)

    def test_many_writers_and_a_reader(self):
        reader = self.start(READER)
        self.assertEqual(reader.stdout.readline(), "ready\n")
        writers = [self.start(WRITER, str(i)) for i in range(8)]
        for writer in writers:
            _, err = writer.communicate(timeout=90)
            self.assertEqual((writer.returncode, err), (0, ""))
        found = {n["key"]: n["count"] for n in self.store.read()}
        self.post(key="stop")
        out, err = reader.communicate(timeout=20)
        self.assertEqual((reader.returncode, err), (0, ""))
        self.assertGreater(int(out), 20)
        own = [key for key in found if key.startswith("own-")]
        self.assertEqual(len(own), 8 * 13)
        self.assertEqual({found[key] for key in own}, {1})
        self.assertEqual(sum(found.values()), 8 * 25)  # no update got lost
        self.assertEqual(len(found), 8 * 13 + 5)
        self.assertEqual(self.temporary_files(), [])

    def test_killed_in_the_middle_of_a_write(self):
        before = self.post(key="k")
        process = self.start(HANGS_WHILE_WRITING)
        self.assertEqual(process.stdout.readline(), "writing\n")
        self.assertEqual(len(self.temporary_files()), 1)
        self.assertEqual(self.store.read(), [before])
        self.refused("unavailable", self.post, key="new")  # it holds the lock
        self.stop(process)
        self.assertLess(process.returncode, 0)
        self.assertEqual(self.store.read(), [before])
        self.assertEqual(len(self.temporary_files()), 1)
        self.post(key="new")  # the lock ended with the process
        self.assertEqual([n["key"] for n in self.store.read()], ["k", "new"])
        self.assertEqual(self.temporary_files(), [])

    def test_killed_at_random_moments(self):
        count = 0
        for _ in range(8):
            process = self.start(WRITES_FOREVER)
            self.assertEqual(process.stdout.readline(), "writing\n")
            time.sleep(random.uniform(0, 0.05))
            self.stop(process)
            self.assertLess(process.returncode, 0)
            many = self.post("Many", key="many")
            self.assertGreaterEqual(many["count"], count + 2)
            count = many["count"]
        self.assertEqual((self.reports, self.temporary_files()), ([], []))


class CommandTest(StoreCase):
    def run_cli(self, *arguments, stdin="", **env):
        result = subprocess.run(
            [sys.executable, ROOT / "notices.py", *arguments], input=stdin, text=True, timeout=30,
            capture_output=True, cwd=self.dir,
            env={**os.environ, "ARRAKEEN_STATE_DIR": str(self.dir / "state"), **env})
        return result.returncode, result.stdout, result.stderr

    def listed(self, *arguments):
        return json.loads(self.run_cli("list", "--json", *arguments)[1])["notices"]

    def test_add_list_done(self):
        code, out, err = self.run_cli(
            "add", "--kind", "todo", "--title", "Renew the certificate", "--body-file", "-",
            "--key", "cert", "--priority", "high", "--link", "https://example.com/1",
            "--link", "https://example.com/2", "--source", "demo", stdin="line 1\nline 2\n")
        self.assertEqual((code, out, err), (0, "cert\n", ""))
        notice, = self.listed()
        self.assertEqual((notice["body"], len(notice["links"])), ("line 1\nline 2", 2))
        key = self.run_cli("add", "--kind", "read", "--title", "Read it")[1].strip()
        _, out, _ = self.run_cli("list")
        self.assertEqual(out, "cert  [todo, high, open]  Renew the certificate\n"
                              f"{key}  [read, normal, open]  Read it\n")
        self.assertEqual(self.run_cli("done", key), (0, f"{key}\n", ""))
        self.assertEqual([n["key"] for n in self.listed()], ["cert"])
        self.assertEqual([n["status"] for n in self.listed("--all")], ["open", "done"])
        code, out, err = self.run_cli("add", "--kind", "read", "--title", "Read it")
        self.assertEqual((code, out), (0, f"{key}\n"))
        self.assertIn("stays closed", err)

    def test_body_file(self):
        path = self.dir / "body.txt"
        path.write_text("가" * 4000)
        add = ("add", "--kind", "read", "--title", "T", "--body-file")
        self.assertEqual(self.run_cli(*add, str(path))[0], 0)
        path.write_text("b" * 20_000)
        self.assertEqual(self.run_cli(*add, str(path))[0], 2)
        path.write_bytes(b"\xff")
        self.assertIn("UTF-8", self.run_cli(*add, str(path))[2])
        self.assertIn("No such file", self.run_cli(*add, "missing")[2])

    def test_errors_are_one_line_with_a_code(self):
        add = ("add", "--kind", "read", "--title")
        outside = str(self.dir / "claude" / "x")
        for code, arguments, env in (
                (2, (), {}), (2, ("add", "--title", "x"), {}), (2, (*add, "x", "--kind", "y"), {}),
                (2, (*add, "x", "--body", "a", "--body-file", "-"), {}), (2, (*add, ""), {}),
                (2, (*add, "x", "--link", "http://example.com"), {}), (3, ("done", "nope"), {}),
                (4, ("list",), {"ARRAKEEN_STATE_DIR": outside,
                                "CLAUDE_CONFIG_DIR": str(self.dir / "claude")})):
            with self.subTest(arguments=arguments):
                got, out, err = self.run_cli(*arguments, **env)
                self.assertEqual((got, out, err.count("\n")), (code, "", 1))
                self.assertTrue(err.startswith("error: "))

    def test_damaged_file(self):
        self.run_cli("list")  # creates the folder
        (self.dir / "state/notices.json").write_text("{")
        self.assertEqual(self.run_cli("list")[0], 4)
        code, out, err = self.run_cli("add", "--kind", "read", "--title", "T", "--key", "k")
        self.assertEqual((code, out), (0, "k\n"))
        self.assertIn("warning: notices.json was damaged", err)

    def test_help(self):
        code, out, _ = self.run_cli("--help")
        self.assertEqual(code, 0)
        for text in ("--key", "exit codes", "--body-file -", "same key"):
            self.assertIn(text, out)


if __name__ == "__main__":
    unittest.main()
