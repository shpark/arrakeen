import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from arrakeen_app import agy
from arrakeen_app.agy import AgyReader, Table
from arrakeen_app.collector import Collector
from arrakeen_app.machine import PAGE, TICKS, Machine
from test_machine import FakeProc

NOW = 1_800_000_000_000
SECOND = 1000
MINUTE = 60 * SECOND
HOUR = 60 * MINUTE
UPTIME = 1_000_000  # seconds
# Built from pieces so that secret scanners do not report this file.
SECRET = "sk-" + "ant-" + "api03-" + "Zz9" * 12
IDLE, RUNNING = "CASCADE_RUN_STATUS_IDLE", "CASCADE_RUN_STATUS_RUNNING"
FIELDS = {"id", "program", "pid", "name", "kind", "status", "statusDetail", "statusSince", "model",
          "cwd", "contextTokens", "outputTokens60m", "tool", "lastPrompt", "lastReply", "prs",
          "cpuPct", "memBytes", "startedAt", "lastActivityAt", "version"}
CREATE = """create table conversation_summaries (conversation_id text primary key,
    title text not null default "", preview text not null default "", raw_summary blob,
    last_modified_time datetime not null, workspace_uris text not null,
    status text not null default "", agent_name text not null default "",
    parent_conversation_id text not null default "", not_fully_idle numeric not null default 0,
    non_top_level numeric not null default 0, has_waiting_steps numeric not null default 0)"""


def uid(n):
    return f"{n:08x}-aaaa-4bbb-8ccc-{n:012x}"


ONE, TWO, THREE, FOUR = map(uid, (1, 2, 3, 4))


def iso(at):
    return datetime.fromtimestamp(at // 1000, timezone.utc).isoformat().replace("+00:00", "Z")


def row(step, kind, at, content=None, status="DONE", **extra):
    content = {} if content is None else {"content": content}
    return {"step_index": step, "source": "MODEL", "type": kind, "status": status,
            "created_at": iso(at), **content, **extra}


def asked(step, at, text="hello"):
    return row(step, "USER_INPUT", at, f"<USER_REQUEST>\n{text}\n</USER_REQUEST>\n"
               "<ADDITIONAL_METADATA>\nThe current local time is: now.\n</ADDITIONAL_METADATA>")


def call(name, **arguments):
    return {"name": name, "args": {k: json.dumps(v) for k, v in arguments.items()}}


def answer(step, at, text=None, *calls, tokens=10, **extra):
    calls = {"tool_calls": list(calls)} if calls else {}
    return row(step, "PLANNER_RESPONSE", at, text, **{
        "model": "gemini-test-low", "input_tokens": 100, "cache_read_tokens": 1000,
        "output_tokens": tokens, **calls, **extra})


def result(step, at, end=None, status="DONE", text="ok"):
    completed = f"Completed At: {iso(end or at)}\n" if status != "RUNNING" else ""
    return row(step, "GENERIC", at, f"Created At: {iso(at)}\n{completed}{text}", status)


def notice(step, at, sender="system", text="Task finished"):
    return row(step, "SYSTEM_MESSAGE", at, "The following is a <SYSTEM_MESSAGE> not actually sent "
               f"by the user.\n\n<SYSTEM_MESSAGE>\n[Message] timestamp=x sender={sender} "
               f"priority=MESSAGE_PRIORITY_HIGH content={text}\n</SYSTEM_MESSAGE>")


class AgyCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()
        self.home = self.folder / "agy"
        for name in ("brain", "presence", "conversations", "daemon", "log"):
            (self.home / name).mkdir(parents=True)
        (self.folder / "proc").mkdir()
        self.proc = FakeProc(self.folder / "proc")
        self.proc.system(UPTIME, 0, 0)
        self.machine = Machine(self.proc.root)
        self.now = NOW
        self.warnings = []
        self.restart()

    def restart(self):
        self.reader = AgyReader(self.home, self.machine, self.warn)

    def warn(self, text, error=None):
        self.warnings.append(text)

    # ----- an invented agy -----

    def process(self, pid, *held, age=HOUR, name="/opt/bin/agy", daemon=False, version="1.2.3"):
        """An agy process that holds the files of these conversations open."""
        self.proc.process(pid, start=int((UPTIME - age / 1000) * TICKS), pages=pid)
        folder = self.proc.root / str(pid)
        (folder / "cmdline").write_bytes(name.encode() + b"\0serve\0")
        shutil.rmtree(folder / "fd", ignore_errors=True)
        (folder / "fd").mkdir()
        (folder / "cwd").unlink(missing_ok=True)
        (folder / "cwd").symlink_to("/work/from-proc")
        log = self.home / f"log/cli-2026_{pid}.log"
        log.write_text(f"I0101 server.go:1] Language server version: {version}\nprivate line\n")
        links = [log, "/dev/null", "socket:[1]", "/elsewhere/presence/x.lock", *held]
        if daemon:
            links.append(self.home / "daemon/cli-server.lock")
        for i, link in enumerate(links):
            (folder / "fd" / str(i)).symlink_to(link)

    def shown(self, key):
        path = self.home / f"presence/{key}.lock"
        path.touch()
        return path

    def open_db(self, key):
        return self.home / f"conversations/{key}.db"

    def write(self, key, *rows, at=NOW, mode="a", presence=True):
        """Add rows to a transcript. `at` is the time of the write."""
        if presence:
            self.shown(key)
        path = self.home / "brain" / key / ".system_generated/logs/transcript.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, mode) as f:
            for r in rows:
                f.write(r if isinstance(r, str) else json.dumps(r) + "\n")
        os.utime(path, (at / 1000, at / 1000))
        return path

    def table(self, *rows):
        """Replace the summaries. A row is (id, status, time) or (id, status, time, columns)."""
        path = self.home / "conversation_summaries.db"
        path.unlink(missing_ok=True)
        db = sqlite3.connect(path)
        db.execute(CREATE)
        for key, status, at, *more in rows:
            self.put(db, key, status, at, **(more[0] if more else {}))
        db.commit()
        db.close()
        return path

    @staticmethod
    def put(db, key, status, at, **columns):
        when = (datetime.fromtimestamp(at / 1000, timezone.utc).isoformat(" ") if at
                else "0001-01-01 00:00:00+00:00")
        columns = {"conversation_id": key, "status": status, "last_modified_time": when,
                   "workspace_uris": '["file:///work/demo%20one"]', **columns}
        db.execute(f"insert or replace into conversation_summaries ({', '.join(columns)}) "
                   f"values ({', '.join('?' * len(columns))})", list(columns.values()))

    def subagent(self, parent, child, name="Counter", kind="self", content=None):
        path = self.home / "brain" / parent / f".system_generated/subagents/{child}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(content or {
            "conversationId": child, "state": "SUBAGENT_STATE_ALIVE",
            "subagentDescriptor": {"typeName": kind, "role": name}}))

    def log(self, key, step, *lines):
        path = self.home / "brain" / key / f".system_generated/tasks/task-{step}.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a") as f:
            f.write("".join(lines))

    # ----- reading -----

    def read(self):
        self.machine.sample()
        self.warnings.clear()
        found = self.reader.read(self.now)
        json.dumps(found, allow_nan=False)
        self.assertEqual(set(found["activity"]), {s["id"] for s in found["sessions"]})
        for session in found["sessions"]:
            self.assertEqual(set(session), FIELDS)
        return found

    def session(self, key=ONE):
        return next((s for s in self.read()["sessions"] if s["id"] == key), None)

    def state(self, key=ONE):
        session = self.session(key)
        return session and (session["status"], session["statusDetail"], session["statusSince"])

    def tree(self):
        return {str(p): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                for p in sorted(self.home.rglob("*"))}


