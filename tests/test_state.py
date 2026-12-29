import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from arrakeen_app.state import (LINK_LIFETIME, PortFile, StateError, link_waits, load_token, new_link,
                                running_port, state_dir, use_link)


def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


class StateCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        self.claude = self.home / "claude"
        self.claude.mkdir()
        patch = mock.patch.dict(os.environ, HOME=str(self.home))
        patch.start()
        self.addCleanup(patch.stop)

    def dir(self, **env):
        return state_dir(self.claude, env)


class FolderTest(StateCase):
    def test_places(self):
        own, xdg = str(self.home / "own"), str(self.home / "xdg")
        default = self.home / ".local/state/arrakeen"
        self.assertEqual(self.dir(ARRAKEEN_STATE_DIR=own, XDG_STATE_HOME=xdg), Path(own))
        self.assertEqual(self.dir(XDG_STATE_HOME=xdg), Path(xdg, "arrakeen"))
        self.assertEqual(self.dir(), default)
        self.assertEqual(self.dir(ARRAKEEN_STATE_DIR="", XDG_STATE_HOME="relative"), default)

    def test_is_private_with_any_umask(self):
        old = os.umask(0)
        self.addCleanup(os.umask, old)
        self.assertEqual(mode(self.dir()), 0o700)

    def test_refuses_an_open_folder(self):
        folder = self.home / "open"
        folder.mkdir()
        folder.chmod(0o750)
        with self.assertRaisesRegex(StateError, "chmod 700"):
            self.dir(ARRAKEEN_STATE_DIR=str(folder))

    def test_refuses_the_folder_of_another_user(self):
        folder = self.dir()
        with mock.patch("os.geteuid", return_value=os.geteuid() + 1):
            with self.assertRaisesRegex(StateError, "another user"):
                self.dir()
        self.assertTrue(folder.is_dir())

    def test_refuses_the_folders_of_the_programs(self):
        (self.home / "link").symlink_to(self.claude)
        for place in ("claude", "claude/a/b", "link/a", "x/../claude/a", ".claude/a", ".codex/a",
                      ".gemini/antigravity-cli/a", "codex-home/a", "other/a"):
            with self.subTest(place=place), self.assertRaisesRegex(StateError, "inside"):
                state_dir(self.claude, {"ARRAKEEN_STATE_DIR": str(self.home / place),
                                        "CODEX_HOME": str(self.home / "codex-home")},
                          others=[self.home / "other"])
        self.assertEqual(list(self.claude.iterdir()), [])
        self.assertEqual({p.name for p in self.home.iterdir()}, {"claude", "link"})

    def test_reports_a_folder_that_cannot_be_created(self):
        (self.home / "file").write_text("")
        with self.assertRaisesRegex(StateError, "Cannot create"):
            self.dir(ARRAKEEN_STATE_DIR=str(self.home / "file/sub"))


