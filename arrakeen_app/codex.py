"""Reads the sessions of Codex CLI. Only ever reads. Its files are described in docs/DATA.md."""

import json
import os
import re
from collections import Counter, deque
from pathlib import Path

from .common import (DAY, HOUR, LONG_TOOL, LogFile, as_dict, as_list, clean, merge_spans, millis,
                     mtime, number, scan, shown_id, unescape)
from .machine import TICKS

ROLLOUT = re.compile(r"rollout-.{19}-([0-9a-f-]{36})\.jsonl")
# A line of /proc/locks: process, device, inode. Waiting processes have "->" and do not match.
LOCK = re.compile(r"\d+: FLOCK +ADVISORY +WRITE +(\d+) ([0-9a-f]+):([0-9a-f]+):(\d+) ")
CLOCK_MARGIN = 2000  # ms; the start of a process is known to about a second

# Newer models call one tool, exec, with JavaScript that calls the others.
SCRIPT_TOOL = re.compile(r"\btools\.(\w{1,100})\(")
SCRIPT_COMMAND = re.compile(  # what follows "tools.exec_command("
    r"""\s*\{(?:[^{}]*?,)??\s*+["']?cmd["']?\s*:\s*(["'`])((?:[^"'`\\]++|\\.|(?!\1)["'`])*+)\1""", re.S)
PATCHED = re.compile(r"\*\*\* (?:Add|Update|Delete) File: ([^\n\\\"'`]+)")
ESCALATED = re.compile(r"""sandbox_permissions["']?\s*:\s*["']require_escalated""")
# Not "message", which is encrypted, and not "chars", which is what a program gets typed in.
SUMMARY_KEYS = ("cmd", "command", "path", "task_name", "reason", "query", "url")
QUESTION = "input needed"
PERMISSION = "permission request"
WAITING = {"request_user_input": QUESTION, "request_permissions": PERMISSION}

# What the IDE and the question dialog put around the words of the user.
IDE_PREFIX = ("# Context from", "# Files mentioned")
IDE_REQUEST = re.compile(r"^## My request(?: for Codex)?:[ \t]*$", re.M)
ANSWER = re.compile(r"\s*<send_user_message_question_reply>(.*?)"
                    r"</send_user_message_question_reply>", re.S)


# ---------- texts ----------

def joined(item):
    """The text of a message. Images are parts without text."""
    parts = [as_dict(p).get("text") for p in as_list(item.get("content"))]
    return "\n".join(p for p in parts if isinstance(p, str))


def typed(text):
    """The words of the user, without what was put around them."""
    if text.startswith(IDE_PREFIX):
        return IDE_REQUEST.split(text, maxsplit=1)[-1]
    if reply := ANSWER.match(text):
        try:
            answers = [as_dict(a).get("answer") for a in as_list(json.loads(reply[1]))]
        except (ValueError, RecursionError):
            return text
        return "\n".join(a for a in answers if isinstance(a, str)) + text[reply.end():]
    return text


def call_name(call):
    """The tool that a call uses first, and whether it is the only one."""
    names = SCRIPT_TOOL.findall(call["input"]) if isinstance(call.get("input"), str) else []
    if call.get("name") == "exec" and names:
        return names[0], len(set(names)) == 1
    return call.get("name"), True


def call_summary(call):
    """What the tool of call_name() does."""
    script = call.get("input")
    if isinstance(script, str):
        first = SCRIPT_TOOL.search(script) if call.get("name") == "exec" else None
        if first and first[1] == "exec_command":
            if command := SCRIPT_COMMAND.match(script, first.end()):
                return unescape(command[2])
        elif not first or first[1] == "apply_patch":
            if patched := PATCHED.search(script):
                return patched[1]
        lines = (line.strip() for line in (clean(script) or "").splitlines())
        return next((line for line in lines if line and not line.startswith("//")), None)
    try:
        arguments = as_dict(json.loads(call.get("arguments")))
    except (TypeError, ValueError, RecursionError):
        return None
    for question in as_list(arguments.get("questions")):
        return as_dict(question).get("title") or as_dict(question).get("question")
    for key in SUMMARY_KEYS:
        value = arguments.get(key)
        if isinstance(value, list):
            value = " ".join(map(str, value))
        if isinstance(value, str) and value.strip():
            return value
    return None