class StatusTest(AgyCase):
    def test_every_state(self):
        shell, question = call("run_command"), call("ask_question")
        turn, modified = NOW - 60 * SECOND, NOW - 20 * SECOND
        for status, columns, calls, expected in (
                (RUNNING, {"not_fully_idle": 1}, [], ("working", None, turn)),
                ("CASCADE_RUN_STATUS_BUSY", {}, [], ("working", None, turn)),
                ("CASCADE_RUN_STATUS_CANCELING", {}, [], ("working", None, turn)),
                (IDLE, {}, [], ("idle", None, modified)),
                (IDLE, {"not_fully_idle": 1}, [], ("idle", None, modified)),
                (RUNNING, {"has_waiting_steps": 1}, [shell],
                 ("waiting", "permission prompt", modified)),
                (RUNNING, {"has_waiting_steps": 1}, [question],
                 ("waiting", "input needed", modified)),
                (RUNNING, {"has_waiting_steps": 1}, [shell, question], ("waiting", None, modified)),
                (RUNNING, {"has_waiting_steps": 1}, [], ("waiting", None, modified))):
            with self.subTest(status=status, columns=columns, calls=len(calls)):
                self.process(100, self.shown(ONE))
                self.write(ONE, asked(0, turn), answer(1, turn, None, *calls or [shell]),
                           *([] if calls else [result(2, turn + SECOND)]),
                           at=turn + SECOND, mode="w")
                self.table((ONE, status, modified, columns))
                self.restart()
                self.assertEqual(self.state(), expected)
                self.assertEqual(self.warnings, [])

    def test_unknown_status(self):
        self.process(100, self.shown(ONE))
        self.table((ONE, "SECRETWORD", NOW - 5))
        self.assertEqual(self.state()[0], "idle")
        self.assertEqual(self.warnings, ["unknown agy session status, shown as idle"])

    def test_the_table_is_behind(self):
        self.process(100, self.shown(ONE))
        self.write(ONE, asked(0, NOW - 2 * SECOND), at=NOW - 2 * SECOND)
        self.table()
        self.assertEqual(self.state(), ("working", None, NOW - 2 * SECOND))
        self.table((ONE, IDLE, NOW - MINUTE))
        self.assertEqual(self.state()[0], "working")
        self.table((ONE, IDLE, NOW - SECOND))  # interrupted before the first output
        self.assertEqual(self.state(), ("idle", None, NOW - SECOND))
        self.table((ONE, IDLE, NOW - MINUTE))
        self.now += MINUTE  # by now the table must know
        self.assertEqual(self.state()[0], "idle")
        self.assertEqual(self.warnings, [])

    def test_the_end_of_a_turn_reaches_the_table_later(self):
        began, ended = NOW - 90 * SECOND, NOW - SECOND
        self.process(100, self.shown(ONE))
        self.write(ONE, asked(0, began), answer(1, ended, "done"), at=ended)
        self.table((ONE, RUNNING, NOW))
        self.assertEqual(self.state(), ("working", None, began))
        self.table((ONE, RUNNING, NOW + MINUTE))  # another turn, not in the transcript yet
        self.assertEqual(self.state(), ("working", None, NOW + MINUTE))

    def test_session_without_a_prompt(self):
        self.process(100, self.shown(ONE))
        self.table((ONE, IDLE, None))
        session = self.session()
        self.assertEqual((session["status"], session["statusSince"], session["startedAt"],
                          session["lastActivityAt"]), ("idle", None, None, None))
        self.assertEqual(session["cwd"], "/work/demo one")
        self.process(100)  # closed again: there was no conversation
        self.assertIsNone(self.session())

    def test_without_the_table(self):
        self.process(100, self.shown(ONE), self.shown(TWO))
        self.write(ONE, asked(0, NOW - MINUTE), answer(1, NOW - MINUTE, None, call("run_command")),
                   at=NOW - MINUTE)
        self.write(TWO, asked(0, NOW - MINUTE, "first words"), answer(1, NOW - MINUTE, "bye"),
                   at=NOW - 50 * SECOND)
        self.write(THREE, asked(0, NOW - MINUTE), presence=False)  # whatever it is, no session
        path = self.home / "conversation_summaries.db"

        def missing():
            path.unlink(missing_ok=True)

        def garbage():
            path.write_bytes(b"nonsense" * 1000)

        def other_columns():
            missing()
            db = sqlite3.connect(path)
            db.execute("create table conversation_summaries (conversation_id text)")
            db.commit()
            db.close()

        def directory():
            missing()
            path.mkdir()

        for break_it, table_warnings in ((missing, 0), (garbage, 1), (other_columns, 1),
                                         (directory, 0)):
            with self.subTest(break_it.__name__):
                break_it()
                self.restart()
                found = {s["id"]: s for s in self.read()["sessions"]}
                self.assertEqual({k: s["status"] for k, s in found.items()},
                                 {ONE: "working", TWO: "idle"})
                self.assertEqual((found[TWO]["name"], found[TWO]["kind"], found[TWO]["cwd"]),
                                 ("first words", None, "/work/from-proc"))
                self.assertEqual(sum("table" in w for w in self.warnings), table_warnings)
                self.assertEqual(len(self.warnings), table_warnings + 1)
        path.rmdir()
        with mock.patch.dict(sys.modules, sqlite3=None):  # a Python without SQLite
            self.table((TWO, IDLE, NOW))
            self.restart()
            self.assertEqual(self.state(TWO)[0], "idle")
        self.assertEqual(self.state(TWO)[0], "idle")


