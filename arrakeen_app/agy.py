"""Reads the sessions of Antigravity CLI (agy). Only ever reads."""

import json
import os
import re
import stat
import struct
import time
from collections import deque
from functools import lru_cache
from pathlib import Path
from urllib.parse import unquote

from .common import (AGENT_GAP, DAY, HOUR, LONG_TOOL, MAX_JSON, LogFile, as_dict, as_list, clean,
                     merge_spans, millis, mtime, number, scan, shown_id, unescape)
from .machine import TICKS
from .tail import Tail

TRANSCRIPT = ".system_generated/logs/transcript.jsonl"
MAX_TABLE = 64 << 20
ROW_TIME = 1000   # row times are whole seconds
SLACK = 2000      # and the clock of /proc differs a little
TABLE_LAG = 5000  # the table is written about once a second
IDLE = "CASCADE_RUN_STATUS_IDLE"
BUSY = ("CASCADE_RUN_STATUS_RUNNING", "CASCADE_RUN_STATUS_BUSY", "CASCADE_RUN_STATUS_CANCELING")
COLUMNS = ("conversation_id", "title", "preview", "last_modified_time", "workspace_uris", "status",
           "agent_name", "parent_conversation_id", "not_fully_idle", "non_top_level",
           "has_waiting_steps")
# The first of these found in a tool's arguments becomes the tool summary.
SUMMARY_KEYS = ("toolSummary", "CommandLine", "Path", "query", "Role", "Description", "Action",
                "questions", "Message", "Prompt")
HELD = re.compile(r"(presence|conversations)/([A-Za-z0-9_-]{1,128})\.(?:lock|db)")
STEP_TIMES = re.compile(r"Created At: \S+\nCompleted At: (\S+)")
TASK_END = re.compile(r" sender=([A-Za-z0-9_-]{1,128})/task-(\d{1,9}) ")
AGENT_END = re.compile(r"- \[agent:([^\]]{0,100})\] (.*?): (\w{1,20}) \(([0-9a-f-]{36})\)")
VERSION = re.compile(rb"Language server version: (\d[\w.+-]{0,39})")
CUT = re.compile(r"<truncated \d+ bytes>")

short = lru_cache(maxsize=2000)(clean)  # for names, which come again and again


# ---------- small helpers ----------

def before_cut(text):
    """agy cuts long texts in the middle. A secret cut in half would not be recognised, so what
    touches the cut goes, and what follows it too."""
    cut = CUT.search(text)
    return re.sub(r"(?<!\S)\S++\Z", "", text[:cut.start()]) + "…" if cut else text


def prompt_text(content):
    """What the user typed, without what agy adds around it."""
    text = content.partition("<USER_REQUEST>")[2] or content
    for tag in ("</USER_REQUEST>", "<ADDITIONAL_METADATA>", "<USER_SETTINGS_CHANGE>"):
        text = text.partition(tag)[0]
    return text.strip()


def argument(value):
    """Tool arguments are JSON inside a string. One that was cut is no longer valid JSON."""
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except (ValueError, RecursionError):
        return unescape(value.removeprefix('"'))


def tool_summary(arguments):
    for key in SUMMARY_KEYS:
        value = argument(as_dict(arguments).get(key))
        if key == "questions":
            value = next((q.get("question") for q in as_list(value) if isinstance(q, dict)), None)
        if isinstance(value, str) and value.strip():
            return before_cut(value)
    return None


# ---------- files ----------

class Lines(Tail):
    """The whole lines of a text file instead of JSON rows."""

    def _parse(self, line, on_row):
        on_row(line.decode("utf-8", "replace"))


class WorkflowLog(LogFile):
    """The log of one workflow. It names each helper agent when that one ends."""

    def __init__(self, path):
        super().__init__(path)
        self.tail = Lines(path)

    def clear(self):
        super().clear()
        self.agents = {}  # conversation id -> (type, label, outcome)

    def on_row(self, line):
        match = AGENT_END.match(line[:2000])
        if match and len(self.agents) < 5000:
            self.agents[match[4]] = clean(match[1], 100), clean(match[2], 200), match[3]