# ---------- one object per file ----------

class Names(LogFile):
    """session_index.jsonl. The last row of an id counts."""

    def clear(self):
        super().clear()
        self.names = {}

    def on_row(self, row):
        if isinstance(row.get("id"), str) and isinstance(row.get("thread_name"), str):
            self.names.pop(row["id"], None)
            self.names[row["id"]] = row["thread_name"]
            if len(self.names) > 10_000:
                del self.names[next(iter(self.names))]


class Thread(LogFile):
    """The rollout file of a session, or of a subagent."""

    def __init__(self, path, thread_id):
        self.id = thread_id
        self.cutoff = 0
        super().__init__(path)

    def clear(self):
        super().clear()
        self.header = None
        self.headless = False   # rows, but none that says what this is
        self.last_at = None     # newest row
        self.worked_at = None   # newest row that is work of a turn
        self.model = self.cwd = self.context = None
        self.asks_user = ()     # what needs the approval of the user, not of the reviewer
        self.first_prompt = self.prompt = self.reply = None
        self._raw_first = self._raw_prompt = self._raw_reply = None
        self.turn = self.turn_id = None  # start and id of the unfinished turn
        self.ended_at = None    # end of the last turn
        self.aborted = False
        self.question = False   # asked without waiting for the answer
        self.calls = {}         # call id -> call without a result
        self.bars = deque(maxlen=5000)
        self.long_tools = deque(maxlen=5000)
        self.tokens = {}        # response id -> (at, output tokens, session id)
        self.counted = False

    def read_new(self, now):
        self.cutoff = now - HOUR
        self.read()

    def finish(self):
        # Masking is the slow part, so only the texts that survived the read are masked.
        if self._raw_first is not None:
            self.first_prompt = clean(typed(self._raw_first), 200)
        if self._raw_prompt is not None:
            self.prompt = clean(typed(self._raw_prompt), 600)
        if self._raw_reply is not None:
            self.reply = clean(self._raw_reply, 600)
        self._raw_first = self._raw_prompt = self._raw_reply = None
        for call in self.calls.values():
            if "raw" in call:
                raw = call.pop("raw")
                name, only = call_name(raw)
                call["name"], call["summary"] = clean(name, 100), clean(call_summary(raw), 160)
                call["waits"] = WAITING.get(name) if only and isinstance(name, str) else None
                call["escalated"] = any(ESCALATED.search(raw[k]) for k in ("input", "arguments")
                                        if isinstance(raw.get(k), str))
        self.tokens = {k: v for k, v in self.tokens.items() if v[0] >= self.cutoff}

    def on_row(self, row):
        kind, data = row.get("type"), as_dict(row.get("payload"))
        at = millis(row.get("timestamp"))
        if self.header is None:
            if kind == "session_meta" and data.get("id") == self.id:
                self.header = self._header(data, at)
            else:
                self.headless = True
                return
        elif (number(row.get("ordinal")) or 0) < self.header["firstOwn"]:
            return  # a subagent's file begins with a copy of its parent's rows
        if kind == "turn_context":
            self._context(data)
        elif kind == "token_usage_record":
            self._usage(data, at)
        elif kind == "event_msg":
            self._event(data, at)
        elif kind == "response_item":
            self._item(data, at)
        if at is not None:
            self.last_at = max(self.last_at or at, at)

    def _header(self, data, at):
        source = data.get("source")
        subagent = as_dict(source).get("subagent")
        spawn = as_dict(as_dict(subagent).get("thread_spawn"))
        parents = (data.get("session_id"), data.get("parent_thread_id"),
                   spawn.get("parent_thread_id"))
        path = spawn.get("agent_path")
        role = spawn.get("agent_role") or as_dict(subagent).get("other") or subagent
        kind = clean(data.get("originator"), 40)
        if source == "exec":
            kind = "exec"
        elif source == "cli" or kind == "codex-tui":
            kind = "interactive"
        return {
            "session": not isinstance(source, dict) or "custom" in source,
            "parent": next((p for p in parents if isinstance(p, str) and p != self.id), None),
            "firstOwn": number(data.get("subagent_history_start_ordinal")) or 0,
            "startedAt": millis(data.get("timestamp")) or at,
            "cwd": clean(data.get("cwd")), "version": clean(data.get("cli_version"), 40),
            "kind": kind, "type": clean(role, 100),
            "name": clean(path.rsplit("/", 1)[-1], 200) if isinstance(path, str) else None,
        }

    def _context(self, data):
        self.model = data.get("model") or self.model
        self.cwd = data.get("cwd") or self.cwd
        policy, self.asks_user = data.get("approval_policy"), ()
        if data.get("approvals_reviewer") == "user" and policy != "never":
            rules = as_dict(as_dict(policy).get("granular"))
            self.asks_user = [rule for rule in ("sandbox_approval", "request_permissions")
                              if not rules or rules.get(rule) is True]

    def _usage(self, data, at):
        count = number(as_dict(data.get("usage")).get("output_tokens"))
        response, session = data.get("response_id"), data.get("session_id")
        if isinstance(response, str) and count is not None and at is not None:
            self.counted = True
            self.worked_at = at
            if at >= self.cutoff:
                self.tokens[response] = (at, count, session if isinstance(session, str) else
                                         self.header["parent"] or self.id)

    def _event(self, data, at):
        kind = data.get("type")
        if kind == "task_started" and at is not None:
            self._end_turn(self.worked_at)  # a killed process never wrote the end
            self.turn, self.turn_id = at, data.get("turn_id")
            self.calls, self.question = {}, False
        elif kind in ("task_complete", "turn_aborted"):
            if self.turn is not None and data.get("turn_id") == self.turn_id:
                self._end_turn(at)
                self.aborted = kind == "turn_aborted"
        elif kind == "token_count":
            usage = as_dict(as_dict(data.get("info")).get("last_token_usage"))
            # Right after a compaction there is only a total.
            self.context = (number(usage.get("input_tokens")) or number(usage.get("total_tokens"))
                            or self.context)
        elif kind == "item_completed":
            item = as_dict(data.get("item"))
            if item.get("type") == "UserMessage":
                self._raw_prompt, self.question = joined(item), False
                if self.first_prompt is None and not self._raw_first:
                    self._raw_first = self._raw_prompt
            elif item.get("type") == "AgentMessage" and joined(item).strip():
                self._raw_reply = joined(item)
        else:
            return
        self.worked_at = at or self.worked_at

    def _end_turn(self, at):
        if self.turn is not None:
            if at is not None and at > self.turn:
                self.bars.append([self.turn, at])
            self.ended_at = at
        self.turn = None

    def _item(self, data, at):
        kind, call_id = data.get("type"), data.get("call_id")
        if not isinstance(call_id, str) or not isinstance(kind, str):
            return
        if kind in ("custom_tool_call", "function_call"):
            if len(self.calls) < 1000:
                self.calls[call_id] = {"startedAt": at, "raw": data}
            self.question |= data.get("name") == "request_user_input_async"
        elif kind.endswith("_call_output"):
            call = self.calls.pop(call_id, None)
            start = call and call["startedAt"]
            if start and at and at - start >= LONG_TOOL:
                name = call["name"] if "name" in call else clean(call_name(call["raw"])[0], 100)
                self.long_tools.append({"name": name, "start": start, "end": at})
        self.worked_at = at or self.worked_at