class ProcessTest(AgyCase):
    def test_a_file_alone_is_no_running_session(self):
        self.write(ONE, asked(0, NOW - HOUR), answer(1, NOW - HOUR, "done"), at=NOW - HOUR + 4000)
        self.table((ONE, RUNNING, NOW - HOUR, {"has_waiting_steps": 1}))  # killed: this stays
        session = self.session()
        self.assertEqual((session["status"], session["statusSince"], session["pid"],
                          session["version"], session["tool"]),
                         ("ended", NOW - HOUR + 4000, None, None, None))
        for name in ("vim", "/opt/agy/bin/node", ""):
            self.process(100, self.shown(ONE), name=name)
            self.assertEqual(self.state()[0], "ended")
        self.now = NOW + 24 * HOUR
        self.assertIsNone(self.session())

    def test_process_facts(self):
        self.process(100, self.shown(ONE), version="1.6.4")
        self.proc.process(101, ppid=100, pages=5)
        self.table((ONE, IDLE, NOW))
        session = self.session()
        self.assertEqual((session["pid"], session["memBytes"], session["version"],
                          session["cpuPct"], session["kind"]),
                         (100, 105 * PAGE, "1.6.4", None, "interactive"))
        self.table((ONE, IDLE, NOW, {"non_top_level": 1}))
        self.assertEqual(self.session()["kind"], "print")

    def test_sessions_of_the_daemon_share_a_process(self):
        self.process(100, self.shown(ONE), self.shown(TWO), daemon=True, version="1.6.4")
        self.table((ONE, RUNNING, NOW), (TWO, IDLE, NOW))
        for session in self.read()["sessions"]:
            self.assertEqual((session["pid"], session["cpuPct"], session["memBytes"],
                              session["version"]), (None, None, None, "1.6.4"))

    def test_state_left_behind_by_a_killed_process(self):
        self.write(ONE, asked(0, NOW - 2 * HOUR), at=NOW - 2 * HOUR)
        self.write(TWO, asked(0, NOW - 2 * HOUR), at=NOW - 2 * HOUR, presence=False)
        self.subagent(ONE, TWO)
        self.table((ONE, RUNNING, NOW - 2 * HOUR), (TWO, RUNNING, NOW - 2 * HOUR, {
            "has_waiting_steps": 1, "parent_conversation_id": ONE}))
        self.process(100, self.shown(ONE), age=HOUR)
        self.assertEqual(self.state(), ("idle", None, NOW - 2 * HOUR))
        self.assertEqual(self.read()["subagents"], [])
        self.process(100, self.shown(ONE), age=3 * HOUR)
        self.assertEqual(self.state()[:2], ("waiting", "subagent"))

    def test_work_that_goes_on_after_clear(self):
        self.write(ONE, asked(0, NOW - MINUTE), at=NOW - MINUTE)
        self.process(100, self.shown(ONE), self.open_db(ONE))
        self.table((ONE, RUNNING, NOW - MINUTE))
        self.assertEqual(self.session()["pid"], 100)
        # Another conversation is on screen now. The files of the first one are closed later.
        for held, columns in (([self.open_db(ONE)], {}), ([], {}), ([], {"not_fully_idle": 1})):
            self.process(100, self.shown(TWO), *held)
            self.table((ONE, IDLE if columns else RUNNING, NOW - SECOND, columns),
                       (TWO, IDLE, NOW))
            session = self.session()
            self.assertEqual((session["status"], session["pid"], session["memBytes"]),
                             ("idle" if columns else "working", None, None))
        self.table((ONE, IDLE, NOW), (TWO, IDLE, NOW))
        self.assertEqual(self.state()[0], "ended")
        self.table((ONE, RUNNING, NOW), (TWO, IDLE, NOW))  # nobody is known to work on it
        self.assertEqual(self.state()[0], "ended")

    def test_the_owner_of_background_work_ends(self):
        self.write(ONE, asked(0, NOW - MINUTE), at=NOW - MINUTE)
        self.process(100, self.shown(TWO), self.open_db(ONE))
        self.table((ONE, RUNNING, NOW - MINUTE))
        self.assertEqual(self.state()[0], "working")
        self.process(100, self.shown(TWO), age=SECOND)  # the same pid, another process
        self.assertEqual(self.state()[0], "ended")

    def test_resumed_session(self):
        old = NOW - 100 * HOUR
        self.write(ONE, asked(0, old, "old"), answer(1, old, "old reply"), at=old)
        self.table((ONE, IDLE, old, {"title": "long ago"}))
        self.assertIsNone(self.session())
        self.assertEqual(self.reader.conversations, {})
        self.process(100, self.shown(ONE))
        session = self.session()
        self.assertEqual((session["status"], session["startedAt"], session["lastPrompt"],
                          session["name"], session["statusSince"]),
                         ("idle", old, "old", "long ago", old))
        self.write(ONE, asked(2, NOW - SECOND, "new"), at=NOW - SECOND)
        self.table((ONE, RUNNING, NOW))
        session = self.session()
        self.assertEqual((session["status"], session["startedAt"], session["lastPrompt"],
                          session["statusSince"]), ("working", old, "new", NOW - SECOND))


