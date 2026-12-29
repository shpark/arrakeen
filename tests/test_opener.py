import http.server
import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_state import ROOT, StateCase
from arrakeen_app.state import PortFile, load_token


class OpenCase(StateCase):
    """A real server, and a script that plays the browser."""

    def setUp(self):
        super().setUp()
        self.state = self.home / "state"
        self.asked = self.home / "asked"
        self.browser = self.home / "browser"
        self.browser.write_text(f"""#!{sys.executable}
import http.client, sys, urllib.parse
address = urllib.parse.urlsplit(sys.argv[-1])
connection = http.client.HTTPConnection(address.netloc, timeout=10)
connection.request("GET", address.path)
open({str(self.asked)!r}, "w").write("\\n".join([*sys.argv[1:], connection.getresponse().headers["Location"]]))
""")
        self.browser.chmod(0o700)

    def command(self, *words, **env):
        env = {**os.environ, "ARRAKEEN_STATE_DIR": str(self.state), "DISPLAY": "", "WAYLAND_DISPLAY": "",
               "BROWSER": "", **env}
        return [sys.executable, ROOT / "arrakeen.py", "--claude-dir", self.claude, *words], env

    def open(self, *words, **env):
        words, env = self.command("open", *words, **env)
        return subprocess.run(words, env=env, capture_output=True, text=True, timeout=30)

    def serve(self, **env):
        words, env = self.command("serve", "--port", "0", **env)
        server = subprocess.Popen(words, env=env, stdout=subprocess.PIPE, text=True)
        self.addCleanup(server.stdout.close)
        self.addCleanup(server.wait, 10)
        self.addCleanup(server.terminate)
        server.stdout.readline()

    def what_was_asked(self):
        for _ in range(100):  # the script writes after the link was used
            if self.asked.exists() and self.asked.read_text():
                break
            time.sleep(0.05)
        return self.asked.read_text().split("\n")


@unittest.skipIf(sys.platform == "darwin", "would start the real browser")
class LocalTest(OpenCase):
    def test_needs_the_server(self):
        done = self.open(BROWSER=str(self.browser))
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertRegex(done.stderr, r"^The server is not running.*\n$")
        self.assertFalse(self.asked.exists())

    def test_open(self):
        self.serve()
        token = load_token(self.state)
        # The first two cannot help: one does not exist, one fails.
        done = self.open(BROWSER=os.pathsep.join(["/no/such/browser", "false", f"{self.browser} --new-tab"]))
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertEqual(done.stdout, f"The page is open in the browser that {self.browser} uses.\n")
        option, address, location = self.what_was_asked()
        self.assertEqual((option, location), ("--new-tab", f"/#token={token}"))
        self.assertRegex(address, r"^http://127\.0\.0\.1:[0-9]+/open/[A-Za-z0-9_-]{43}$")
        self.assertNotIn(token, address)

        for env, reason in (({}, "Found no browser"), ({"BROWSER": "false"}, "Found no browser"),
                            ({"BROWSER": "true"}, "no browser asked for the page")):
            done = self.open("--wait", "0.5", **env)
            self.assertEqual((done.returncode, done.stdout), (1, ""))
            self.assertIn(reason, done.stderr)
            self.assertIn("arrakeen.py url", done.stderr)
            self.assertNotIn(token, done.stderr)