class Conversation(LogFile):
    """The transcript of a session or a subagent: a row per finished step, dated by its start."""

    def __init__(self, path, key):
        self.key = key
        super().__init__(path)

    def clear(self):
        super().clear()
        self.first_at = self.last_at = None
        self.model = self.context = None
        self.first_prompt = self.prompt = self.reply = None
        self.tokens = deque(maxlen=5000)  # (time, output tokens)
        self.turn = None        # start of the unfinished turn
        self._woken = False     # by a notice, not by the user
        self.done = False       # the last turn ended with an answer
        self.bars = deque(maxlen=5000)
        self.spans = deque(maxlen=200)  # periods of work: a continued subagent has several
        self.calls = {}         # step -> call of the latest answer that has no result yet
        self.called_at = None   # when those calls began
        self.long_tools = deque(maxlen=5000)
        self.workflows = {}     # step -> the workflow that it started
        self._raw = {}          # texts of this read, not masked yet
        self._compacting = False
        self._newest = None     # type of the newest row, until the end of this read

    def finish(self):
        if self._newest == "PLANNER_RESPONSE":
            self._date_answer()
        self._newest = None
        # Masking is the slow part, so only the texts that survived the read are masked.
        for name, text in self._raw.items():
            setattr(self, name, clean(text, 200 if name == "first_prompt" else 600))
        self._raw = {}
        for call in self.calls.values():
            if "raw" in call:
                call["summary"] = clean(call.pop("raw"), 160)

    def _date_answer(self):
        """An answer only tells its start. While it is the newest row, the file tells its end."""
        try:
            st = os.stat(self.tail.path)
        except OSError:
            return
        end = int(st.st_mtime * 1000)
        # A much later time comes from copying the file.
        if st.st_size == self.tail.offset and self.last_at <= end <= self.last_at + HOUR:
            self._touch(self.last_at, end)
            if self.turn is not None:
                self.called_at = end
            elif self.bars:
                self.bars[-1][1] = end

    def on_row(self, row):
        self._newest, kind = None, row.get("type")
        handle = {"USER_INPUT": self._user, "PLANNER_RESPONSE": self._answer,
                  "GENERIC": self._result, "SYSTEM_MESSAGE": self._notice,
                  "CHECKPOINT": self._checkpoint}.get(kind)
        if handle is None:
            return
        at = number(millis(row.get("created_at")))
        if at is None:
            raise ValueError
        content = row.get("content")
        self._newest = kind
        handle(row, content if isinstance(content, str) else "", at)

    def _touch(self, at, end):
        self.first_at = self.first_at or at
        self.last_at = max(self.last_at or 0, end)
        if self.spans and at - self.spans[-1][1] <= AGENT_GAP:
            self.spans[-1][1] = max(self.spans[-1][1], end)
        else:
            self.spans.append([at, end])

    def _count(self, row, at):
        tokens = number(row.get("output_tokens"))
        if tokens:
            self.tokens.append((at, tokens))

    def _end_turn(self, at):
        if self.turn is not None:
            self.bars.append([self.turn, max(self.turn, at)])
        self.turn = None
        self.calls = {}

    def _user(self, row, content, at):
        self._end_turn(self.last_at or at)  # the previous turn was interrupted
        self._touch(at, at)
        self.turn, self.done, self._woken = at, False, False
        text = prompt_text(before_cut(content))
        self._compacting = re.match(r"/compact\b", text) is not None
        if text and not self._compacting:
            self._raw["prompt"] = text
            if self.first_prompt is None:
                self._raw.setdefault("first_prompt", text)

    def _answer(self, row, content, at):
        self._touch(at, at)
        if self.turn is None:
            self.turn = at
        self._count(row, at)
        self.model = short(row.get("model"), 100) or self.model
        used = [number(row.get(key)) for key in ("input_tokens", "cache_read_tokens")]
        if used != [None, None]:
            self.context = sum(n or 0 for n in used)
        if content.strip():
            self._raw["reply"] = before_cut(content)
        calls = [as_dict(call) for call in as_list(row.get("tool_calls"))]
        step = number(row.get("step_index"))
        self.done, self.called_at = False, None
        self.calls = {} if step is None else {
            step + 1 + i: {"name": short(call.get("name"), 100),
                           "raw": tool_summary(call.get("args"))} for i, call in enumerate(calls)}
        if row.get("status") == "CANCELED":
            self._end_turn(at)
        elif not calls:
            self._end_turn(at)
            self.done = True

    def _result(self, row, content, at):
        times = STEP_TIMES.match(content)
        end = max(at, number(millis(times[1])) or 0) if times else at
        self._touch(at, end)
        self.called_at = self.called_at or at
        step, status = number(row.get("step_index")), row.get("status")
        call = self.calls.pop(step, None)
        if call:
            if end - at >= LONG_TOOL:
                self.long_tools.append({"name": call["name"], "start": at, "end": end})
            if call["name"] == "run_workflow":
                name = call["raw"] if "raw" in call else call["summary"]
                folder = self.tail.path.removesuffix("/logs/transcript.jsonl")
                self.workflows[step] = {
                    "name": clean(name, 200) or f"task-{step}", "start": at,
                    "open": status == "RUNNING",  # it goes on in the background
                    "log": WorkflowLog(f"{folder}/tasks/task-{step}.log")}
                while len(self.workflows) > 50:
                    del self.workflows[next(iter(self.workflows))]
            if call["name"] == "finish" and status == "DONE":  # how a workflow's helper ends
                self._end_turn(end)
                self.done = True
        if status == "CANCELED":
            self._end_turn(end)

    def _notice(self, row, content, at):
        for sender, step in TASK_END.findall(content):
            if sender == self.key and int(step) in self.workflows:
                self.workflows[int(step)]["open"] = False
        # Some notices do not wake it: then nothing follows until the next one.
        idle = self.turn is None or self._woken and self.turn == self.last_at
        self._touch(at, at)
        if idle:  # the end of a background task wakes the agent
            self.turn, self._woken = at, True

    def _checkpoint(self, row, content, at):
        self._touch(at, at)
        self._count(row, at)
        self.context = None  # known again with the next answer
        if self._compacting:
            self._compacting = False
            self._end_turn(at)