class TranscriptTest(AgyCase):
    def setUp(self):
        super().setUp()
        self.process(100, self.shown(ONE), age=10 * HOUR)
        self.table((ONE, RUNNING, NOW))

    def test_fields(self):
        self.table((ONE, RUNNING, NOW, {"title": "", "preview": "the first words"}))
        self.write(ONE, asked(0, NOW - 2 * HOUR, "first"),
                   answer(1, NOW - 2 * HOUR, "early", tokens=1000),
                   asked(2, NOW - 30 * MINUTE, "last\nprompt"),
                   answer(3, NOW - 30 * MINUTE, "reply", call("read_file", Path="/work/a.txt"),
                          tokens=20, thinking="SECRETWORD", model="gemini-other-high"),
                   result(4, NOW - 29 * MINUTE),
                   answer(5, NOW - 29 * MINUTE, None, call("run_command", CommandLine="ls -l",
                          toolSummary="List files"), tokens=3, input_tokens=7),
                   at=NOW - 28 * MINUTE)
        session = self.session()
        self.assertEqual({k: session[k] for k in (
            "name", "model", "contextTokens", "outputTokens60m", "lastPrompt", "lastReply", "cwd",
            "startedAt", "lastActivityAt", "prs", "tool")}, {
            "name": "the first words", "model": "gemini-test-low", "contextTokens": 1007,
            "outputTokens60m": 23, "lastPrompt": "last\nprompt", "lastReply": "reply",
            "cwd": "/work/demo one", "startedAt": NOW - 2 * HOUR,
            "lastActivityAt": NOW - 28 * MINUTE, "prs": [],
            "tool": {"name": "run_command", "summary": "List files",
                     "startedAt": NOW - 28 * MINUTE}})
        self.assertNotIn("SECRETWORD", json.dumps(self.read()))
        self.table((ONE, RUNNING, NOW, {"title": "chosen", "preview": "the first words",
                                        "workspace_uris": "nonsense"}))
        session = self.session()
        self.assertEqual((session["name"], session["cwd"]), ("chosen", "/work/from-proc"))

    def test_bars(self):
        t = NOW - HOUR
        self.write(ONE, asked(0, t), answer(1, t, None, call("run_command")),
                   result(2, t + SECOND, t + 5 * SECOND), answer(3, t + 5 * SECOND, "done"),
                   at=t + 9 * SECOND)
        self.assertEqual(self.read()["activity"][ONE]["bars"], [[t, t + 9 * SECOND]])
        self.write(ONE, notice(4, t + MINUTE), answer(5, t + MINUTE, "woken"),  # a task ended
                   at=t + MINUTE + 3 * SECOND)
        self.write(ONE, asked(6, t + 2 * MINUTE), answer(7, t + 2 * MINUTE, None, call("x")),
                   result(8, t + 2 * MINUTE, t + 3 * MINUTE, "CANCELED"),
                   notice(9, t + 4 * MINUTE),    # wakes nobody
                   notice(9, t + 5 * MINUTE), answer(10, t + 6 * MINUTE, "woken"),
                   asked(11, t + 7 * MINUTE),    # interrupted without a trace
                   asked(12, t + 8 * MINUTE), at=t + 8 * MINUTE)
        # The end of an old reply is unknown, but the turn stays.
        bars = [[t, t + 9 * SECOND], [t + MINUTE, t + MINUTE + SECOND],
                [t + 2 * MINUTE, t + 3 * MINUTE], [t + 5 * MINUTE, t + 6 * MINUTE],
                [t + 7 * MINUTE, t + 7 * MINUTE + SECOND]]
        self.assertEqual(self.read()["activity"][ONE]["bars"], [*bars, [t + 8 * MINUTE, NOW]])
        self.table((ONE, IDLE, NOW))
        bars.append([t + 8 * MINUTE, t + 8 * MINUTE + SECOND])
        self.assertEqual(self.read()["activity"][ONE]["bars"], bars)
        self.now = t + 24 * HOUR + 4 * MINUTE
        self.assertEqual(self.read()["activity"][ONE]["bars"], bars[-3:])
        self.restart()
        self.assertEqual(self.read()["activity"][ONE]["bars"], bars[-3:])

    def test_a_copied_file_does_not_move_the_last_reply(self):
        self.write(ONE, asked(0, NOW - 5 * HOUR), answer(1, NOW - 5 * HOUR, "bye"), at=NOW)
        self.process(100)
        self.assertEqual(self.session()["lastActivityAt"], NOW - 5 * HOUR)
        self.write(TWO, asked(0, NOW - 30 * HOUR), answer(1, NOW - 30 * HOUR, "bye"), at=NOW)
        self.assertIsNone(self.session(TWO))

    def test_open_tools(self):
        t = NOW - 10 * MINUTE
        self.write(ONE, asked(0, t), answer(1, t, None, call("read_file", Path="a"),
                                            call("run_command", CommandLine="b")),
                   at=t + 2 * SECOND)
        found = self.read()
        self.assertEqual(found["sessions"][0]["tool"],
                         {"name": "read_file", "summary": "a", "startedAt": t + 2 * SECOND})
        self.assertEqual(found["activity"][ONE]["tools"], [
            {"name": n, "start": t + 2 * SECOND, "end": NOW} for n in ("read_file", "run_command")])
        self.write(ONE, result(2, t + 3 * SECOND, t + 4 * SECOND), at=t + 4 * SECOND)
        self.assertEqual(self.session()["tool"],
                         {"name": "run_command", "summary": "b", "startedAt": t + 2 * SECOND})
        self.write(ONE, result(3, t + 2 * SECOND, t + 32 * SECOND), at=t + 32 * SECOND)
        found = self.read()
        self.assertIsNone(found["sessions"][0]["tool"])
        long_tool = {"name": "run_command", "start": t + 2 * SECOND, "end": t + 32 * SECOND}
        self.assertEqual(found["activity"][ONE]["tools"], [long_tool])
        # In the background it is no longer a tool call.
        self.write(ONE, answer(4, t + MINUTE, None, call("run_command")),
                   result(5, t + MINUTE, status="RUNNING"), at=t + 2 * MINUTE)
        found = self.read()
        self.assertIsNone(found["sessions"][0]["tool"])
        self.assertEqual(found["activity"][ONE]["tools"], [long_tool])

    def test_a_tool_is_open_only_during_a_turn(self):
        self.write(ONE, asked(0, NOW - MINUTE), answer(1, NOW - MINUTE, None, call("run_command")))
        self.assertIsNotNone(self.session()["tool"])
        self.table((ONE, IDLE, NOW))
        self.assertIsNone(self.session()["tool"])
        self.table((ONE, RUNNING, NOW))
        self.write(ONE, asked(2, NOW - SECOND))
        self.assertIsNone(self.session()["tool"])

    def test_steps_used_again_after_a_rewind(self):
        t = NOW - 10 * MINUTE
        self.write(ONE, asked(0, t), answer(1, t, "one", call("read_file")), result(2, t),
                   answer(3, t, "two", tokens=5), asked(0, t + MINUTE, "again"),
                   answer(1, t + MINUTE, None, call("run_command"), tokens=5),
                   at=t + MINUTE)
        session = self.session()
        self.assertEqual((session["tool"]["name"], session["outputTokens60m"],
                          session["lastPrompt"]), ("run_command", 20, "again"))
        self.write(ONE, result(2, t + MINUTE))
        self.assertIsNone(self.session()["tool"])

    def test_compaction(self):
        t = NOW - 10 * MINUTE
        self.write(ONE, asked(0, t, "real prompt"), answer(1, t + SECOND, "real reply"),
                   asked(2, t + MINUTE, "/compact"), notice(3, t + MINUTE),
                   row(4, "CHECKPOINT", t + 2 * MINUTE, "# Resuming", input_tokens=9,
                       cache_read_tokens=0, output_tokens=700), at=t + 2 * MINUTE)
        found = self.read()
        session = found["sessions"][0]
        self.assertEqual((session["lastPrompt"], session["lastReply"], session["contextTokens"],
                          session["outputTokens60m"]), ("real prompt", "real reply", None, 710))
        self.assertEqual(found["activity"][ONE]["bars"],
                         [[t, t + SECOND], [t + MINUTE, t + 2 * MINUTE]])
        self.write(ONE, asked(5, t + 3 * MINUTE), answer(6, t + 3 * MINUTE, None, call("x")),
                   row(7, "CHECKPOINT", t + 4 * MINUTE, "# automatic"))
        self.assertEqual(self.read()["activity"][ONE]["bars"][-1], [t + 3 * MINUTE, NOW])

    def test_prompt_and_reply_texts(self):
        for content, expected in (
                ("<USER_REQUEST>\na\n</USER_REQUEST>\n<USER_SETTINGS_CHANGE>x", "a"),
                ("<USER_REQUEST>\na long <truncated 99 bytes>t end", "a long …"),
                ("<USER_REQUEST>\nno end\n<ADDITIONAL_METADATA>x", "no end"),
                ("bare", "bare"), ("x" * 700, "x" * 599 + "…"),
                ("", None), (None, None), (5, None)):
            with self.subTest(content=content):
                self.write(ONE, row(0, "USER_INPUT", NOW, content), mode="w")
                self.restart()
                self.assertEqual(self.session()["lastPrompt"], expected)
        self.write(ONE, answer(1, NOW, "said"), answer(2, NOW, " \n", call("x")),
                   answer(3, NOW, None, call("x")))
        self.assertEqual(self.session()["lastReply"], "said")

    def test_tool_summaries(self):
        cut = '"echo \\"a b\\"\\n\\u00e9 c:\\<truncated 9 bytes>d'
        for arguments, expected in (
                ({"CommandLine": '"ls"', "toolSummary": '"List"'}, "List"),
                ({"CommandLine": '"ls"', "toolSummary": '" "'}, "ls"),
                ({"CommandLine": cut}, 'echo "a b"\né …'),
                ({"Path": "/plain"}, "/plain"), ({"Path": 5, "query": '"q"'}, "q"),
                ({"questions": '[{"question": "Which?", "options": []}]'}, "Which?"),
                ({"questions": '["odd"]'}, None), ({"questions": '[{"que'}, None),
                ({"steps": '"x"'}, None), ({}, None), (None, None), ("text", None), ([1], None)):
            with self.subTest(arguments=arguments):
                self.write(ONE, answer(0, NOW, None, {"name": "t", "args": arguments}), mode="w")
                self.restart()
                self.assertEqual(self.session()["tool"]["summary"], expected)