# ---------- the reader ----------

class CodexReader:
    def __init__(self, home, machine, warn):
        self.home = Path(home)
        self.machine = machine
        self.warn = warn
        self.threads = {}  # thread id -> Thread
        self.names = Names(self.home / "session_index.jsonl")

    def read(self, now):
        """Sessions, subagents and activity in the shape of docs/DATA.md. now is in epoch ms."""
        nothing = {"sessions": [], "subagents": [], "activity": {}}
        locks = scan(self.home / "thread-writer-locks", self.warn)
        holders = self._holders(locks)
        self._find_files(holders, now)
        if not self.threads:
            return nothing
        if not locks:
            self.warn("Codex sessions are not shown: without its lock files, "
                      "running and ended ones look the same")
            return nothing
        self._read_files(now)
        return self._build(holders, now)

    # ----- processes -----

    def _holders(self, locks):
        """Thread id -> the process that has it open. It holds a lock for as long as it does; the
        lock file itself can stay behind."""
        locks = [(shown_id(e.name[:-5]), e) for e in locks if e.name.endswith(".lock")]
        locks = [(thread_id, e) for thread_id, e in locks if thread_id]
        if not locks:
            return {}
        held = {}  # inode -> [(device, pid)]
        with open(f"{self.machine.root}/locks") as f:
            for m in filter(None, map(LOCK.match, f)):
                held.setdefault(int(m[4]), []).append(
                    (os.makedev(int(m[2], 16), int(m[3], 16)), int(m[1])))
        with open(f"{self.machine.root}/stat", "rb") as f:
            boot = re.search(rb"^btime (\d+)", f.read(), re.M)
        processes, holders = {}, {}
        for thread_id, entry in locks:
            try:
                st = entry.stat()
            except OSError:
                continue
            for device, pid in held.get(st.st_ino, ()):
                # Some file systems (btrfs) show another device here than in stat.
                if device == st.st_dev or self._has_open(pid, st):
                    if pid not in processes:
                        processes[pid] = self._process(pid, boot and int(boot[1]) * 1000)
                    if processes[pid]:
                        holders[thread_id] = processes[pid]
        return holders

    def _has_open(self, pid, st):
        try:
            with os.scandir(f"{self.machine.root}/{pid}/fd") as files:
                return any(os.path.samestat(st, os.stat(f.path)) for f in files)
        except OSError:
            return False

    def _process(self, pid, boot):
        """None if it is gone. A server has many threads, so its CPU and memory are nobody's."""
        try:
            with open(f"{self.machine.root}/{pid}/cmdline", "rb") as f:
                server = b"app-server" in f.read().split(b"\0")
        except FileNotFoundError:
            return None
        except OSError:
            server = True  # not ours, so nothing is known about it
        proc = self.machine.procs.get(pid)
        return {"pid": pid, "server": server or proc is None,
                "startedAt": boot + proc[1] * 1000 // TICKS if boot and proc else None}

    # ----- files -----

    def _find_files(self, holders, now):
        """Follow the threads that a process has open and everything changed in the last 24 h."""
        folders = [self.home / "sessions"]
        for _ in ("year", "month", "day"):  # of the start, so a running one can be in an old folder
            folders = [e.path for folder in folders for e in scan(folder, self.warn)
                       if e.name.isdigit()]
        found = {}
        for folder in folders:
            for entry in scan(folder, self.warn):
                match = ROLLOUT.fullmatch(entry.name)
                if not match or not shown_id(match[1]):
                    continue
                changed = mtime(entry)
                if changed is not None and (match[1] in holders or changed >= now - DAY):
                    found[match[1]] = max(found.get(match[1], (0, "")), (changed, entry.path))
        old = self.threads
        self.threads = {
            thread_id: old[thread_id] if thread_id in old and old[thread_id].tail.path == path
            else Thread(path, thread_id) for thread_id, (_, path) in found.items()}

    def _read_files(self, now):
        corrupt = bad = 0
        for f in (self.names, *self.threads.values()):
            try:
                f.read() if f is self.names else f.read_new(now)
            except FileNotFoundError:
                pass
            except Exception as error:
                self.warn("a Codex file could not be read", error)
            corrupt += f.tail.corrupt
            bad += f.bad_rows
        if corrupt:
            self.warn(f"corrupt Codex lines skipped: {corrupt}")
        if bad:
            self.warn(f"Codex rows with an unexpected shape skipped: {bad}")

    # ----- building the result -----

    def _build(self, holders, now):
        sessions, agents, tokens = {}, {}, {}
        for t in self.threads.values():
            tokens.update(t.tokens)  # a response can be in two files, so count it by its id
            if t.header is None:
                if t.headless:
                    self.warn("a Codex file without its first row was skipped")
            elif t.header["session"]:
                sessions[t.id] = t
            elif t.header["parent"]:
                agents.setdefault(t.header["parent"], []).append(t)
        output = Counter()
        for _, count, session_id in tokens.values():
            output[session_id] += count
        threads_of = Counter(holders[i]["pid"] for i in sessions if i in holders)

        result = {"sessions": [], "subagents": [], "activity": {}}
        for t in sessions.values():
            holder, own = holders.get(t.id), agents.get(t.id, [])
            if not holder and (t.last_at or 0) < now - DAY:
                continue
            try:
                alone = holder and not holder["server"] and threads_of[holder["pid"]] == 1
                session = self._session(t, holder, alone, own, output[t.id])
                subagents = [self._subagent(a, holders.get(a.id)) for a in own] if holder else []
                activity = self._activity(t, session["status"], own, holders, now)
            except Exception as error:
                self.warn("a Codex session could not be shown", error)
                continue
            result["sessions"].append(session)
            result["subagents"] += [a for a in subagents if a["status"] == "running"
                                    or (a["lastActivityAt"] or 0) >= now - HOUR]
            result["activity"][t.id] = activity
        return result

    @staticmethod
    def _in_turn(t, holder):
        """A turn cannot outlive its process, but its row stays open after a crash."""
        return bool(t.turn is not None and holder and
                    (holder["startedAt"] or 0) <= t.turn + CLOCK_MARGIN)

    def _status(self, t, holder):
        """(status, detail, since)"""
        if not holder:
            return "ended", None, t.last_at
        if not self._in_turn(t, holder):
            return "idle", None, (t.worked_at if t.turn is not None else t.ended_at) or t.last_at
        calls = t.calls.values()
        for call in calls:
            # The automatic reviewer answers for the user, and without rules to ask, Codex itself.
            if call["waits"] and (call["waits"] != PERMISSION
                                  or "request_permissions" in t.asks_user):
                return "waiting", call["waits"], call["startedAt"]
            if t.question and call["name"] == "sleep":
                return "waiting", QUESTION, call["startedAt"]
        # No file tells whether the user has answered yet, so this stays "working".
        unsure = "sandbox_approval" in t.asks_user and any(call["escalated"] for call in calls)
        return "working", "may be waiting for approval" if unsure else None, t.turn

    def _session(self, t, holder, alone, agents, tokens):
        status, detail, since = self._status(t, holder)
        cpu, memory = self.machine.tree_usage(holder["pid"]) if alone else (None, None)
        calls = t.calls.values() if status in ("working", "waiting") else ()
        call = max(calls, key=lambda c: c["startedAt"] or 0, default=None)
        header = t.header
        return {
            "id": t.id, "program": "codex", "pid": holder["pid"] if alone else None,
            "name": clean(self.names.names.get(t.id), 200) or t.first_prompt,
            "kind": header["kind"],
            "status": status, "statusDetail": detail, "statusSince": since,
            "model": clean(t.model, 100), "cwd": clean(t.cwd) or header["cwd"],
            "contextTokens": t.context,
            # Versions before 0.151 do not write the tokens of each response.
            "outputTokens60m": tokens if t.counted or t.context is None else None,
            "tool": call and {k: call[k] for k in ("name", "summary", "startedAt")},
            "lastPrompt": t.prompt, "lastReply": t.reply, "prs": [],
            "cpuPct": cpu, "memBytes": memory, "startedAt": header["startedAt"],
            "lastActivityAt": max((x.last_at or 0 for x in (t, *agents))) or None,
            "version": header["version"],
        }

    def _subagent(self, t, holder):
        if self._in_turn(t, holder):
            status = "running"
        elif t.turn is not None or t.aborted:
            status = "stopped"
        else:
            status = "done" if t.ended_at else "unknown"
        return {"id": t.id, "sessionId": t.header["parent"], "name": t.header["name"],
                "type": t.header["type"], "status": status, "startedAt": t.header["startedAt"],
                "lastActivityAt": t.last_at, "workflow": None}

    def _activity(self, t, status, agents, holders, now):
        tools = [dict(tool) for tool in t.long_tools if tool["end"] >= now - DAY]
        if status in ("working", "waiting"):
            tools += [{"name": c["name"], "start": c["startedAt"], "end": now}
                      for c in t.calls.values()
                      if c["startedAt"] is not None and now - c["startedAt"] >= LONG_TOOL]
        return {"bars": self._turns(t, status == "working", now),
                "tools": sorted(tools, key=lambda tool: tool["start"]),
                "agents": merge_spans([turn for a in agents for turn in self._turns(
                    a, self._in_turn(a, holders.get(a.id)), now)])}

    @staticmethod
    def _turns(t, working, now):
        """The turns of the last 24 h. An unfinished one ends now, or at its last row."""
        turns = [list(bar) for bar in t.bars]
        end = now if working else t.worked_at
        if t.turn is not None and end is not None and end > t.turn:
            turns.append([t.turn, end])
        return sorted(turn for turn in turns if turn[1] >= now - DAY)