class Table:
    """The summaries of all conversations: only they tell whether agy waits for the user.

    SQLite must not open this database. It is in WAL mode, where even a reader takes locks and can
    create files next to it. So the database and its log are read like any other file, the finished
    transactions of the log are applied here, and SQLite only sees that copy in memory.
    """

    def __init__(self, path):
        self.paths = f"{path}-wal", str(path)
        self.rows = None   # conversation id -> row; None when unknown
        self.error = None
        self._signature = None
        self._checked = b"", 0  # header of the log, and how many of its frames are known to be good

    def read(self):
        """Afterwards `error` tells what went wrong with the current files."""
        for _ in range(2):
            signature = self._sign()
            changed = max((s[2] for s in signature if s), default=0) / 1e9
            # Two writes in one clock tick can leave the same time and size.
            if signature == self._signature and time.time() - changed > 2:
                return
            rows = error = None
            if signature[1]:
                try:
                    rows = self._load(signature)
                except Exception as e:
                    error = e
            if self._sign() == signature:
                self._signature, self.rows, self.error = signature, rows, error
                return
        # Written during both attempts: the rows of the last refresh stay.

    def _sign(self):
        found = []
        for path in self.paths:
            try:
                st = os.stat(path)
            except OSError:
                st = None
            found.append((st.st_ino, st.st_size, st.st_mtime_ns)
                         if st and stat.S_ISREG(st.st_mode) else None)
        return found

    def _load(self, signature):
        import sqlite3  # here, so that a Python without it only loses the table
        if sum(s[1] for s in signature if s) > MAX_TABLE:
            raise ValueError
        # The log first: what agy moves from it to the database meanwhile is then in both.
        log, image = (self._bytes(path) if s else b"" for path, s in zip(self.paths, signature))
        image = bytearray(image)
        self._replay(log, image)
        image[18:20] = b"\1\1"  # says "no log", otherwise SQLite refuses a copy in memory
        db = sqlite3.connect(":memory:")
        try:
            db.text_factory = lambda raw: raw.decode("utf-8", "replace")
            db.deserialize(image)
            rows = db.execute(f"select {', '.join(COLUMNS)} from conversation_summaries")
            return {row[0]: dict(zip(COLUMNS, row)) for row in rows if shown_id(row[0])}
        finally:
            db.close()

    @staticmethod
    def _bytes(path):
        with open(path, "rb") as f:
            return f.read(MAX_TABLE)

    def _replay(self, log, image):
        """Apply the finished transactions of a write-ahead log (sqlite.org/fileformat2.html)."""
        if len(log) < 32:
            return
        magic, _, size, _, salt1, salt2, *seed = struct.unpack(">8I", log[:32])
        order = ">" if magic & 1 else "<"
        if (magic | 1 != 0x377f0683 or size not in (512 << i for i in range(8))
                or self._sum([0, 0], log[:24], order) != seed):
            return
        good = known = self._checked[1] if self._checked[0] == log[:32] else 0
        pages, pending, total = {}, {}, None
        for i, start in enumerate(range(32, len(log) - size - 23, size + 24)):
            page_no, commit, *salts, sum1, sum2 = struct.unpack(">6I", log[start:start + 24])
            page = log[start + 24:start + 24 + size]
            if salts != [salt1, salt2] or i >= known and [sum1, sum2] != self._sum(
                    seed, log[start:start + 8] + page, order):
                break
            seed = [sum1, sum2]
            pending[page_no] = page
            if commit:
                pages.update(pending)
                pending, total, good = {}, commit, i + 1
        self._checked = log[:32], good
        if total is None:
            return
        if total * size > MAX_TABLE:
            raise ValueError
        image.extend(bytes(max(0, total * size - len(image))))
        del image[total * size:]
        for page_no, page in pages.items():
            if 0 < page_no <= total:
                image[(page_no - 1) * size:page_no * size] = page

    @staticmethod
    def _sum(seed, data, order):
        a, b = seed
        for x, y in struct.iter_unpack(f"{order}2I", data):
            a = a + x + b & 0xffffffff
            b = b + y + a & 0xffffffff
        return [a, b]