class ReadingTest(AgyCase):
    def setUp(self):
        super().setUp()
        self.process(100, self.shown(ONE), age=10 * HOUR)
        self.table((ONE, RUNNING, NOW))

    def test_half_written_line(self):
        line = json.dumps(asked(0, NOW - 5, "grüße")) + "\n"
        self.write(ONE, line[:60])
        self.assertIsNone(self.session()["lastPrompt"])
        self.write(ONE, line[60:])
        self.assertEqual(self.session()["lastPrompt"], "grüße")
        self.assertEqual(self.warnings, [])

    def test_only_new_bytes_are_read(self):
        self.write(ONE, asked(0, NOW, "one"), answer(1, NOW, "x"))
        self.read()
        with mock.patch.object(agy.Conversation, "on_row") as on_row:
            self.read()
            on_row.assert_not_called()
            self.write(ONE, answer(2, NOW, "y"))
            self.read()
            self.assertEqual([c.args[0]["step_index"] for c in on_row.call_args_list], [2])

    def test_replaced_and_shortened_files_start_over(self):
        path = self.write(ONE, asked(0, NOW - MINUTE, "a long first prompt"),
                          answer(1, NOW - MINUTE, "old"))
        self.read()
        self.write(ONE, asked(0, NOW - 5, "short"), mode="w")
        session = self.session()
        self.assertEqual((session["lastPrompt"], session["lastReply"], session["outputTokens60m"]),
                         ("short", None, 0))
        path.unlink()
        self.write(ONE, asked(0, NOW - 5, "a new file that is longer than the one before it"))
        self.assertEqual(self.session()["lastPrompt"][:10], "a new file")
        path.unlink()
        self.assertIsNone(self.session()["lastPrompt"])

    def test_only_a_row_without_a_time(self):
        self.write(ONE, {**answer(0, NOW, "x"), "created_at": None})
        self.assertIsNone(self.session()["lastReply"])
        self.assertEqual(self.warnings, ["agy rows with an unexpected shape skipped: 1"])

    def test_corrupt_lines_and_strange_shapes(self):
        strange = [None, 5, -1, True, "x", [], [5], {}, {"a": 1}, 1e999]
        rows = [r for base in (asked(0, NOW), answer(1, NOW, "x", call("run_command", Path="p")),
                               result(2, NOW), notice(3, NOW), row(4, "CHECKPOINT", NOW, "x"))
                for key in [*base, "content", "tool_calls"] for value in strange
                for r in ({**base, key: value},)]
        rows += [answer(1, NOW, None, *[value] * 2) for value in strange]
        rows += [answer(1, NOW, None, {"name": value, "args": {"Path": value}})
                 for value in strange]
        self.write(ONE, "not json\n", "[1]\n", "\n", *rows, asked(9, NOW, "still here"))
        found = self.read()
        self.assertEqual(found["sessions"][0]["lastPrompt"], "still here")
        self.assertIn("corrupt lines of agy skipped: 2", self.warnings)
        self.assertEqual(len(self.warnings), 2)

    def test_strange_columns(self):
        self.write(ONE, asked(0, NOW, "hi"))
        for value in (None, 5, "x", b"\xff\xfe", '["http://x"]', "[5]", "{}", "[" * 100000):
            with self.subTest(value=value if not isinstance(value, str) else value[:9]):
                path = self.home / "conversation_summaries.db"
                path.unlink()
                db = sqlite3.connect(path)
                db.execute(CREATE.replace("not null", ""))
                db.execute(f"insert into conversation_summaries ({', '.join(agy.COLUMNS)}) "
                           f"values ({', '.join('?' * len(agy.COLUMNS))})",
                           [ONE] + [value] * (len(agy.COLUMNS) - 1))
                db.execute("insert into conversation_summaries (conversation_id) values (?)",
                           ["../../etc"])
                db.commit()
                db.close()
                session = self.session()
                self.assertIn(session["status"], ("working", "idle"))
                self.assertEqual(session["cwd"], "/work/from-proc")

    def test_strange_files(self):
        self.write(ONE, asked(0, NOW, "hi"))
        base = self.home / "brain"
        for name in ("a b", "..x", "tok.en", SECRET):
            (base / name).mkdir()
        (base / "file").touch()
        os.mkfifo(self.home / "presence" / f"{TWO}.lock")
        logs = base / TWO / ".system_generated/logs"
        logs.mkdir(parents=True)
        os.mkfifo(logs / "transcript.jsonl")
        for name, content in (("x.json", "{"), ("y.json", "[]"), ("z.txt", ""),
                              (f"{THREE}.json", '{"subagentDescriptor": 5}'), ("a b.json", "")):
            path = base / ONE / ".system_generated/subagents" / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(content)
        os.mkfifo(base / ONE / ".system_generated/subagents/pipe.json")
        self.write(ONE, answer(1, NOW, None, call("run_workflow")), result(2, NOW))
        (base / ONE / ".system_generated/tasks").mkdir()
        os.mkfifo(base / ONE / ".system_generated/tasks/task-2.log")
        self.assertEqual([s["id"] for s in self.read()["sessions"]], [ONE])
        self.assertEqual(self.warnings, ["an agy file could not be read",
                                         "a JSON file of agy could not be read"])

    def test_missing_folders(self):
        self.process(100)
        shutil.rmtree(self.home)
        for home in (self.home, self.folder / "nothing" / "deeper"):
            self.reader = AgyReader(home, self.machine, self.warn)
            self.assertEqual(self.read(), {"sessions": [], "subagents": [], "activity": {}})
            self.assertEqual(self.warnings, [])
        self.home.mkdir()
        self.restart()
        self.assertEqual(self.read()["sessions"], [])
        self.assertEqual(self.warnings, [])

    def test_home_behind_a_link(self):
        link = self.folder / "link"
        link.symlink_to(self.home)
        self.reader = AgyReader(link, self.machine, self.warn)
        self.assertEqual(self.session()["pid"], 100)


