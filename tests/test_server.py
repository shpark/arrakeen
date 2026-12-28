import contextlib
import io
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
from arrakeen_app.server import Hub, Server
from test_collector import MINUTE, NOW, CollectorCase, assistant, user

TOKEN = "test-token-" + "x" * 32
AUTH = f"Bearer {TOKEN}"
SECURITY_HEADERS = {
    "cache-control": "no-store", "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer", "cross-origin-opener-policy": "same-origin",
    "cross-origin-resource-policy": "same-origin",
}


class FakeCollector:
    """Counts its rounds and does what the test tells it to."""

    def __init__(self):
        self.rounds = 0
        self.content = {"sessions": []}
        self.error = None
        self.threads = set()
        self.gate = threading.Event()  # cleared: refresh hangs
        self.gate.set()

    def refresh(self):
        self.gate.wait(10)
        self.rounds += 1
        self.threads.add(threading.get_ident())
        if self.error:
            raise self.error

    def snapshot(self):
        return {"v": 1, "generatedAt": self.rounds, **self.content}


class Answer:
    def __init__(self, raw):
        head, _, self.body = raw.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        self.status = int(lines[0].split()[1])
        self.pairs = [(k.lower(), v) for k, v in (line.split(": ", 1) for line in lines[1:])]
        self.headers = dict(self.pairs)


class Stream:
    """An open connection to /api/events."""

    def __init__(self, sock):
        self.sock = sock
        self.file = sock.makefile("rb")
        self.status = int(self.file.readline().split()[1])
        self.headers = {}
        while (line := self.file.readline().strip()):
            name, value = line.decode().split(": ", 1)
            self.headers[name.lower()] = value

    def event(self):
        name = self.file.readline().decode().removeprefix("event: ").strip()
        data = json.loads(self.file.readline().decode().removeprefix("data: "))
        assert self.file.readline() == b"\n"
        return name, data

    def wait_for(self, wanted):
        for _ in range(200):
            name, data = self.event()
            if name == wanted:
                return data
        raise AssertionError(f"no {wanted}")

    def close(self):
        self.file.close()
        self.sock.close()


class ServerCase(CollectorCase):
    """A real server on a free port."""

    def serve(self, collector=None, max_streams=16, interval=0.02, **options):
        self.fake = collector or FakeCollector()
        self.hub = Hub(self.fake, interval, max_streams)
        self.server = Server(0, TOKEN, self.hub, **options)
        self.port = self.server.port
        self.log = io.StringIO()
        redirect = contextlib.redirect_stderr(self.log)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)
        self.hub.start()
        thread = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        thread.start()

        def stop():
            self.hub.close()
            self.server.shutdown()
            self.server.server_close()
            thread.join(5)
        self.addCleanup(stop)

    def connect(self):
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        self.addCleanup(sock.close)
        return sock

    def raw(self, data):
        sock = self.connect()
        sock.sendall(data)
        answer = b""
        while (part := sock.recv(65536)):
            answer += part
        return Answer(answer)

    def request_bytes(self, path, method="GET", auth=AUTH, host=None, extra=()):
        hosts = [f"127.0.0.1:{self.port}"] if host is None else host
        lines = [f"{method} {path} HTTP/1.1", *(f"Host: {h}" for h in hosts)]
        if auth is not None:
            lines.append(f"Authorization: {auth}")
        return "\r\n".join([*lines, *extra, "", ""]).encode("latin-1")

    def get(self, path, **options):
        return self.raw(self.request_bytes(path, **options))

    def stream(self):
        sock = self.connect()
        sock.sendall(self.request_bytes("/api/events"))
        stream = Stream(sock)
        self.addCleanup(stream.close)
        return stream

    def eventually(self, check):
        deadline = time.monotonic() + 5
        while not check():
            self.assertLess(time.monotonic(), deadline, "did not happen in time")
            time.sleep(0.01)