# ---------- the reader ----------

class AgyReader:
    def __init__(self, home, machine, warn):
        self.home = Path(home)
        self.machine = machine
        self.warn = warn
        self.table = Table(self.home / "conversation_summaries.db")
        self.conversations = {}  # id -> Conversation
        self.children = {}       # id of a subagent -> what its parent tells about it
        self.processes = {}      # (pid, start ticks) -> agy process
        self.on_screen = {}      # conversation id -> process that shows it
        self.owners = {}         # conversation id -> process that works on it, shown or not
        self.helpers = {}        # id of a running helper agent -> (parent id, step)
        self._versions = {}
        self._descriptions = {}
        self._abouts, self._states = {}, {}  # of this refresh

    def read(self, now):
        """Sessions, subagents and activity in the shape of docs/DATA.md. now is in epoch ms."""
        self._abouts, self._states = {}, {}
        opened = self._find_processes(now)
        self.table.read()
        if self.table.error:
            self.warn("the table of agy sessions could not be read", self.table.error)
        self._find_conversations(now)
        self._read_files()
        # The database of a conversation is closed 30 s after the last write to it, also while a
        # background command runs or a subagent waits.
        self.owners = {key: process for key, process in self.owners.items()
                       if key in opened or self._state(key, process, now)[1]}
        self._find_children()
        return self._build(now)

    # ----- finding -----

    def _find_processes(self, now):
        """Which agy process has which conversation. Returns the ids with an open file."""
        root = os.path.realpath(self.home) + "/"
        processes, self.on_screen, opened = {}, {}, {}
        for pid in sorted(self.machine.procs):
            if not self._is_agy(pid):
                continue
            links = {link.removeprefix(root) for link in self._links(pid) if link.startswith(root)}
            start = self.machine.procs[pid][1]
            process = processes[pid, start] = {
                "pid": pid, "id": (pid, start), "started": self._started(start, now),
                # The daemon works for many sessions: its load says nothing about one of them.
                "shared": "daemon/cli-server.lock" in links,
                "version": self._version((pid, start), root, links)}
            for link in links:
                match = HELD.fullmatch(link)
                if match and shown_id(match[2]):
                    opened.setdefault(match[2], process)
                    if match[1] == "presence":
                        self.on_screen.setdefault(match[2], process)
        self.processes = processes
        self._versions = {k: v for k, v in self._versions.items() if k in processes}
        owners = {key: processes.get(p["id"]) for key, p in self.owners.items()}
        self.owners = {**{key: p for key, p in owners.items() if p}, **opened, **self.on_screen}
        return opened

    def _is_agy(self, pid):
        try:
            with open(f"{self.machine.root}/{pid}/cmdline", "rb") as f:
                return os.path.basename(f.read(4096).split(b"\0", 1)[0]) == b"agy"
        except OSError:
            return False

    def _links(self, pid):
        folder = f"{self.machine.root}/{pid}/fd"
        try:
            names = os.listdir(folder)
        except OSError:
            return
        for name in names:
            try:
                yield os.readlink(f"{folder}/{name}")
            except OSError:
                pass  # closed while we were looking

    def _started(self, ticks, now):
        try:
            with open(f"{self.machine.root}/uptime", "rb") as f:
                return now - int((float(f.read().split()[0]) - ticks / TICKS) * 1000)
        except (OSError, ValueError, IndexError):
            return 0

    def _version(self, process_id, root, links):
        """Only the head of a process's own log tells it."""
        if process_id not in self._versions:
            for link in links:
                if (re.fullmatch(r"log/cli-[\w.-]+\.log", link)
                        and mtime(Path(root + link)) is not None):
                    try:
                        with open(root + link, "rb") as f:
                            match = VERSION.search(f.read(4096))
                    except OSError:
                        continue
                    if match:
                        self._versions[process_id] = clean(match[1].decode())
        return self._versions.get(process_id)

    def _find_conversations(self, now):
        """Follow the transcripts of running sessions and all changed in the last 24 h."""
        # Every session has such a file, also after its end. Subagents never have one.
        self.sessions = {entry.name[:-5] for entry in scan(self.home / "presence", self.warn)
                         if entry.name.endswith(".lock")}
        old, self.conversations = self.conversations, {}
        for entry in scan(self.home / "brain", self.warn):
            key = shown_id(entry.name)
            path = f"{entry.path}/{TRANSCRIPT}"
            changed = key and mtime(Path(path))
            if changed is not None and (key in self.owners or changed >= now - DAY):
                self.conversations[key] = old.get(key) or Conversation(path, key)

    def _read_files(self):
        corrupt = bad = 0
        for conversation in self.conversations.values():
            self._read_file(conversation)
            for workflow in conversation.workflows.values():
                self._read_file(workflow["log"])
            corrupt += conversation.tail.corrupt
            bad += conversation.bad_rows
        if corrupt:
            self.warn(f"corrupt lines of agy skipped: {corrupt}")
        if bad:
            self.warn(f"agy rows with an unexpected shape skipped: {bad}")

    def _read_file(self, file):
        try:
            file.read()
        except FileNotFoundError:
            pass
        except Exception as error:
            self.warn("an agy file could not be read", error)

    def _find_children(self):
        """Subagents, and the helper agents of workflows."""
        children, helpers, descriptions = {}, {}, {}
        for key, conversation in self.conversations.items():
            for entry in scan(f"{self.home}/brain/{key}/.system_generated/subagents", self.warn):
                child = shown_id(entry.name.removesuffix(".json"))
                if child and child != key and entry.name.endswith(".json"):
                    about = descriptions[entry.path] = self._description(entry)
                    children[child] = {"parent": key, "workflow": None, "outcome": None, **about}
            for step, workflow in conversation.workflows.items():
                for child, (kind, label, outcome) in workflow["log"].agents.items():
                    if shown_id(child):
                        children[child] = {"parent": key, "workflow": workflow["name"],
                                           "outcome": outcome, "name": label, "type": kind}
        for key in self.conversations:
            # The log names a helper only when it ends. Until then its process tells whose it is,
            # if just one workflow runs there.
            about = self._about(key)
            if key in children or key in self.sessions:
                continue
            about = {"parent": about["parent"], "workflow": None, "outcome": None,
                     "name": about["name"], "type": about["agent"]}
            if about["parent"]:
                children[key] = about
            elif about["type"]:
                parent, step = self.helpers.get(key) or self._only_workflow(key) or (None, None)
                workflow = parent in self.conversations and (
                    self.conversations[parent].workflows.get(step))
                if workflow:
                    helpers[key] = parent, step
                    children[key] = {**about, "parent": parent, "workflow": workflow["name"]}
        # A subagent that the user opened on its own is a session for that time.
        self.children = {key: child for key, child in children.items() if key not in self.on_screen}
        self.helpers, self._descriptions = helpers, descriptions

    def _only_workflow(self, helper):
        """(conversation id, step) of the workflow that a running helper agent belongs to."""
        process, began = self.owners.get(helper), self.conversations[helper].first_at
        found = [(key, step) for key, owner in self.owners.items()
                 if process and began and owner["id"] == process["id"] and key in self.conversations
                 for step, workflow in self.conversations[key].workflows.items()
                 if workflow["open"] and process["started"] <= workflow["start"] <= began + SLACK]
        return found[0] if len(found) == 1 else None

    def _description(self, entry):
        """Name and type of a subagent. They never change, so the file is read once."""
        about = self._descriptions.get(entry.path)
        if about and about["type"]:
            return about
        found = {}
        try:
            st = entry.stat()
            if stat.S_ISREG(st.st_mode) and st.st_size <= MAX_JSON:
                with open(entry.path, "rb") as f:
                    found = as_dict(as_dict(json.load(f)).get("subagentDescriptor"))
        except (OSError, ValueError, RecursionError) as error:
            self.warn("a JSON file of agy could not be read", error)
        return {"name": clean(found.get("role"), 200), "type": clean(found.get("typeName"), 100)}

    # ----- states -----

    def _about(self, key):
        """What the table says about a conversation. Everything is empty when it says nothing."""
        if key not in self._abouts:
            self._abouts[key] = self._pick((self.table.rows or {}).get(key) or {})
        return self._abouts[key]

    @staticmethod
    def _pick(row):
        folder = None
        try:
            folder = as_list(json.loads(row.get("workspace_uris")))[0]
        except (TypeError, ValueError, IndexError, RecursionError):
            pass
        if isinstance(folder, str) and folder.startswith("file://"):
            folder = short(unquote(folder[7:]))
        else:
            folder = None
        return {
            "name": short(row.get("title"), 200) or short(row.get("preview"), 200), "cwd": folder,
            "agent": short(row.get("agent_name"), 100),
            "parent": shown_id(row.get("parent_conversation_id")),
            "kind": row and ("print" if row["non_top_level"] == 1 else "interactive") or None,
            "at": number(millis(row.get("last_modified_time"))), "status": row.get("status"),
            "waiting": row.get("has_waiting_steps") == 1, "more": row.get("not_fully_idle") == 1,
        }

    def _state(self, key, process, now):
        """(state, busy) of a conversation in its process. busy: also in the background."""
        if (key, process["id"]) not in self._states:
            self._states[key, process["id"]] = self._find_state(key, process, now)
        return self._states[key, process["id"]]

    def _find_state(self, key, process, now):
        about, conversation = self._about(key), self.conversations.get(key)
        turn = conversation and conversation.turn
        seen = max(about["at"] or 0, conversation and conversation.last_at or 0)
        if seen and seen < process["started"] - SLACK:
            return "idle", False  # left behind by an earlier process that was killed
        if about["waiting"]:
            return "waiting", True
        if about["status"] in BUSY:
            return "working", True
        if about["status"]:
            if about["status"] != IDLE:
                self.warn("unknown agy session status, shown as idle")
            elif turn and now - turn < TABLE_LAG and (about["at"] or 0) < turn:
                return "working", True  # the table does not know the new turn yet
            return "idle", about["more"]
        # Without the table an approval looks like a running tool, and an interruption like work.
        if turn and now - turn >= TABLE_LAG:
            self.warn("the state of an agy session is only known from its transcript")
        return ("working", True) if turn else ("idle", False)

    def _needs(self, key):
        """What a waiting conversation waits for, if its open tool calls tell."""
        conversation = self.conversations.get(key)
        asks = {call["name"] == "ask_question"
                for call in (conversation.calls.values() if conversation else ())}
        return {(True,): "input needed", (False,): "permission prompt"}.get(tuple(asks))

    # ----- building -----

    def _build(self, now):
        family = {}  # session id -> its subagents
        for key in self.children:
            root, seen = key, set()
            while root in self.children and root not in seen:
                seen.add(root)
                root = self.children[root]["parent"]
            if key in self.conversations and root not in self.children:
                family.setdefault(root, []).append(key)

        sessions, subagents, activity = [], [], {}
        for key in {**self.on_screen, **self.conversations}:
            if key in self.on_screen or key in self.sessions and not (
                    key in self.children or self._about(key)["parent"]):
                try:
                    session = self._session(key, family.get(key, []), now)
                    if session:
                        found = self._subagents(key, family.get(key, []), now)
                        activity[key] = self._activity(session, family.get(key, []), found, now)
                        sessions.append(session)
                        subagents += found if session["status"] != "ended" else []
                except Exception as error:
                    self.warn("an agy session could not be shown", error)
        return {"sessions": sessions, "subagents": subagents, "activity": activity}

    def _live(self, key, now):
        """The process of a running session. One that is not on screen runs while it is busy."""
        process = self.on_screen.get(key) or self.owners.get(key)
        if process and (key in self.on_screen or self._state(key, process, now)[1]):
            return process
        return None

    def _session(self, key, family, now):
        process, about = self._live(key, now), self._about(key)
        conversation = self.conversations.get(key)
        last_at = conversation.last_at if conversation else None
        own = process if key in self.on_screen and not process["shared"] else None
        cpu = memory = detail = tool = None
        if process:
            status = self._state(key, process, now)[0]
            since = max(about["at"] or 0, last_at or 0) or None
            if status == "waiting":
                detail = self._needs(key)
            else:
                waiting = [k for k in family if self._state(k, process, now)[0] == "waiting"]
                if waiting:
                    status = "waiting"
                    detail = ": ".join(filter(None, ("subagent", self._needs(waiting[0]))))
                    since = self._about(waiting[0])["at"]
                elif status == "working" and conversation:
                    since = self._working_since(conversation, since)
            if conversation and conversation.calls and status in ("working", "waiting"):
                call = conversation.calls[min(conversation.calls)]
                tool = {"name": call["name"], "summary": call["summary"],
                        "startedAt": conversation.called_at}
            if own:
                cpu, memory = self.machine.tree_usage(own["pid"])
        else:
            if last_at is None or last_at < now - DAY:
                return None
            status, since = "ended", last_at
        members = [c for c in (conversation, *map(self.conversations.get, family)) if c]
        return {
            "id": key, "program": "agy", "pid": own["pid"] if own else None,
            "name": about["name"] or (conversation.first_prompt if conversation else None),
            "kind": about["kind"], "status": status, "statusDetail": detail, "statusSince": since,
            "model": conversation.model if conversation else None,
            "cwd": about["cwd"] or (self._cwd(own["pid"]) if own else None),
            "contextTokens": conversation.context if conversation else None,
            "outputTokens60m": sum(n for c in members for at, n in c.tokens if at >= now - HOUR),
            "tool": tool,
            "lastPrompt": conversation.prompt if conversation else None,
            "lastReply": conversation.reply if conversation else None,
            "prs": [], "cpuPct": cpu, "memBytes": memory,
            "startedAt": conversation.first_at if conversation else None,
            "lastActivityAt": max((c.last_at or 0 for c in members), default=0) or about["at"],
            "version": process["version"] if process else None,
        }

    @staticmethod
    def _working_since(conversation, seen):
        """The transcript closes a turn about a second before the table does."""
        last = conversation.bars[-1] if conversation.bars else None
        just_over = last and seen - last[1] < TABLE_LAG
        return conversation.turn or (last[0] if just_over else seen)

    def _cwd(self, pid):
        try:
            return clean(os.readlink(f"{self.machine.root}/{pid}/cwd"))
        except OSError:
            return None

    def _activity(self, session, family, subagents, now):
        cutoff, conversation = now - DAY, self.conversations.get(session["id"])
        bars, tools, spans = [], [], []
        if conversation:
            for done, end in ((conversation.bars, 1), (conversation.long_tools, "end")):
                while done and done[0][end] < cutoff:
                    done.popleft()
            bars = [list(bar) for bar in conversation.bars]
            tools = [dict(tool) for tool in conversation.long_tools]
            if conversation.turn is not None:
                end = now if session["status"] == "working" else conversation.last_at
                bars.append([conversation.turn, end])
            began = conversation.called_at
            if session["tool"] and began is not None and now - began >= LONG_TOOL:
                tools += [{"name": call["name"], "start": began, "end": now}
                          for call in conversation.calls.values()]
        running = {a["id"] for a in subagents if a["status"] == "running"}
        for key in family:
            own = [list(span) for span in self.conversations[key].spans]
            if own and key in running and now - own[-1][1] <= AGENT_GAP:
                own[-1][1] = max(own[-1][1], now)
            spans += [span for span in own if span[1] >= cutoff]
        # A short turn begins and ends in the same second.
        bars = [[start, max(end, start + ROW_TIME)] for start, end in bars if end >= cutoff]
        return {"bars": sorted(bars),
                "tools": sorted(tools, key=lambda t: t["start"]), "agents": merge_spans(spans)}

    def _subagents(self, session_id, family, now):
        """The running ones and those that ended in the last hour."""
        process, found = self._live(session_id, now), []
        for key in family:
            child, conversation = self.children[key], self.conversations[key]
            turn = conversation.turn
            known = self._about(key)["status"] or (turn and now - turn < TABLE_LAG)
            if child["outcome"]:
                status = "done" if child["outcome"] == "done" else "stopped"
            elif process and known and self._state(key, process, now)[1]:
                status = "running"
            elif conversation.done and not self._about(key)["more"]:
                status = "done"  # else its background work died with an earlier process
            elif process and not known:
                status = "unknown"
            else:
                status = "stopped"
            if status == "running" or (conversation.last_at or 0) >= now - HOUR:
                found.append({
                    "id": key, "sessionId": session_id, "name": child["name"],
                    "type": child["type"], "status": status, "startedAt": conversation.first_at,
                    "lastActivityAt": conversation.last_at, "workflow": child["workflow"]})
        return found