class SubagentTest(AgyCase):
    def setUp(self):
        super().setUp()
        self.process(100, self.shown(ONE), age=10 * HOUR)
        self.write(ONE, asked(0, NOW - 20 * MINUTE), answer(1, NOW - 20 * MINUTE, "ok"),
                   at=NOW - 20 * MINUTE)

    def child(self, key, *columns, parent=ONE, at=NOW - MINUTE, rows=None):
        self.subagent(parent, key)
        self.write(key, *rows or [notice(0, at - MINUTE), answer(1, at - MINUTE, None, call("x"))],
                   at=at, presence=False)
        return key, columns[0], at, {"parent_conversation_id": parent, "agent_name": "self",
                                     **dict(columns[1:])}

    def agents(self):
        found = self.read()
        self.assertEqual([s["id"] for s in found["sessions"]], [ONE])
        return {a["id"]: a["status"] for a in found["subagents"]}

    def test_running_and_ended(self):
        final = [notice(0, NOW - 5 * MINUTE), answer(1, NOW - 4 * MINUTE, "result")]
        old = [notice(0, NOW - 2 * HOUR), answer(1, NOW - 2 * HOUR, "result")]
        rows = [self.child(TWO, RUNNING), self.child(THREE, IDLE, rows=final),
                self.child(FOUR, IDLE), self.child(uid(5), IDLE, ("not_fully_idle", 1)),
                self.child(uid(6), IDLE, rows=old, at=NOW - 2 * HOUR)]
        self.table((ONE, IDLE, NOW - 9), *rows)
        self.assertEqual(self.agents(), {TWO: "running", THREE: "done", FOUR: "stopped",
                                         uid(5): "running"})
        found = self.read()
        agent = next(a for a in found["subagents"] if a["id"] == TWO)
        self.assertEqual(agent, {
            "id": TWO, "sessionId": ONE, "name": "Counter", "type": "self", "status": "running",
            "startedAt": NOW - 2 * MINUTE, "lastActivityAt": NOW - MINUTE, "workflow": None})
        session = found["sessions"][0]
        self.assertEqual((session["status"], session["lastActivityAt"], session["outputTokens60m"]),
                         ("idle", NOW - MINUTE, 50))
        self.assertEqual(found["activity"][ONE]["agents"],
                         [[NOW - 2 * HOUR, NOW - 2 * HOUR], [NOW - 5 * MINUTE, NOW]])
        self.process(100)  # they cannot outlive the session
        self.assertEqual(self.agents(), {})
        self.assertEqual(self.session()["status"], "ended")

    def test_background_work_dies_with_its_process(self):
        final = [notice(0, NOW - 5 * MINUTE), answer(1, NOW - 4 * MINUTE, "I wait for the task")]
        self.table((ONE, IDLE, NOW - 9),
                   self.child(TWO, IDLE, ("not_fully_idle", 1), rows=final, at=NOW - 4 * MINUTE),
                   self.child(THREE, IDLE, rows=final, at=NOW - 4 * MINUTE))
        self.assertEqual(self.agents(), {TWO: "running", THREE: "done"})
        self.process(100, self.shown(ONE), age=MINUTE)  # killed and resumed
        self.assertEqual(self.agents(), {TWO: "stopped", THREE: "done"})

    def test_a_silent_subagent_does_not_work_for_ever(self):
        self.table((ONE, IDLE, NOW), self.child(TWO, RUNNING, at=NOW - 16 * MINUTE))
        found = self.read()
        self.assertEqual(found["subagents"][0]["status"], "running")
        self.assertEqual(found["activity"][ONE]["agents"], [[NOW - 17 * MINUTE, NOW - 16 * MINUTE]])

    def test_an_ended_subagent_worked_until_its_end(self):
        self.table((ONE, IDLE, NOW), self.child(TWO, IDLE, at=NOW - 5 * MINUTE))
        self.assertEqual(self.read()["activity"][ONE]["agents"],
                         [[NOW - 6 * MINUTE, NOW - 5 * MINUTE]])

    def test_a_subagent_that_waits(self):
        question = [answer(1, NOW - MINUTE, None, call("ask_question"))]
        for rows, detail in ((None, "subagent: permission prompt"),
                             (question, "subagent: input needed"),
                             ([notice(0, NOW - MINUTE)], "subagent")):
            with self.subTest(detail=detail):
                self.write(TWO, mode="w", presence=False)
                self.restart()
                child = self.child(TWO, RUNNING, ("has_waiting_steps", 1), rows=rows)
                self.table((ONE, IDLE, NOW, {"not_fully_idle": 1}), child)
                self.assertEqual(self.state(), ("waiting", detail, NOW - MINUTE))
                self.assertEqual(self.agents(), {TWO: "running"})

    def test_subagents_of_subagents(self):
        self.table((ONE, IDLE, NOW), self.child(TWO, RUNNING),
                   self.child(THREE, RUNNING, ("has_waiting_steps", 1), parent=TWO))
        self.assertEqual(self.agents(), {TWO: "running", THREE: "running"})
        self.assertEqual({a["sessionId"] for a in self.read()["subagents"]}, {ONE})
        self.assertEqual(self.state()[0], "waiting")
        for key in (TWO, THREE):
            self.subagent(key, key)  # nonsense
        self.assertEqual(self.agents(), {TWO: "running", THREE: "running"})
        (self.home / "brain" / ONE / f".system_generated/subagents/{TWO}.json").unlink()
        self.subagent(THREE, TWO)  # a circle must not hang
        self.assertEqual(self.agents(), {})

    def test_known_only_from_the_table(self):
        self.table((ONE, IDLE, NOW), self.child(TWO, RUNNING, ("preview", "count the files")))
        (self.home / "brain" / ONE / f".system_generated/subagents/{TWO}.json").unlink()
        agent, = self.read()["subagents"]
        self.assertEqual((agent["name"], agent["type"], agent["sessionId"]),
                         ("count the files", "self", ONE))

    def test_without_the_table(self):
        self.child(TWO, None)
        self.child(THREE, None, rows=[answer(1, NOW - MINUTE, "result")])
        self.child(FOUR, None, rows=[notice(0, NOW - SECOND)])  # the table would not know it yet
        self.assertEqual(self.agents(), {TWO: "unknown", THREE: "done", FOUR: "running"})

    def test_opened_on_its_own(self):
        self.table((ONE, IDLE, NOW), self.child(TWO, IDLE))
        self.process(101, self.shown(TWO), age=10 * HOUR)
        found = self.read()
        self.assertEqual({s["id"]: s["pid"] for s in found["sessions"]}, {ONE: 100, TWO: 101})
        self.assertEqual(found["subagents"], [])
        self.proc.process(101, start=1)
        shutil.rmtree(self.proc.root / "101")
        self.assertEqual(self.agents(), {TWO: "stopped"})