@unittest.skipIf(sys.platform == "darwin", "would start the real browser")
class RemoteTest(OpenCase):
    """A script plays ssh: it runs the helper here, with the state folder of the "other computer"."""

    def setUp(self):
        super().setUp()
        self.there = self.home / "there"
        self.log = self.home / "log"
        self.log.touch()
        programs = self.home / "bin"
        programs.mkdir()
        (programs / "ssh").write_text(f"""#!{sys.executable}
import os, pathlib, sys
words = sys.argv[1:]
print(words, file=open({str(self.log)!r}, "a"))
socket = pathlib.Path(words[words.index("-S") + 1])
if "-M" in words:
    if "nowhere" in words:
        sys.exit("ssh: Could not resolve hostname nowhere")
    socket.touch()
elif "-O" in words:
    what = words[words.index("-O") + 1]
    if what == "forward":
        sys.exit(int(os.environ.get("FORWARD", "255")))  # taken: the server runs on this computer
    if not socket.exists():
        sys.exit(255)
    if what == "exit":
        socket.unlink()
else:
    os.environ["ARRAKEEN_STATE_DIR"] = {str(self.there)!r}
    os.execvp("sh", ["sh", "-c", words[-1]])
""")
        (programs / "ssh").chmod(0o700)
        self.path = f"{programs}{os.pathsep}{os.environ['PATH']}"

    def open(self, *words, **env):
        return super().open(*words, PATH=self.path, **{"BROWSER": str(self.browser), **env})

    def connected(self):
        return (self.state / "ssh-desk").exists()

    def test_open_and_end(self):
        self.serve(ARRAKEEN_STATE_DIR=str(self.there))
        for time_ in range(2):  # the second one uses the same connection
            self.asked.unlink(missing_ok=True)
            done = self.open("desk")
            self.assertEqual((done.returncode, done.stderr), (0, ""))
            self.assertRegex(done.stdout, "^The page of desk is open .*\n.*open desk --end\n$")
            token = load_token(self.there)
            address, location = self.what_was_asked()
            self.assertEqual(location, f"/#token={token}")
            self.assertNotIn(token, done.stdout + address + self.log.read_text())
            self.assertTrue(self.connected())
        self.assertEqual(self.log.read_text().count("'-M'"), 1)
        self.assertFalse((self.state / "link").exists())  # nothing about the Arrakeen of this computer

        self.assertEqual(self.open("desk", "--end").stdout, "The connection to desk has ended.\n")
        self.assertFalse(self.connected())
        self.assertEqual(self.open("desk", "--end").stdout, "There is no connection to desk.\n")

    def refused(self, reason, *words, **env):
        done = self.open(*(words or ["desk"]), **env)
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertIn(reason, done.stderr)
        self.assertNotIn("Traceback", done.stderr)
        self.assertFalse(self.asked.exists())
        self.assertFalse(self.connected())  # a connection made for nothing does not stay
        return done.stderr

    def test_reasons(self):
        self.refused("ssh nowhere\nssh: Could not resolve hostname", "nowhere")
        self.refused("not running on desk")
        self.serve(ARRAKEEN_STATE_DIR=str(self.there))
        self.assertNotIn("arrakeen.py url", self.refused("Found no browser", BROWSER="false"))
        self.refused("Say which connection", "--end")
        self.there.chmod(0o755)
        self.refused("On desk: Other users can open the state folder")

    def test_port_leads_elsewhere(self):
        other = http.server.HTTPServer(("127.0.0.1", 0), http.server.BaseHTTPRequestHandler)  # answers 501
        self.addCleanup(other.server_close)
        self.addCleanup(other.shutdown)
        threading.Thread(target=other.serve_forever, args=(0.02,), daemon=True).start()
        other.RequestHandlerClass.log_message = lambda *args: None
        self.there.mkdir(mode=0o700)
        held = PortFile(self.there)
        self.addCleanup(held.close)
        held.write(other.server_port)
        self.refused("does not lead to desk")
        other.RequestHandlerClass = type("Old", (other.RequestHandlerClass,), {
            "do_GET": lambda request: request.send_error(404)})
        self.refused("does not lead to desk")
        self.refused("is too old", FORWARD="0")

    def test_host_names(self):
        for bad in ("-oProxyCommand=x", "", "a b", "../x", "a/b", "$(x)", "a\n"):
            done = self.open("--", bad)
            self.assertEqual((done.returncode, done.stdout), (2, ""), bad)
        self.assertEqual(self.log.read_text(), "")


if __name__ == "__main__":
    unittest.main()
