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
from arrakeen_app.notices import Store
from arrakeen_app.server import Hub, Server
from arrakeen_app.state import new_link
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
        self.state = self.dir.parent / "state"
        self.state.mkdir(exist_ok=True)
        self.store = Store(self.state)
        self.server = Server(0, TOKEN, self.hub, store=self.store, **options)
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

    def test_allowed_host(self):
        name = "desk:8787"
        self.assertEqual(self.get("/", host=[name]).status, 403)
        self.serve(allow_hosts=[name])
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        for host in (name, f"127.0.0.1:{self.port}"):
            self.assertEqual(self.get("/api/snapshot", host=[host]).status, 200)
        for host in ("desk", "desk:8788", "desk:8787.evil.example", "evil.example:8787"):
            self.assertEqual(self.get("/", host=[host]).status, 403)
        self.assertEqual(self.get("/api/snapshot", host=[name], auth=None).status, 401)
        self.assertEqual(self.get("/", host=[name], extra=[f"Origin: http://{name}"]).status, 200)
        self.assertEqual(self.get("/", host=[name], extra=["Origin: http://evil.example"]).status, 403)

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

    def test_no_token(self):
        self.assertNotIn(b"data-open>", self.get("/").body)
        self.server.token = None  # serve --no-token
        self.assertIn(b'<html lang="en" data-open>', self.get("/").body)
        self.assertEqual(self.get("/api/snapshot", auth=None).status, 200)
        self.assertEqual(self.get("/api/snapshot", auth=None, host=["evil.example"]).status, 403)
        for extra in (["Origin: http://evil.example"], ["Sec-Fetch-Site: cross-site"]):
            self.assertEqual(self.get("/api/snapshot", auth=None, extra=extra).status, 403)

    def test_token_in_the_query_is_ignored(self):
        for name in ("token", "access_token", "authorization"):
            self.assertEqual(self.get(f"/api/snapshot?{name}={TOKEN}", auth=None).status, 401)

    def test_one_time_link(self):
        self.serve(folder=self.dir.parent / "state")
        with_token = f"/#token={TOKEN}"

        def location(path, status=302, **options):
            answer = self.get(path, auth=None, **options)
            self.assertEqual((answer.status, answer.body), (status, b"") if status == 302 else (status, answer.body))
            self.assertEqual(answer.headers, answer.headers | SECURITY_HEADERS)
            self.assertNotIn(TOKEN.encode(), answer.body)
            return answer.headers.get("location")

        self.assertEqual(location("/open/x"), "/")  # before there is any link
        code = new_link(self.state)
        for wrong in ("", code[:-1], code + "x", code.swapcase(), "\xff", "../link"):
            self.assertEqual(location(f"/open/{wrong}"), "/")
        self.assertIsNone(location(f"/open/{code}", 403, host=["evil.example"]))
        self.assertIsNone(location(f"/open/{code}", 405, method="HEAD"))
        self.assertIsNone(location(f"/open/{code}", 405, method="POST"))
        self.assertEqual(location(f"/open/{code}"), with_token)  # none of these used it up
        self.assertEqual(location(f"/open/{code}"), "/")  # but now it is

        self.server.token = None  # serve --no-token
        self.assertEqual(location(f"/open/{new_link(self.state)}"), "/")
        self.assertFalse((self.state / "link").exists())
        self.assertEqual(self.log.getvalue(), "")

    def test_link_works_for_one_of_many(self):
        self.serve(folder=self.dir.parent / "state")
        code, places = new_link(self.state), []
        threads = [threading.Thread(target=lambda: places.append(
            self.get(f"/open/{code}", auth=None).headers["location"])) for _ in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(sorted(places), sorted(["/"] * 11 + [f"/#token={TOKEN}"]))

    def test_methods(self):
        for method in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS", "TRACE", "CONNECT", "HEAD",
                       "ANYTHING"):
            for path in ("/", "/api/snapshot", "/api/events", "/nothing"):
                with self.subTest(method=method, path=path):
                    answer = self.get(path, method=method)
                    self.assertEqual((answer.status, answer.headers["allow"]), (405, "GET"))
                    if method == "HEAD":
                        self.assertEqual(answer.body, b"")

    def test_serves_its_fonts(self):
        page = self.get("/", auth=None).body.decode()
        paths = re.findall(r'url\("(fonts/[^"]+)"\)', page)
        self.assertEqual(len(paths), 4)
        for path in paths:
            answer = self.get(f"/{path}", auth=None)
            self.assertEqual((answer.status, answer.headers["content-type"], answer.body[:4]),
                             (200, "font/woff2", b"wOF2"))

    def test_serves_no_files(self):
        for path in ("/fonts/", "/fonts/Funnel-LICENSE.txt", "/fonts/../arrakeen.py", "/index.html", "/arrakeen.py", "/arrakeen_app/", "/../arrakeen.py",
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
                       (400, self.raw(f"GET /\r\n{host}\r\n\r\n".encode()))]  # HTTP/0.9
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
                "connect-src 'self'; img-src 'self' data:; font-src 'self'; base-uri 'none'; form-action 'none'; "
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
        events = [stream.event() for _ in range(4)]
        self.assertLessEqual({name for name, _ in events}, {"heartbeat", "notices"})
        beats = [data for name, data in events if name == "heartbeat"]
        self.assertGreater(beats[-1]["collectedAt"], beats[0]["collectedAt"] or 0)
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