class WorkflowTest(AgyCase):
    def setUp(self):
        super().setUp()
        self.began = NOW - 10 * MINUTE
        self.process(100, self.shown(ONE), age=10 * HOUR)
        self.workflow(ONE, 1)

    def workflow(self, key, step, description="Review everything"):
        self.write(key, asked(step - 1, self.began), answer(step, self.began, None, call(
            "run_workflow", ScriptPath="/work/w.py", Description=description)),
            result(step + 1, self.began, status="RUNNING"), at=self.began)

    def helper(self, key, status=RUNNING, *more, at=NOW - 5 * MINUTE):
        self.write(key, asked(0, at), answer(1, at, None, call("read_file")), *more, at=at,
                   presence=False)
        return key, status, at + SECOND, {"agent_name": "self", "preview": "You review"}

    def agents(self):
        found = self.read()
        self.assertNotIn(TWO, [s["id"] for s in found["sessions"]])
        return [(a["id"], a["name"], a["type"], a["status"], a["workflow"])
                for a in found["subagents"]]

    def test_helpers_are_named_when_they_end(self):
        finish = [result(2, NOW - 4 * MINUTE), answer(3, NOW - 4 * MINUTE, None, call("finish")),
                  result(4, NOW - 4 * MINUTE)]
        self.table((ONE, IDLE, NOW), self.helper(TWO, IDLE, *finish),
                   self.helper(THREE, IDLE, *finish), self.helper(FOUR, IDLE))
        self.assertEqual(self.agents(), [])  # nothing tells yet whose they are
        self.log(ONE, 2, "- [phase] one\n", f"- [agent:self] odd: label (a): done ({TWO}): {{}}\n",
                 f"text: done ({FOUR})\n", f"- [agent:research] two: error ({THREE}): x")
        self.assertEqual(self.agents(),
                         [(TWO, "odd: label (a)", "self", "done", "Review everything")])
        self.log(ONE, 2, " and\n")
        self.assertEqual(self.agents()[1],
                         (THREE, "two", "research", "stopped", "Review everything"))
        self.assertEqual(self.session()["outputTokens60m"], 50)

    def test_running_helper_belongs_to_the_only_workflow(self):
        self.process(100, self.shown(ONE), self.open_db(TWO), age=10 * HOUR)
        self.table((ONE, IDLE, NOW, {"not_fully_idle": 1}), self.helper(TWO))
        shown = [(TWO, "You review", "self", "running", "Review everything")]
        self.assertEqual(self.agents(), shown)
        self.process(100, self.shown(ONE), age=10 * HOUR)  # a long tool: the file was closed
        self.assertEqual(self.agents(), shown)
        rows = [answer(3, NOW - MINUTE, None, call("finish")), result(4, NOW - MINUTE)]
        self.table((ONE, IDLE, NOW), self.helper(TWO, IDLE, *rows))
        self.assertEqual(self.agents()[0][3], "done")

    def test_a_link_that_is_not_certain_is_not_shown(self):
        helper = self.helper(TWO)
        self.table((ONE, IDLE, NOW, {"not_fully_idle": 1}), helper)
        self.assertEqual(self.agents(), [])  # no process has it
        self.process(101, self.open_db(TWO), age=10 * HOUR)
        self.assertEqual(self.agents(), [])  # another process has it
        self.process(101, age=10 * HOUR)
        self.process(100, self.shown(ONE), self.shown(THREE), self.open_db(TWO), age=10 * HOUR,
                     daemon=True)
        self.workflow(THREE, 1)
        self.assertEqual(self.agents(), [])  # two workflows run there
        self.write(THREE, notice(3, NOW - 6 * MINUTE, f"{THREE}/task-2"))
        self.assertEqual(self.agents()[0][0], TWO)  # one of them is over

    def test_a_workflow_at_another_time(self):
        self.process(100, self.shown(ONE), self.open_db(TWO), age=10 * HOUR)
        self.table((ONE, IDLE, NOW), self.helper(TWO, at=self.began - MINUTE))
        self.assertEqual(self.agents(), [])  # it began after the helper
        self.write(TWO, mode="w", presence=False)
        self.write(ONE, asked(0, self.began), answer(1, self.began, None, call("run_workflow")),
                   result(2, self.began), mode="w")
        self.restart()
        self.table((ONE, IDLE, NOW), self.helper(TWO))
        self.assertEqual(self.agents(), [])  # it was over at once


class SecretTest(AgyCase):
    def test_every_text_is_masked(self):
        text = f"use {SECRET} now"
        escaped = json.dumps(f"a\n{SECRET} \n")[:-1]  # no end: not valid JSON
        self.process(100, self.shown(ONE), self.open_db(FOUR), age=10 * HOUR)
        (self.proc.root / "100/cwd").unlink()
        (self.proc.root / "100/cwd").symlink_to(f"/work/{SECRET}")
        self.write(ONE, asked(0, NOW - MINUTE, text), answer(1, NOW - MINUTE, text, call(
            "run_workflow", Description=text)),
            result(2, NOW - MINUTE, status="RUNNING", text=text),
            answer(3, NOW - MINUTE, text, {"name": SECRET, "args": {"CommandLine": escaped}},
                   model=SECRET), at=NOW - 40 * SECOND)
        self.log(ONE, 2, f"- [agent:{SECRET}] {text}: done ({THREE}): {text}\n")
        self.subagent(ONE, TWO, name=text, kind=SECRET)
        for key in (TWO, THREE, FOUR):
            self.write(key, asked(0, NOW - 30 * SECOND, text), at=NOW - 30 * SECOND, presence=False)
        for columns in ({"title": text}, {"preview": text}, {}):
            self.table((ONE, RUNNING, NOW, {"workspace_uris": f'["file:///work/{SECRET}"]',
                                            **columns}),
                       (FOUR, RUNNING, NOW, {"agent_name": SECRET, "preview": text}))
            for uris in (f'["file:///work/{SECRET}"]', "[]"):
                db = sqlite3.connect(self.home / "conversation_summaries.db")
                db.execute("update conversation_summaries set workspace_uris = ?", [uris])
                db.commit()
                db.close()
                found = self.read()
                session, = found["sessions"]
                self.assertNotIn(SECRET[:20], json.dumps([found, self.warnings]))
                for shown in (session["name"], session["model"], session["cwd"],
                              session["lastPrompt"], session["lastReply"], session["tool"]["name"],
                              session["tool"]["summary"]):
                    self.assertIn("[masked]", shown)
                self.assertEqual({a["id"] for a in found["subagents"]}, {TWO, THREE, FOUR})
                for agent in found["subagents"]:
                    self.assertIn("[masked]", agent["name"])
                    self.assertIn("[masked]", agent["type"])
                self.assertEqual(sum("[masked]" in (a["workflow"] or "")
                                     for a in found["subagents"]), 2)
                self.assertIn("[masked]", found["activity"][ONE]["tools"][0]["name"])

    def test_a_secret_that_agy_cut(self):
        self.process(100, self.shown(ONE), age=10 * HOUR)
        half = f"key {SECRET[:9]}<truncated 300 bytes>{SECRET[-9:]} end"
        self.write(ONE, asked(0, NOW - 1000, half), answer(1, NOW - 1000, half, call(
            "run_command", CommandLine=half)))
        session = self.session()
        self.assertEqual({session["lastPrompt"], session["lastReply"], session["tool"]["summary"]},
                         {"key …"})