class TokenTest(StateCase):
    def setUp(self):
        super().setUp()
        self.folder = self.dir()
        self.path = self.folder / "token"

    def assert_refused(self, reason):
        with self.assertRaisesRegex(StateError, reason) as caught:
            load_token(self.folder)
        self.assertIn("rm ", str(caught.exception))
        return str(caught.exception)

    def test_created_once_and_private(self):
        old = os.umask(0)
        self.addCleanup(os.umask, old)
        token = load_token(self.folder)
        self.assertRegex(token, r"^[A-Za-z0-9_-]{43}$")
        self.assertEqual(mode(self.path), 0o600)
        self.assertEqual(load_token(self.folder), token)
        self.assertEqual([p.name for p in self.folder.iterdir()], ["token"])

    def test_never_wider_or_incomplete_while_created(self):
        old = os.umask(0)
        self.addCleanup(os.umask, old)
        link = os.link

        def check(source, target):
            self.assertEqual(mode(source), 0o600)
            self.assertEqual(os.stat(source).st_size, 44)
            self.assertFalse(os.path.exists(target))
            link(source, target)

        with mock.patch("os.link", side_effect=check) as called:
            load_token(self.folder)
        called.assert_called_once()

    def test_parallel_starts_agree(self):
        tokens = []
        threads = [threading.Thread(target=lambda: tokens.append(load_token(self.folder)))
                   for _ in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual((len(tokens), len(set(tokens))), (16, 1))

    def test_refuses_unsafe_files(self):
        token = load_token(self.folder)
        for bits in (0o640, 0o604, 0o620):
            self.path.chmod(bits)
            self.assertNotIn(token, self.assert_refused("Other users"))
        self.path.chmod(0o600)

        with mock.patch("os.geteuid", return_value=os.geteuid() + 1):
            self.assertNotIn(token, self.assert_refused("another user"))

        self.path.write_text(token + "!")
        self.assertNotIn(token, self.assert_refused("damaged"))
        self.path.write_text("")
        self.assert_refused("damaged")

        self.path.rename(self.folder / "real")
        self.path.symlink_to(self.folder / "real")
        self.assert_refused("symlink")
        self.path.unlink()
        self.path.symlink_to(self.folder / "missing")
        self.assert_refused("symlink")
        self.path.unlink()
        os.mkfifo(self.path, 0o600)
        self.assert_refused("not a regular file")


class PortFileTest(StateCase):
    def test_port_is_known_only_while_the_server_runs(self):
        folder = self.dir()
        self.assertIsNone(running_port(folder))
        held = PortFile(folder)
        self.assertIsNone(running_port(folder))  # not listening yet
        held.write(12345)
        self.assertEqual(running_port(folder), 12345)
        with self.assertRaisesRegex(StateError, "already running"):
            PortFile(folder)
        self.assertEqual(running_port(folder), 12345)
        held.close()
        self.assertIsNone(running_port(folder))
        PortFile(folder).close()

    def test_refuses_unsafe_port_files(self):
        folder = self.dir()
        (folder / "port").symlink_to(folder / "other")
        with self.assertRaisesRegex(StateError, "Cannot open"):
            running_port(folder)
        self.assertFalse((folder / "other").exists())
        (folder / "port").unlink()
        os.mkfifo(folder / "port", 0o600)
        with self.assertRaisesRegex(StateError, "not a regular file"):
            running_port(folder)


class LinkTest(StateCase):
    def test_counts_once_and_only_the_newest(self):
        folder = self.dir()
        self.assertFalse(link_waits(folder))
        old, new = new_link(folder), new_link(folder)
        self.assertEqual([p.name for p in folder.iterdir()], ["link"])
        self.assertEqual(mode(folder / "link"), 0o600)
        self.assertFalse(use_link(folder, old))
        self.assertTrue(link_waits(folder))
        self.assertTrue(use_link(folder, new))
        self.assertFalse(link_waits(folder))
        self.assertFalse(use_link(folder, new))

    def test_ends_after_a_minute(self):
        folder = self.dir()
        code = new_link(folder)
        made = (folder / "link").stat().st_mtime
        os.utime(folder / "link", (made, made - LINK_LIFETIME - 1))
        self.assertFalse(use_link(folder, code))


class UrlCommandTest(StateCase):
    def url(self, **env):
        return subprocess.run(
            [sys.executable, ROOT / "arrakeen.py", "--claude-dir", self.claude, "url"],
            env={**os.environ, "ARRAKEEN_STATE_DIR": str(self.home / "state"), **env},
            capture_output=True, text=True, timeout=20)

    def test_url(self):
        done = self.url()
        self.assertEqual((done.returncode, done.stdout), (1, ""))  # no address, no token
        self.assertRegex(done.stderr, r"^The server is not running.*\n$")
        token = load_token(self.home / "state")
        self.assertNotIn(token, self.url().stderr)

        held = PortFile(self.home / "state")
        self.addCleanup(held.close)
        held.write(23456)
        done = self.url()
        self.assertEqual(done.stdout, f"http://127.0.0.1:23456/#token={token}\n")
        self.assertEqual(done.stderr, "")

    def test_error_is_one_clear_line(self):
        done = self.url(ARRAKEEN_STATE_DIR=str(self.claude / "x"))
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertTrue(re.fullmatch(r"The state folder .*\n", done.stderr))


if __name__ == "__main__":
    unittest.main()