class RuleTest(ServerCase):
    def setUp(self):
        super().setUp()
        self.serve()

    def test_listens_on_loopback_only(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        with self.assertRaises(OSError):  # another loopback address reaches 0.0.0.0, not this
            socket.create_connection(("127.0.0.2", self.port), timeout=2)

    def test_host(self):
        port = self.port
        for host in (f"127.0.0.1:{port}", f"localhost:{port}"):
            self.assertEqual(self.get("/", host=[host]).status, 200)
        bad = [[], [f"127.0.0.1:{port}"] * 2, [f"127.0.0.1:{port}", "evil.example"],
               ["127.0.0.1"], ["localhost"], [f"127.0.0.1:{port + 1}"], [f"evil.example:{port}"],
               [f"localhost:{port}.evil.example"], [f"[::1]:{port}"], [f"0.0.0.0:{port}"], [""]]
        for host in bad:
            for path in ("/", "/api/snapshot", "/api/events", "/nothing"):
                with self.subTest(host=host, path=path):
                    self.assertEqual(self.get(path, host=host).status, 403)

    def test_malformed_header_lines_hide_nothing(self):
        for line in ("junk", "Host : evil.example", ": x"):
            for hidden in ("Host: evil.example", "Origin: null"):
                with self.subTest(line=line, hidden=hidden):
                    answer = self.get("/api/snapshot", extra=[line, hidden])
                    self.assertEqual(answer.status, 400)

    def test_origin(self):
        port = self.port
        for origin in (f"http://127.0.0.1:{port}", f"http://localhost:{port}"):
            self.assertEqual(self.get("/api/snapshot", extra=[f"Origin: {origin}"]).status, 200)
        for origin in ("null", "", "http://evil.example", f"https://127.0.0.1:{port}",
                       "http://127.0.0.1", f"http://localhost:{port + 1}",
                       f"http://localhost:{port}/"):
            for path in ("/", "/api/snapshot"):
                with self.subTest(origin=origin, path=path):
                    answer = self.get(path, extra=[f"Origin: {origin}"])
                    self.assertEqual(answer.status, 403)
        both = [f"Origin: http://localhost:{port}", "Origin: http://evil.example"]
        self.assertEqual(self.get("/", extra=both).status, 403)

    def test_fetch_site(self):
        cross = ["Sec-Fetch-Site: cross-site"]
        self.assertEqual(self.get("/api/snapshot", extra=cross).status, 403)
        self.assertEqual(self.get("/api/events", extra=cross).status, 403)
        self.assertEqual(self.get("/", extra=cross).status, 200)  # following a link is fine
        self.assertEqual(
            self.get("/api/snapshot", extra=["Sec-Fetch-Site: same-origin"]).status, 200)

    def test_token(self):
        bad = [None, "", TOKEN, "Bearer", "Bearer ", f"Bearer {TOKEN}x", f"Bearer {TOKEN[:-1]}",
               f"bearer {TOKEN}", f"Basic {TOKEN}", "Bearer \xff\xfe"]
        for path in ("/api/snapshot", "/api/events", "/api/unknown", "/api", "/api/",
                     "//api/snapshot"):
            for auth in bad:
                with self.subTest(path=path, auth=bad.index(auth)):
                    self.assertEqual(self.get(path, auth=auth).status, 401)
        twice = self.get("/api/snapshot", extra=[f"Authorization: {AUTH}"])
        self.assertEqual(twice.status, 401)
        self.assertEqual(self.get("/api/snapshot", method="POST", auth=None).status, 401)
        self.assertEqual(self.get("/api/unknown").status, 404)
        self.assertEqual(self.get("/api/snapshot").status, 200)

    def test_token_in_the_query_is_ignored(self):
        for name in ("token", "access_token", "authorization"):
            self.assertEqual(self.get(f"/api/snapshot?{name}={TOKEN}", auth=None).status, 401)

    def test_methods(self):
        for method in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS", "TRACE", "CONNECT", "HEAD",
                       "ANYTHING"):
            for path in ("/", "/api/snapshot", "/api/events", "/nothing"):
                with self.subTest(method=method, path=path):
                    answer = self.get(path, method=method)
                    self.assertEqual((answer.status, answer.headers["allow"]), (405, "GET"))
                    if method == "HEAD":
                        self.assertEqual(answer.body, b"")

    def test_serves_no_files(self):
        for path in ("/index.html", "/arrakeen.py", "/arrakeen_app/", "/../arrakeen.py",
                     "/%2e%2e/arrakeen.py", "/docs/DATA.md", "/.git/config", "*",
                     f"http://127.0.0.1:{self.port}/"):
            with self.subTest(path=path):
                self.assertEqual(self.get(path, auth=None).status, 404)

    def test_every_answer_has_the_headers(self):
        host = f"Host: 127.0.0.1:{self.port}"
        answers = {
            200: self.get("/"), 401: self.get("/api/snapshot", auth=None),
            403: self.get("/", host=["evil.example"]), 404: self.get("/x"),
            405: self.get("/", method="POST"),
            400: self.raw(b"GET / HTTP/x\r\n\r\n"), 414: self.raw(b"GET /" + b"x" * 65536),
            505: self.raw(b"GET / HTTP/2.0\r\n\r\n"),
            431: self.raw(self.request_bytes("/", extra=[f"X-{i}: 1" for i in range(120)])),
        }
        all_answers = [*answers.items(), (200, self.get("/api/snapshot")),
                       (200, self.raw(f"GET /\r\n{host}\r\n\r\n".encode()))]  # HTTP/0.9
        for status, answer in all_answers:
            with self.subTest(status=status):
                self.assertEqual(answer.status, status)
                self.assertEqual(answer.headers, answer.headers | SECURITY_HEADERS)
                self.assertEqual(len(answer.pairs), len(answer.headers))  # none twice
                self.assertNotIn("server", answer.headers)
                self.assertFalse([h for h in answer.headers if h.startswith("access-control")])
        stream = self.stream()
        self.assertEqual(stream.headers, stream.headers | SECURITY_HEADERS)
        self.assertNotIn("server", stream.headers)

    def test_errors_quote_nothing(self):
        for data in (self.request_bytes("/private-path"), b"PRIVATE nonsense in here\r\n\r\n",
                     self.request_bytes("/api/snapshot?private-query", auth="private")):
            answer = self.raw(data)
            self.assertGreaterEqual(answer.status, 400)
            self.assertNotIn(b"private", answer.body.lower())
        self.assertEqual(self.log.getvalue(), "")

    def test_index_and_its_policy(self):
        nonces = set()
        for _ in range(2):
            answer = self.get("/", auth=None)
            self.assertEqual(answer.headers["content-type"], "text/html; charset=utf-8")
            policy = answer.headers["content-security-policy"]
            nonce = re.search("script-src 'nonce-([^']+)'", policy)[1]
            nonces.add(nonce)
            self.assertEqual(policy, (
                f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
                "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; "
                "frame-ancestors 'none'"))
            page = answer.body.decode()
            self.assertNotIn("__NONCE__", page)
            tags = re.findall(r"<(?:script|style)\b[^>]*>", page)
            self.assertGreaterEqual(len(tags), 2)
            for tag in tags:
                self.assertIn(f'nonce="{nonce}"', tag)
            self.assertNotIn(TOKEN, page)
        self.assertEqual(len(nonces), 2)


