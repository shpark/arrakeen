"""The local web server: one page, one snapshot, one event stream, and the notices.

Only notices can be changed. Nothing controls sessions."""

import hmac
import json
import re
import secrets
import select
import socket
import socketserver
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import NamedTuple

from arrakeen_app import notices
from arrakeen_app.state import use_link

INDEX = Path(__file__).resolve().parent.parent / "index.html"
FONTS = ("funnel-display", "funnel-sans", "geist-mono", "pretendard")  # the only other files that are served
MAX_REQUEST_BODY = 16 * 1024

COMMON_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Connection": "close",
}
CSP = ("default-src 'none'; script-src 'nonce-{0}'; style-src 'nonce-{0}'; connect-src 'self'; "
       "img-src 'self' data:; font-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def log(text):
    """Only fixed texts and exception types: never a URL, a header or content."""
    print(f"arrakeen: {text}", file=sys.stderr, flush=True)


# ---------- collecting ----------

class State(NamedTuple):
    version: int = 0           # grows when the snapshot changed (its time alone does not count)
    body: bytes | None = None  # the latest snapshot as JSON
    collected_at: int | None = None  # time of the last successful collection, epoch ms
    problem: str | None = None       # set while collecting fails


class Hub:
    """Runs the collector in one thread for all clients, only while somebody needs it."""

    def __init__(self, collector, interval=1.0, max_streams=16):
        self.collector = collector
        self.interval = interval
        self.max_streams = max_streams
        self.state = State()
        self.streams = 0
        self._content = None    # the last snapshot without its time, to notice changes
        self._rounds = 0        # finished collections, good or bad
        self._finished = None   # monotonic time of the last one
        self._wanted = False    # somebody waits in fresh()
        self._closed = False
        self._changed = threading.Condition()  # guards everything above

    def start(self):
        threading.Thread(target=self._run, name="collector", daemon=True).start()

    def close(self):
        with self._changed:
            self._closed = True
            self._changed.notify_all()

    def _run(self):
        while True:
            with self._changed:
                self._changed.wait_for(lambda: self.streams or self._wanted or self._closed)
                if self._closed:
                    return
                self._wanted = False
            self._collect()
            with self._changed:
                self._changed.wait_for(lambda: self._closed, self.interval)

    def _collect(self):
        old = self.state
        content = self._content
        try:
            self.collector.refresh()
            snapshot = self.collector.snapshot()
            body = json.dumps(snapshot, allow_nan=False).encode()
            content = json.dumps({**snapshot, "generatedAt": None})
            version = old.version + (content != self._content)
            new = State(version, body, snapshot["generatedAt"])
        except Exception as error:
            new = old._replace(problem=f"collecting failed ({type(error).__name__})")
            if new.problem != old.problem:
                log(new.problem)
        with self._changed:
            self.state, self._content = new, content
            self._rounds += 1
            self._finished = time.monotonic()
            self._changed.notify_all()

    def fresh(self, max_age=2, timeout=60):
        """The state after a recent collection. None if none finished in time."""
        with self._changed:
            if self._finished is None or time.monotonic() - self._finished > max_age:
                before = self._rounds
                self._wanted = True
                self._changed.notify_all()
                if not self._changed.wait_for(lambda: self._rounds > before, timeout):
                    return None
            return self.state

    def join(self):
        """Count a stream in. False when there are too many."""
        with self._changed:
            if self.streams >= self.max_streams:
                return False
            self.streams += 1
            self._changed.notify_all()
            return True

    def leave(self):
        with self._changed:
            self.streams -= 1

    def wait_for_news(self, seen, timeout):
        """The current state, as soon as it differs from `seen` or after the timeout."""
        with self._changed:
            self._changed.wait_for(lambda: (self.state.version, self.state.problem)
                                   != (seen.version, seen.problem), timeout)
            return self.state


# ---------- notices ----------

class NoticeFeed:
    """The notices as JSON for all clients. Reads the file only after it changed."""

    def __init__(self, store):
        self.store = store
        self._seen = None    # the file's signature when it was last read
        self._body = None
        self._lock = threading.Lock()

    def body(self):
        with self._lock:
            # Taken before reading: a change in between is noticed the next time.
            signature = self.store.signature()
            if self._body is None or signature != self._seen:
                self._body = json.dumps(self.store.snapshot()).encode()
                self._seen = signature
            return self._body


# ---------- HTTP ----------

class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_port = False  # a second server on the same port must fail
    request_queue_size = 32

    def __init__(self, port, token, hub, heartbeat=5.0, request_timeout=10.0,
                 max_connections=64, store=None, allow_hosts=(), folder=None):
        self.max_connections = max_connections
        self._deadlines = {}  # open connection -> when its request must have arrived
        self._lock = threading.Lock()
        self.token = token
        self.folder = folder  # where the one-time links are
        self.hub = hub
        self.store = store or notices.Store(notices.default_folder(), report=log)
        self.feed = NoticeFeed(self.store)
        self.heartbeat = heartbeat
        self.request_timeout = request_timeout
        super().__init__(("127.0.0.1", port), Handler)
        self.port = self.server_address[1]
        self.hosts = {f"127.0.0.1:{self.port}", f"localhost:{self.port}", *allow_hosts}
        self.origins = {f"http://{host}" for host in self.hosts}

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)  # HTTPServer would also do a DNS lookup

    def process_request(self, request, client_address):
        with self._lock:
            full = len(self._deadlines) >= self.max_connections
            if not full:
                self._deadlines[request] = time.monotonic() + self.request_timeout
        if full:  # without a cap, idle connections could use up all file descriptors
            self.shutdown_request(request)
        else:
            super().process_request(request, client_address)

    def shutdown_request(self, request):
        with self._lock:
            self._deadlines.pop(request, None)
        super().shutdown_request(request)

    def expect_more(self, request, more):
        """Start the time limit for a request body, or end the limit: the request is complete."""
        with self._lock:
            self._deadlines[request] = (time.monotonic() + self.request_timeout if more
                                        else float("inf"))

    def service_actions(self):
        """Called at least twice a second. Cuts off clients that send their request in tiny
        pieces: the socket timeout alone starts again with every byte."""
        with self._lock:
            for request, deadline in self._deadlines.items():
                if time.monotonic() > deadline:
                    try:
                        request.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass  # already gone

    def handle_error(self, request, client_address):
        error = sys.exception()
        if not isinstance(error, (ConnectionError, TimeoutError)):
            log(f"a connection failed ({type(error).__name__})")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    default_request_version = "HTTP/1.0"  # HTTP/0.9 answers would have no headers

    def setup(self):
        self.timeout = self.server.request_timeout  # for every single read and write
        self.answered = False
        super().setup()

    def __getattr__(self, name):
        # The base class looks up do_GET, do_POST and so on: all methods take the same way.
        if name.startswith("do_"):
            return self.dispatch
        raise AttributeError(name)

    def dispatch(self):
        self.server.expect_more(self.connection, False)
        try:
            path = self.path.partition("?")[0]
            refusal = self.refusal(path)
            methods = methods_of(path)
            if refusal:
                self.send_error(refusal)
            elif self.command in methods:
                methods[self.command](self)
            elif self.command == "GET" and not methods:
                self.send_error(404)
            else:
                self.send_error(405)
        except (ConnectionError, TimeoutError):
            self.close_connection = True  # the client is gone or too slow
        except Exception as error:
            log(f"a request failed ({type(error).__name__})")
            self.close_connection = True
            if not self.answered:
                self.send_error(500)

    def refusal(self, path):
        """The status code that refuses this request, or None."""
        if len(self.requestline.split()) == 2:
            return 400  # HTTP/0.9 has no headers, so no Host to check
        if self.headers.defects:
            return 400  # the parser stops at a malformed line, so a second Host could hide there
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1 or hosts[0] not in self.server.hosts:
            return 403  # also stops DNS rebinding
        if any(o not in self.server.origins for o in self.headers.get_all("Origin", [])):
            return 403
        if path == "/api" or path.startswith("/api/"):
            sites = self.headers.get_all("Sec-Fetch-Site", [])
            if any(site.strip().lower() == "cross-site" for site in sites):
                return 403
            if self.command == "POST" and any(site != "same-origin" for site in sites):
                return 403
            if self.server.token is None:  # serve --no-token
                return None
            given = self.headers.get_all("Authorization", [])
            expected = f"Bearer {self.server.token}".encode()
            if len(given) != 1 or not hmac.compare_digest(given[0].encode(), expected):
                return 401
        return None

    # ----- answers -----

    def start_answer(self, status, content_type, headers=None):
        self.answered = True
        self.send_response_only(status)  # send_response would add a Server header
        for name, value in {**COMMON_HEADERS, "Content-Type": content_type,
                            **(headers or {})}.items():
            self.send_header(name, value)
        self.end_headers()

    def answer(self, status, content_type, body, headers=None):
        self.start_answer(status, content_type,
                          {"Content-Length": str(len(body)), **(headers or {})})
        if self.command != "HEAD":
            self.wfile.write(body)

    def answer_json(self, status, body, headers=None):
        self.answer(status, "application/json", body, headers)

    def answer_problem(self, status, text):
        self.answer_json(status, json.dumps({"error": text}).encode())

    def send_error(self, code, message=None, explain=None):
        """Also called by the base class for broken requests. Its texts can quote the request."""
        phrase = self.responses.get(code, ("Error",))[0]
        headers = {}
        if code == 401:
            headers["WWW-Authenticate"] = "Bearer"
        elif code == 405:
            headers["Allow"] = ", ".join(methods_of(self.path.partition("?")[0]) or ["GET"])
        self.answer_json(code, json.dumps({"error": phrase}).encode(), headers)

    def log_message(self, *args):
        pass

    # ----- routes -----

    def get_index(self):
        nonce = secrets.token_urlsafe(16)
        page = INDEX.read_text(encoding="utf-8").replace("__NONCE__", nonce)
        if self.server.token is None:
            page = page.replace('<html lang="en">', '<html lang="en" data-open>', 1)
        self.answer(200, "text/html; charset=utf-8", page.encode(),
                    {"Content-Security-Policy": CSP.format(nonce)})

    def get_link(self):
        """The one-time link of `arrakeen.py open` leads to the page with the token, any other to the page without."""
        code = self.path.partition("?")[0].removeprefix("/open/")
        right = self.server.folder is not None and use_link(self.server.folder, code)
        self.answer(302, "text/plain", b"", {
            "Location": f"/#token={self.server.token}" if right and self.server.token else "/"})

    def get_font(self):
        name = self.path.partition("?")[0].lstrip("/")  # one of the exact paths in ROUTES
        self.answer(200, "font/woff2", (INDEX.parent / name).read_bytes())

    def get_snapshot(self):
        state = self.server.hub.fresh()
        if state is None or state.problem:
            self.send_error(503)
        else:
            self.answer_json(200, state.body)

    def get_notices(self):
        self.answer_json(200, self.server.feed.body())

    def post_notice_action(self):
        request = self.read_json()
        if request is None:
            return
        key, action = request.get("key"), request.get("action")
        if not isinstance(key, str) or not isinstance(action, str):
            self.answer_problem(400, "`key` and `action` must be strings.")
            return
        try:
            notice, token = self.server.store.act(key, action, request.get("until"),
                                                  request.get("undoToken"))
        except notices.NoticeError as error:
            self.answer_problem(NOTICE_ERRORS[error.reason], str(error))
            return
        self.answer_json(200, json.dumps({"notice": notice, "undoToken": token}).encode())

    def read_json(self):
        """The JSON object in the request body. None when the request was refused."""
        types = self.headers.get_all("Content-Type", [])
        lengths = self.headers.get_all("Content-Length", [])
        if len(types) != 1 or types[0].partition(";")[0].strip().lower() != "application/json":
            self.send_error(415)
        elif "Transfer-Encoding" in self.headers or not lengths:
            self.send_error(411)
        elif len(lengths) != 1 or not re.fullmatch("[0-9]{1,18}", lengths[0]):
            self.send_error(400)
        elif int(lengths[0]) > MAX_REQUEST_BODY:
            self.send_error(413)
        else:
            self.server.expect_more(self.connection, True)
            body = self.rfile.read(int(lengths[0]))
            self.server.expect_more(self.connection, False)
            try:
                data = json.loads(body) if len(body) == int(lengths[0]) else None
            except (ValueError, RecursionError):
                data = None
            if isinstance(data, dict):
                return data
            self.send_error(400)
        return None

    def get_events(self):
        """Events: `snapshot` (also after a problem ended), `problem`, `notices`, `heartbeat`."""
        hub = self.server.hub
        if not hub.join():
            self.send_error(503)
            return
        try:
            self.start_answer(200, "text/event-stream")
            seen = State()
            state = hub.state
            seen_notices = None
            next_heartbeat = 0
            while not self.client_left():
                recovered = seen.problem and not state.problem
                if state.version != seen.version or recovered:
                    self.send_event("snapshot", state.body)
                if state.problem and state.problem != seen.problem:
                    self.send_event("problem", json.dumps({"message": state.problem}).encode())
                # Looked at once a second at least, whatever the collector does.
                current_notices = self.server.feed.body()
                if current_notices != seen_notices:
                    self.send_event("notices", current_notices)
                    seen_notices = current_notices
                if time.monotonic() >= next_heartbeat:
                    # Sent by this thread, so it keeps coming when the collector hangs.
                    times = {"at": int(time.time() * 1000), "collectedAt": hub.state.collected_at}
                    self.send_event("heartbeat", json.dumps(times).encode())
                    next_heartbeat = time.monotonic() + self.server.heartbeat
                seen = state
                pause = min(1, max(0, next_heartbeat - time.monotonic()))
                state = hub.wait_for_news(seen, pause)
        finally:
            hub.leave()

    def send_event(self, name, data):
        self.wfile.write(b"event: %s\ndata: %s\n\n" % (name.encode(), data))

    def client_left(self):
        poll = select.poll()
        poll.register(self.connection, select.POLLIN)
        return bool(poll.poll(0)) and self.connection.recv(1, socket.MSG_PEEK) == b""


# path -> method -> handler. The checks in Handler.refusal come first for every route,
# and everything under /api/ needs the token.
ROUTES = {
    "/": {"GET": Handler.get_index},
    "/api/snapshot": {"GET": Handler.get_snapshot},
    "/api/events": {"GET": Handler.get_events},
    "/api/notices": {"GET": Handler.get_notices},
    "/api/notices/action": {"POST": Handler.post_notice_action},
    **{f"/fonts/{name}.woff2": {"GET": Handler.get_font} for name in FONTS},
}


def methods_of(path):
    return {"GET": Handler.get_link} if path.startswith("/open/") else ROUTES.get(path, {})


NOTICE_ERRORS = {"refused": 400, "unknown": 404, "conflict": 409, "unavailable": 503}