class TableTest(AgyCase):
    """The database is in WAL mode, and its newest changes are only in the -wal file."""

    def setUp(self):
        super().setUp()
        self.path = self.home / "conversation_summaries.db"
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.execute("pragma journal_mode = wal")
        self.db.execute("pragma wal_autocheckpoint = 0")
        self.db.execute(CREATE)
        self.db.execute("pragma wal_checkpoint(truncate)")
        self.summaries = Table(self.path)
        self.wal = Path(f"{self.path}-wal")

    def rows(self):
        self.summaries.read()
        self.assertIsNone(self.summaries.error)
        return {k: r["status"] for k, r in self.summaries.rows.items()}

    def test_changes_that_are_only_in_the_log(self):
        self.assertEqual(self.rows(), {})
        self.put(self.db, ONE, RUNNING, NOW)
        self.assertGreater(self.wal.stat().st_size, 0)
        self.assertEqual(self.rows(), {ONE: RUNNING})
        for i in range(300):  # many pages, also ones that the database file does not have yet
            self.put(self.db, uid(100 + i), IDLE, NOW, preview="x" * 400)
        self.assertEqual(len(self.rows()), 301)
        self.db.execute("begin")
        self.db.execute("pragma cache_spill = 1")
        self.db.execute("pragma cache_size = 1")
        self.db.execute("update conversation_summaries set status = 'open', "
                        "preview = zeroblob(900)")
        self.assertEqual(set(self.rows().values()), {IDLE, RUNNING})  # not committed
        self.db.execute("rollback")
        self.db.execute("delete from conversation_summaries where status != ?", [RUNNING])
        self.db.execute("vacuum")  # the database gets smaller
        self.assertEqual(self.rows(), {ONE: RUNNING})

    def test_checkpoints(self):
        for mode in ("passive", "restart", "truncate"):
            for status in (RUNNING, IDLE):
                self.put(self.db, ONE, status, NOW)
                self.assertEqual(self.rows(), {ONE: status})
                self.db.execute(f"pragma wal_checkpoint({mode})")
                self.assertEqual(self.rows(), {ONE: status})
        self.put(self.db, ONE, "last", NOW)
        self.db.close()  # removes the log
        self.assertFalse(self.wal.exists())
        self.assertEqual(self.rows(), {ONE: "last"})

    def test_damaged_and_unfinished_logs(self):
        self.put(self.db, ONE, "first", NOW)
        self.assertEqual(self.rows(), {ONE: "first"})
        size = self.wal.stat().st_size
        self.put(self.db, ONE, "second", NOW)
        good = self.wal.read_bytes()
        folder = self.folder / "copy"
        folder.mkdir()
        copy = folder / "t.db"
        copy.write_bytes(self.path.read_bytes())
        broken = bytearray(good)
        broken[size + 24 + 50] ^= 1
        for content, expected in ((good, "second"), (good[:-1], "first"), (broken, "first"),
                                  (good[:size + 10], "first"), (good[:31], None), (b"", None),
                                  (b"\0" * len(good), None), (b"\xff" * len(good), None)):
            with self.subTest(size=len(content), expected=expected):
                Path(f"{copy}-wal").write_bytes(content)
                for table in (Table(copy), self.summaries):  # new, and one that knows some frames
                    table.paths = f"{copy}-wal", str(copy)
                    table.read()
                    self.assertIsNone(table.error)
                    self.assertEqual({k: r["status"] for k, r in table.rows.items()},
                                     {ONE: expected} if expected else {})

    def test_sqlite_never_opens_the_file(self):
        self.put(self.db, ONE, RUNNING, NOW)
        self.process(100, self.shown(ONE))
        before = self.tree()
        with mock.patch("sqlite3.connect", wraps=sqlite3.connect) as connect:
            self.assertEqual(self.session()["status"], "working")
        self.assertEqual(connect.call_args_list, [mock.call(":memory:")])
        self.assertEqual(self.tree(), before)
        self.db.close()
        self.assertEqual({p.name for p in self.home.glob("conversation_summaries*")},
                         {"conversation_summaries.db"})
        self.assertEqual(self.session()["status"], "working")
        self.assertEqual({p.name for p in self.home.glob("conversation_summaries*")},
                         {"conversation_summaries.db"})

    def test_read_again_only_after_a_change(self):
        self.put(self.db, ONE, RUNNING, NOW)
        old = time.time() - 60
        for path in (self.path, self.wal):
            os.utime(path, (old, old))
        self.rows()
        with mock.patch.object(Table, "_load") as load:
            self.rows()
            load.assert_not_called()
        self.put(self.db, ONE, IDLE, NOW)
        self.assertEqual(self.rows(), {ONE: IDLE})

    def test_written_while_it_is_read(self):
        self.put(self.db, ONE, "first", NOW)
        self.rows()
        load, writes = Table._load, iter(("second", "third", "fourth"))

        def slow(table, signature):
            rows = load(table, signature)
            status = next(writes, None)
            if status:
                self.put(self.db, ONE, status, NOW)
            return rows

        with mock.patch.object(Table, "_load", slow):
            self.assertEqual(self.rows(), {ONE: "first"})  # changed twice: the old rows stay
            self.assertEqual(self.rows(), {ONE: "fourth"})

    def test_too_large(self):
        with mock.patch.object(agy, "MAX_TABLE", 100):
            self.summaries.read()
        self.assertIsNone(self.summaries.rows)
        self.assertIsInstance(self.summaries.error, ValueError)


class WholeTest(AgyCase):
    def fill(self):
        self.process(100, self.shown(ONE), age=10 * HOUR)
        self.write(ONE, asked(0, NOW - MINUTE), answer(1, NOW - MINUTE, None, call("run_command")))
        self.subagent(ONE, TWO)
        self.write(TWO, notice(0, NOW - MINUTE), presence=False)
        self.table((ONE, RUNNING, NOW, {"title": "demo"}), (TWO, RUNNING, NOW))

    def test_nothing_is_written_and_nothing_private_is_opened(self):
        self.fill()
        for name in ("antigravity-oauth-token", "daemon/cli-server.json", "history.jsonl",
                     "settings.json", f"conversations/{ONE}.db"):
            (self.home / name).write_text("{}")
        before, opened = self.tree(), []

        def spy(path, mode="r", *args, **kwargs):
            opened.append((str(path), mode))
            return real(path, mode, *args, **kwargs)

        real = open
        with mock.patch("builtins.open", spy):
            self.assertEqual(self.session()["status"], "working")
        self.assertEqual(self.tree(), before)
        self.assertEqual({mode for _, mode in opened}, {"rb"})
        kinds = {re.sub(r"[0-9a-f]{8}-[\w-]{27}", "ID", os.path.relpath(path, self.home))
                 for path, _ in opened if path.startswith(f"{self.home}/")}
        self.assertEqual(kinds, {
            "conversation_summaries.db", "log/cli-2026_100.log",
            "brain/ID/.system_generated/logs/transcript.jsonl",
            "brain/ID/.system_generated/subagents/ID.json"})

    def test_in_the_snapshot(self):
        self.fill()
        collector = Collector(self.folder / "claude", self.proc.root, now=lambda: NOW / 1000,
                              agy_dir=self.home)
        snap = collector.snapshot()
        session, = snap["sessions"]
        self.assertEqual((session["program"], session["name"], session["status"]),
                         ("agy", "demo", "working"))
        self.assertEqual([a["id"] for a in snap["subagents"]], [TWO])
        self.assertEqual(snap["versions"], {"agy": ["1.2.3"]})
        self.assertEqual(snap["activity"][ONE]["bars"], [[NOW - MINUTE, NOW]])
        self.assertEqual(snap["warnings"], [])  # also without a Claude folder


if __name__ == "__main__":
    unittest.main()