class SnapshotTest(ServerCase):
    def test_real_collector(self):
        self.live("one")
        self.write("one.jsonl", user(NOW - MINUTE), assistant(NOW - MINUTE, text="done"))
        self.serve(self.collector)
        answer = self.get("/api/snapshot")
        self.assertEqual((answer.status, answer.headers["content-type"]), (200, "application/json"))
        data = json.loads(answer.body)
        self.assertEqual([s["id"] for s in data["sessions"]], ["one"])

        stream = self.stream()
        self.assertEqual(stream.headers["content-type"], "text/event-stream")
        self.assertEqual(stream.wait_for("snapshot")["sessions"][0]["lastReply"], "done")
        self.write("one.jsonl", assistant(NOW, "m2", text="more"))
        self.assertEqual(stream.wait_for("snapshot")["sessions"][0]["lastReply"], "more")

    def test_collects_on_demand(self):
        self.serve()
        time.sleep(0.1)
        self.assertEqual(self.fake.rounds, 0)
        self.get("/api/snapshot")
        self.get("/api/snapshot")  # recent enough, no second round
        self.assertEqual(self.fake.rounds, 1)

    def test_failure(self):
        self.serve()
        self.fake.error = ValueError("private text")
        answer = self.get("/api/snapshot")
        self.assertEqual(answer.status, 503)
        self.assertNotIn(b"private", answer.body)
        self.assertEqual(self.log.getvalue(), "arrakeen: collecting failed (ValueError)\n")

    def test_unexpected_error_is_logged_without_details(self):
        self.serve()
        self.hub.fresh = lambda: 1 / 0
        self.assertEqual(self.get("/api/snapshot?private").status, 500)
        self.assertEqual(self.log.getvalue(), "arrakeen: a request failed (ZeroDivisionError)\n")


