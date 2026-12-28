"""Notices: things the user must do or read themselves, posted by agents and shown in the page.

Many processes write notices.json. A lock on a separate file guards every change, and each change
replaces the whole file at once, so readers need no lock and never see half a file.
"""

import contextlib
import fcntl
import hashlib
import json
import os
import random
import re
import secrets
import stat
import tempfile
import time
import unicodedata
from pathlib import Path
from urllib.parse import unquote, urlsplit

from arrakeen_app import state
from arrakeen_app.mask import mask

FILE = "notices.json"
LOCK = "notices.lock"
TEMPORARY = ".notices-"
KEPT_ASIDE = "notices.damaged-"

KINDS = ("todo", "read")
PRIORITIES = ("high", "normal", "low")
ACTIONS = ("done", "reopen", "snooze", "unsnooze", "undo")
MAX_TITLE = 200
MAX_BODY = 4000
MAX_SOURCE = 100
MAX_LINKS = 5
MAX_LINK = 2000
MAX_NOTICES = 1000
DAY = 24 * 3600 * 1000
KEEP_DONE = 30 * DAY
MAX_SNOOZE = 366 * DAY

_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,99}")
# No login part, no backslash (browsers read it as a slash), an ASCII host.
_LINK = re.compile(r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?(?:[/?#][^\s\\]*)?", re.I)
# What makes a repeated post different. The source is left out: another session may repeat it.
_CONTENT = ("kind", "title", "body", "priority", "links")


class NoticeError(Exception):
    """The message is one line for the user or the agent. `reason` is one of
    refused (bad input), unknown (no such key), conflict (not possible now), unavailable."""

    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


def default_folder():
    """The state folder, also when the server is not running."""
    claude_dir = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    return state.state_dir(claude_dir)


def now_ms():
    return int(time.time() * 1000)


class Store:
    def __init__(self, folder, report=lambda text: None, clock=now_ms, lock_timeout=10):
        self.path = Path(folder) / FILE
        self.report = report  # called with a text when a damaged file was put aside
        self.clock = clock
        self.lock_timeout = lock_timeout

    # ----- reading, without the lock -----

    def read(self):
        """The notices without internal fields. Raises NoticeError when the file is unusable."""
        try:
            notices = _keep_recent(self._load(), self.clock())
        except _Damaged:
            raise NoticeError("unavailable", f"{FILE} in the state folder is damaged. "
                              "The next post keeps it under another name and starts a new one."
                              ) from None
        return [_public(n) for n in notices]

    def snapshot(self):
        """What the page gets. Never raises for a bad file: the problem is part of the answer."""
        notices = []
        try:
            notices = self.read()
            problem = self.kept_aside()
        except NoticeError as error:
            problem = str(error)
        return {"v": 1, "notices": notices, "problem": problem}

    def kept_aside(self):
        """A text about damaged files that were put aside, or None."""
        names = sorted(p.name for p in self.path.parent.glob(KEPT_ASIDE + "*"))
        if not names:
            return None
        return (f"A damaged notices file was kept as {names[-1]} in the state folder. "
                "Delete it when you no longer need it.")

    def signature(self):
        """Changes whenever the answer of snapshot() may change. Two stat calls."""
        def look(path):
            try:
                st = os.stat(path, follow_symlinks=False)
            except OSError:
                return None
            # The change time also covers new access rights.
            return st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns

        # The folder changes when a damaged file that was put aside is deleted.
        return look(self.path), look(self.path.parent)

    # ----- changes -----

    def post(self, kind, title, body="", key=None, priority="normal", links=(), source=""):
        """Add a notice, or update the one with the same key. Returns the notice."""
        content = _check_content(kind, title, body, priority, links)
        source = _text("source", source, MAX_SOURCE)
        key = _derive_key(kind, content["title"]) if key is None else _check_key(key)
        with self._change() as (notices, now):
            notice = _find(notices, key)
            if notice is None:
                _make_room(notices)
                notice = {"key": key, **content, "source": source, "createdAt": now,
                          "updatedAt": now, "count": 1, "status": "open", "doneAt": None,
                          "snoozedUntil": None, "undo": None}
                notices.append(notice)
                return _public(notice)
            if any(notice[name] != content[name] for name in _CONTENT):
                raised = content["priority"] == "high" != notice["priority"]
                if notice["status"] == "done" or raised:
                    notice["snoozedUntil"] = None
                notice.update(content, status="open", doneAt=None, updatedAt=now)
            notice.update(source=source, count=notice["count"] + 1, undo=None)
            return _public(notice)

    def act(self, key, action, until=None, undo_token=None):
        """A step of the user. Returns the notice and a token that undoes the step
        (None when nothing changed, and after an undo)."""
        if action not in ACTIONS:
            raise NoticeError("refused", f"The action must be one of: {', '.join(ACTIONS)}.")
        with self._change() as (notices, now):
            notice = _find(notices, key)
            if notice is None:
                raise NoticeError("unknown", "There is no notice with this key.")
            if action == "undo":
                undo = notice["undo"]
                if not undo or undo["token"] != undo_token:
                    raise NoticeError("conflict", "This can no longer be undone: "
                                      "the notice has changed since.")
                notice.update(undo["before"], undo=None)
                return _public(notice), None
            before = {name: notice[name] for name in ("status", "doneAt", "snoozedUntil")}
            after = _step(notice, action, until, now)
            if after == before:
                return _public(notice), None
            token = secrets.token_urlsafe(12)
            notice.update(after, undo={"token": token, "before": before})
            return _public(notice), token

    @contextlib.contextmanager
    def _change(self):
        """Read, let the caller change the list, write. Nothing is written after an exception."""
        try:
            with self._locked():
                now = self.clock()  # inside the lock, so times follow the order of the writes
                try:
                    old = self._load()
                except _Damaged:
                    self._put_aside(now)
                    old = []
                notices = _keep_recent(old, now)
                yield notices, now
                self._write(notices)
        except OSError as error:
            raise _unavailable("write", error) from None

    @contextlib.contextmanager
    def _locked(self):
        fd = os.open(self.path.with_name(LOCK), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            deadline = time.monotonic() + self.lock_timeout
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() > deadline:
                        raise NoticeError(
                            "unavailable", "Another process keeps the notices locked for more "
                            f"than {self.lock_timeout:g} seconds. Nothing was changed. "
                            "Try again later.") from None
                    time.sleep(random.uniform(0.002, 0.02))
            yield
        finally:
            os.close(fd)  # also ends the lock

    def _load(self):
        """The list as stored. [] without a file, _Damaged when it makes no sense."""
        try:
            # O_NONBLOCK: opening a pipe must not hang.
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return []
        except OSError as error:
            raise _unavailable("read", error) from None
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise NoticeError("unavailable", f"{FILE} is not a regular file.")
            with open(fd, "rb", closefd=False) as f:
                raw = f.read()
        except OSError as error:
            raise _unavailable("read", error) from None
        finally:
            os.close(fd)
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            raise _Damaged from None
        if not (isinstance(data, dict) and data.get("v") == 1
                and isinstance(data.get("notices"), list) and all(map(_valid, data["notices"]))):
            raise _Damaged
        return data["notices"]

    def _write(self, notices):
        # Temporary files exist only under the lock, so any other one is left from a crash.
        for orphan in self.path.parent.glob(TEMPORARY + "*"):
            orphan.unlink(missing_ok=True)
        body = json.dumps({"v": 1, "notices": notices}, ensure_ascii=False).encode()
        fd, temporary = tempfile.mkstemp(prefix=TEMPORARY, dir=self.path.parent)  # mode 0600
        try:
            with open(fd, "wb") as f:
                f.write(body)
                f.flush()
                os.fsync(fd)
            os.replace(temporary, self.path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
            raise
        folder = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)

    def _put_aside(self, now):
        while (target := self.path.with_name(f"{KEPT_ASIDE}{now}.json")).exists():
            now += 1
        os.rename(self.path, target)
        self.report(f"{FILE} was damaged and is kept as {target.name} in the state folder")


class _Damaged(Exception):
    pass


def _unavailable(verb, error):
    return NoticeError("unavailable", f"Cannot {verb} the notices: "
                       f"{error.strerror or type(error).__name__}.")


# ---------- the list ----------

def _public(notice):
    return {name: value for name, value in notice.items() if name != "undo"}


def _find(notices, key):
    return next((n for n in notices if n["key"] == key), None)


def _keep_recent(notices, now):
    return [n for n in notices if n["status"] != "done" or n["doneAt"] > now - KEEP_DONE]


def _make_room(notices):
    """Before adding one: the notices that were done first go, open ones never."""
    done = sorted((n for n in notices if n["status"] == "done"), key=lambda n: n["doneAt"])
    while len(notices) >= MAX_NOTICES:
        if not done:
            raise NoticeError("unavailable", f"There are already {MAX_NOTICES} open notices. "
                              "Close some first: notices.py done KEY")
        notices.remove(done.pop(0))


def _step(notice, action, until, now):
    """The new status, doneAt and snoozedUntil."""
    done = notice["status"] == "done"
    if action == "done":
        return {"status": "done", "doneAt": notice["doneAt"] if done else now,
                "snoozedUntil": None}
    if action == "reopen":
        return {"status": "open", "doneAt": None,
                "snoozedUntil": None if done else notice["snoozedUntil"]}
    if done:
        raise NoticeError("conflict", "This notice is done. Reopen it first.")
    if action == "snooze" and not (type(until) is int and now < until <= now + MAX_SNOOZE):
        raise NoticeError("refused", "`until` must be a time in epoch milliseconds, "
                          "in the future and within a year.")
    return {"status": "open", "doneAt": None,
            "snoozedUntil": until if action == "snooze" else None}


def _valid(n):
    def text(value):
        value.encode()  # half a character could be neither written nor printed
        return True

    def time_or_none(value):
        return value is None or type(value) is int

    try:
        undo = n["undo"]
        return (all(text(n[name]) for name in ("key", "title", "body", "source"))
                and n["kind"] in KINDS and n["priority"] in PRIORITIES
                and all(_LINK.fullmatch(link) for link in n["links"])
                and all(type(n[name]) is int for name in ("createdAt", "updatedAt", "count"))
                and time_or_none(n["snoozedUntil"])
                and (n["status"], type(n["doneAt"])) in (("open", type(None)), ("done", int))
                and (undo is None or isinstance(undo["token"], str)
                     and set(undo["before"]) == {"status", "doneAt", "snoozedUntil"}))
    except (KeyError, TypeError, AttributeError, UnicodeEncodeError):
        return False


# ---------- checking what is posted ----------

def _check_content(kind, title, body, priority, links):
    if kind not in KINDS:
        raise NoticeError("refused", f"The kind must be one of: {', '.join(KINDS)}.")
    if priority not in PRIORITIES:
        raise NoticeError("refused", f"The priority must be one of: {', '.join(PRIORITIES)}.")
    title = _text("title", title, MAX_TITLE)
    if not title:
        raise NoticeError("refused", "The title is empty.")
    links = list(dict.fromkeys(links))
    if len(links) > MAX_LINKS:
        raise NoticeError("refused", f"At most {MAX_LINKS} links are allowed.")
    for link in links:
        _check_link(link)
    return {"kind": kind, "title": title, "body": _text("body", body, MAX_BODY, lines=True),
            "priority": priority, "links": links}


def _text(name, text, limit, lines=False):
    text = _clean(text, lines)
    # Refused rather than cut: the end of a cut text would be lost unnoticed.
    if len(text) <= limit:
        text = mask(text)
    if len(text) > limit:
        raise NoticeError("refused", f"The {name} is too long: {len(text)} characters, "
                          f"at most {limit} are allowed.")
    return text


def _clean(text, lines):
    """Without control characters, invisible direction marks and broken characters."""
    text = re.sub("\r\n?|[\x0b\x0c\x85\u2028\u2029]", "\n", text)
    if not lines:
        text = re.sub(r"\s+", " ", text)
    text = "".join(c for c in text if c in "\n\t"
                   or unicodedata.category(c) not in ("Cc", "Cs")
                   and c not in "\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
    return text.strip()


def _check_link(link):
    # The message does not repeat the link: it may hold a secret.
    if not link.lower().startswith("https://"):
        raise NoticeError("refused", "Only https:// links are allowed. "
                          "Put any other address or a file path into the body.")
    if len(link) > MAX_LINK or not link.isprintable() or not _LINK.fullmatch(link):
        raise NoticeError("refused", "A link is not a plain https address (no spaces, no login, "
                          f"at most {MAX_LINK} characters).")
    try:
        urlsplit(link).port
    except ValueError:
        raise NoticeError("refused", "A link has an impossible port number.") from None
    plain = unquote(link)  # an address inside the address is usually encoded
    if mask(link) != link or mask(plain) != plain:
        raise NoticeError("refused", "A link contains something that looks like a secret. Leave "
                          "the link out and say in the body where the user finds the page.")


def _check_key(key):
    if not _KEY.fullmatch(key):
        raise NoticeError("refused", "A key has 1 to 100 characters: letters, digits and "
                          ". _ : / @ - (the first one a letter or digit).")
    if mask(key) != key:
        raise NoticeError("refused", "The key looks like a secret. Choose a descriptive one.")
    return key


def _derive_key(kind, title):
    title = unicodedata.normalize("NFKC", title).casefold()
    title = " ".join(title.split()).rstrip(" .,:;!?…")
    slug = re.sub("[^a-z0-9]+", "-", title)[:40].strip("-")
    digest = hashlib.sha256(title.encode()).hexdigest()[:12]
    return "-".join(part for part in (kind, slug, digest) if part)