class NoticeTest(ServerCase):
    PATH = "/api/notices/action"

    def act(self, data, auth=AUTH, content_type="application/json", extra=(), length=None):
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
        lines = [f"Content-Length: {len(body) if length is None else length}", *extra]
        if content_type:
            lines.append(f"Content-Type: {content_type}")
        return self.raw(self.request_bytes(self.PATH, "POST", auth, extra=lines) + body)

    def raw(self, data):
        # An answer that comes before the body was read can end with a reset.
        sock = self.connect()
        sock.sendall(data)
        answer = b""
        with contextlib.suppress(ConnectionResetError):
            while (part := sock.recv(65536)):
                answer += part
        return Answer(answer)

    def test_get(self):
        self.serve()
        answer = self.get("/api/notices")
        self.assertEqual((answer.status, answer.headers["content-type"]), (200, "application/json"))
        self.assertEqual(json.loads(answer.body), {"v": 1, "notices": [], "problem": None})
        notice = self.store.post("todo", "Pay the bill", key="bill")
        self.assertEqual(json.loads(self.get("/api/notices").body)["notices"], [notice])
        self.assertEqual(self.get("/api/notices", auth=None).status, 401)
        self.assertEqual(self.fake.rounds, 0)  # no collecting for this

    def test_actions(self):
        self.serve()
        notice = self.store.post("todo", "Pay the bill", key="bill")
        until = notice["createdAt"] + 3_600_000
        for request, change in (
                ({"action": "snooze", "until": until}, {"snoozedUntil": until}),
                ({"action": "unsnooze"}, {"snoozedUntil": None}),
                ({"action": "done"}, {"status": "done"})):
            answer = self.act({"key": "bill", **request})
            data = json.loads(answer.body)
            self.assertEqual((answer.status, set(data)), (200, {"notice", "undoToken"}))
            self.assertEqual(data["notice"], data["notice"] | change)
        undo = {"key": "bill", "action": "undo", "undoToken": data["undoToken"]}
        self.assertEqual(json.loads(self.act(undo).body), {"notice": notice, "undoToken": None})
        again = self.act(undo)
        self.assertEqual(again.status, 409)
        self.assertIn("changed since", json.loads(again.body)["error"])
        self.assertEqual(self.act({"key": "x", "action": "done"}).status, 404)
        with self.store._locked():
            self.store.lock_timeout = 0.05
            self.assertEqual(self.act({"key": "bill", "action": "done"}).status, 503)

    def test_who_may_post(self):
        self.serve()
        self.store.post("todo", "Pay the bill", key="bill")
        good = {"key": "bill", "action": "done"}
        own = f"Origin: http://127.0.0.1:{self.port}"
        for status, options in (
                (401, {"auth": None}), (401, {"auth": "Bearer x"}),
                (403, {"extra": ["Origin: http://evil.example"]}),
                (403, {"extra": ["Origin: null"]}),
                (403, {"extra": [own, "Sec-Fetch-Site: same-site"]}),
                (403, {"extra": [own, "Sec-Fetch-Site: cross-site"]}),
                (403, {"extra": ["Sec-Fetch-Site: none"]}),
                (415, {"content_type": None}), (415, {"content_type": "text/plain"}),
                (415, {"extra": ["Content-Type: text/plain"]})):
            with self.subTest(status=status, options=options):
                self.assertEqual(self.act(good, **options).status, status)
        self.assertEqual(self.store.read()[0]["status"], "open")
        answer = self.get(self.PATH)
        self.assertEqual((answer.status, answer.headers["allow"]), (405, "POST"))
        self.assertEqual(self.get("/api/notices", method="POST").status, 405)
        self.assertEqual(self.act(good, extra=[own, "Sec-Fetch-Site: same-origin"],
                                  content_type="application/json; charset=utf-8").status, 200)

    def test_bad_bodies(self):
        self.serve()
        for body in (b"", b"{", b"\xff", b"[]", b"[" * 16_000, {}, {"key": 1, "action": "done"},
                     {"key": "k", "action": ["done"]}, {"key": "k", "action": "delete"}):
            with self.subTest(body=body):
                self.assertEqual(self.act(body).status, 400)
        self.assertEqual(self.act(b"{}", length="-1").status, 400)
        self.assertEqual(self.act(b"{}", extra=["Content-Length: 5"]).status, 400)
        self.assertEqual(self.act(b"{}", length=16 * 1024 + 1).status, 413)
        self.assertEqual(self.act(b" " * (16 * 1024)).status, 400)  # read, but not JSON
        self.assertEqual(self.act(b"{}", extra=["Transfer-Encoding: chunked"]).status, 411)
        self.assertEqual(self.get(self.PATH, method="POST",
                                  extra=["Content-Type: application/json"]).status, 411)
        self.assertEqual(self.log.getvalue(), "")

    def test_body_in_tiny_pieces_times_out(self):
        self.serve(request_timeout=0.3)
        sock = self.connect()
        sock.sendall(self.request_bytes(self.PATH, "POST", extra=[
            "Content-Type: application/json", "Content-Length: 16000"]))
        start = time.monotonic()
        with self.assertRaises(ConnectionError):
            while time.monotonic() - start < 5:
                sock.sendall(b" ")
                time.sleep(0.05)
        self.assertLess(time.monotonic() - start, 3)
        self.assertEqual(self.log.getvalue(), "")

    def test_events(self):
        self.serve(heartbeat=0.05)
        stream = self.stream()
        self.assertEqual(stream.wait_for("notices"), {"v": 1, "notices": [], "problem": None})
        notice = self.store.post("read", "Read it", "two\nlines")
        self.assertEqual(stream.wait_for("notices")["notices"], [notice])
        names = [stream.event()[0] for _ in range(5)]
        self.assertNotIn("notices", names)  # only when changed
        (self.state / "notices.json").write_text("{")
        self.assertIn("damaged", stream.wait_for("notices")["problem"])
        self.store.post("read", "Read it")
        self.assertIn("was kept", stream.wait_for("notices")["problem"])
        for kept in self.state.glob("notices.damaged-*"):
            kept.unlink()  # as the text says; notices.json itself stays the same
        self.assertIsNone(stream.wait_for("notices")["problem"])

    def test_works_while_the_collector_fails_or_hangs(self):
        self.serve()
        self.fake.error = OSError()
        stream = self.stream()
        self.assertLessEqual({"notices", "problem"}, {stream.event()[0] for _ in range(3)})
        self.fake.gate.clear()
        start = time.monotonic()
        self.store.post("read", "Read it")
        self.assertEqual(len(stream.wait_for("notices")["notices"]), 1)
        self.assertLess(time.monotonic() - start, 2)
        self.assertEqual(len(json.loads(self.get("/api/notices").body)["notices"]), 1)
        self.fake.gate.set()

    def test_file_is_watched_only_for_clients_and_read_once(self):
        self.serve(heartbeat=0.02)
        looks, reads = [], []
        signature, snapshot = self.store.signature, self.store.snapshot
        self.store.signature = lambda: looks.append(1) or signature()
        self.store.snapshot = lambda: reads.append(1) or snapshot()
        time.sleep(0.1)
        self.assertEqual(looks, [])
        streams = [self.stream() for _ in range(3)]
        for stream in streams:
            stream.wait_for("notices")
        self.eventually(lambda: len(looks) > 10)
        self.assertEqual(len(reads), 1)
        for stream in streams:
            stream.close()
        self.eventually(lambda: self.hub.streams == 0)
        count = len(looks)
        time.sleep(0.2)
        self.assertEqual(len(looks), count)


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
        self.assertIn("arrakeen.py open", started)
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
        for name in ("*", "", "a b", "http://desk", "desk:8787/", "user@desk"):
            self.assertEqual(self.run_once("serve", "--allow-host", name)[0], 2)


if __name__ == "__main__":
    unittest.main()