class EventTest(ServerCase):
    def test_snapshot_only_when_changed_and_heartbeats(self):
        self.serve(heartbeat=0.1)
        stream = self.stream()
        self.assertEqual(stream.wait_for("snapshot")["sessions"], [])
        first, second = stream.event(), stream.event()
        self.assertEqual((first[0], second[0]), ("heartbeat", "heartbeat"))
        self.assertGreater(second[1]["collectedAt"], first[1]["collectedAt"] or 0)
        self.fake.content = {"sessions": ["new\nline"]}
        self.assertEqual(stream.wait_for("snapshot")["sessions"], ["new\nline"])

    def test_known_snapshot_comes_at_once(self):
        self.serve()
        self.get("/api/snapshot")
        self.fake.gate.clear()
        self.assertEqual(self.stream().event()[0], "snapshot")
        self.fake.gate.set()

    def test_default_heartbeat(self):
        self.serve()
        self.assertLess(self.server.heartbeat, 10)

    def test_heartbeat_while_the_collector_hangs(self):
        self.serve(heartbeat=0.05)
        stream = self.stream()
        stream.wait_for("snapshot")
        self.fake.gate.clear()
        time.sleep(0.1)
        times = [stream.wait_for("heartbeat") for _ in range(8)]
        self.assertEqual(times[-1]["collectedAt"], times[-2]["collectedAt"])
        self.assertGreater(times[-1]["at"], times[-2]["at"])
        self.fake.gate.set()

    def test_problem_and_recovery(self):
        self.serve()
        stream = self.stream()
        stream.wait_for("snapshot")
        self.fake.error = OSError("private text")
        self.assertEqual(stream.wait_for("problem"), {"message": "collecting failed (OSError)"})
        late = self.stream()  # gets the last good data and the problem
        self.assertEqual([late.event()[0], late.event()[0]], ["snapshot", "problem"])
        self.fake.error = None
        stream.wait_for("snapshot")  # sent although the content is the same
        self.assertNotIn("private", self.log.getvalue())

    def test_one_thread_that_pauses(self):
        self.serve()
        streams = [self.stream() for _ in range(3)]
        for stream in streams:
            stream.wait_for("snapshot")
        self.eventually(lambda: self.fake.rounds > 5)
        self.assertEqual(len(self.fake.threads), 1)
        for stream in streams:
            stream.close()
        self.eventually(lambda: self.hub.streams == 0)
        time.sleep(0.1)
        rounds = self.fake.rounds
        time.sleep(0.2)
        self.assertEqual(self.fake.rounds, rounds)
        self.stream().wait_for("heartbeat")
        self.eventually(lambda: self.fake.rounds > rounds)

    def test_limit(self):
        self.serve(max_streams=2)
        first, second = self.stream(), self.stream()
        self.assertEqual(self.get("/api/events").status, 503)
        self.assertEqual(self.get("/api/snapshot").status, 200)
        first.close()
        self.eventually(lambda: self.hub.streams == 1)
        self.assertEqual(self.stream().status, 200)

    def test_slow_client_blocks_nobody_and_is_dropped(self):
        self.serve(request_timeout=0.5)
        self.fake.content = {"sessions": ["x" * 20_000_000]}  # more than the socket buffers hold
        slow = self.connect()
        slow.sendall(self.request_bytes("/api/events"))  # and never reads
        self.eventually(lambda: self.hub.state.version == 1)
        self.fake.content = {"sessions": []}
        self.eventually(lambda: self.hub.state.version == 2)
        self.assertEqual(self.hub.streams, 1)
        start = time.monotonic()
        self.stream().wait_for("snapshot")
        self.assertLess(time.monotonic() - start, 0.4)
        self.eventually(lambda: self.hub.streams <= 1)

    def test_silent_connection_times_out(self):
        self.serve(request_timeout=0.1)
        sock = self.connect()
        sock.sendall(b"GET / HT")
        self.assertEqual(sock.recv(100), b"")
        self.assertEqual(self.log.getvalue(), "")

    def test_request_in_tiny_pieces_times_out(self):
        self.serve(request_timeout=0.3)
        sock = self.connect()
        start = time.monotonic()
        with self.assertRaises(ConnectionError):
            while time.monotonic() - start < 5:
                sock.sendall(b"G")
                time.sleep(0.05)
        self.assertEqual(self.log.getvalue(), "")

    def test_request_timeout_does_not_end_streams(self):
        self.serve(request_timeout=0.2, heartbeat=0.05)
        stream = self.stream()
        start = time.monotonic()
        while time.monotonic() - start < 0.6:
            stream.wait_for("heartbeat")

    def test_connection_limit(self):
        self.serve(max_connections=3)
        idle = [self.connect() for _ in range(3)]
        self.assertEqual(self.connect().recv(100), b"")  # closed at once
        for sock in idle:
            sock.close()

        def works():
            try:
                return self.get("/").status == 200
            except (ConnectionError, IndexError):  # still full
                return False
        self.eventually(works)


class CommandTest(CollectorCase):
    def start(self, *arguments):
        self.state = self.dir.parent / "state"
        return subprocess.Popen(
            [sys.executable, ROOT / "arrakeen.py", "--claude-dir", self.dir, *arguments],
            env={**os.environ, "ARRAKEEN_STATE_DIR": str(self.state)},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def run_once(self, *arguments):
        process = self.start(*arguments)
        out, err = process.communicate(timeout=20)
        return process.returncode, out, err

    def test_serve_and_url(self):
        server = self.start("serve", "--port", "0")
        try:
            started = server.stdout.readline() + server.stdout.readline()
            port = re.search(r"127\.0\.0\.1:(\d+)", started)[1]
            token = (self.state / "token").read_text().strip()
            code, url, _ = self.run_once("url")
            self.assertEqual((code, url), (0, f"http://127.0.0.1:{port}/#token={token}\n"))
            self.assertIn("already running", self.run_once("serve", "--port", "0")[2])
            command_line = Path(f"/proc/{server.pid}/cmdline").read_text()
        finally:
            server.send_signal(signal.SIGINT)
            out, err = server.communicate(timeout=10)
        self.assertEqual((server.returncode, err), (0, ""))
        self.assertIn("arrakeen.py url", started)
        self.assertNotIn(token, started + out + command_line)

    def test_port_taken(self):
        with socket.create_server(("127.0.0.1", 0)) as other:
            port = str(other.getsockname()[1])
            code, out, err = self.run_once("serve", "--port", port)
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(err, f"Port {port} is already in use. "
                              "Choose another one: serve --port N\n")

    def test_there_is_no_host_option(self):
        self.assertEqual(self.run_once("serve", "--host", "0.0.0.0")[0], 2)
        self.assertEqual(self.run_once("serve", "--port", "70000")[0], 2)


if __name__ == "__main__":
    unittest.main()
