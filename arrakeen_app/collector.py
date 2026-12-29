"""Builds the snapshot described in docs/DATA.md. Only ever reads."""

import json
import os
import re
import stat
import threading
import time
from collections import Counter, deque
from pathlib import Path

from .agy import AgyReader
from .codex import CodexReader
from .common import (AGENT_GAP, DAY, HOUR, LONG_TOOL, MAX_JSON, LogFile, as_dict, as_list, clean,
                     merge_spans, millis, mtime, number, safe_name, scan, shown_id, version_key)
from .machine import Machine

MAIN_ROWS = ("assistant", "user", "attachment", "call-started", "last-prompt", "pr-link",
             "system", "custom-title", "agent-name", "ai-title")
TITLE_ROWS = {"custom-title": "customTitle", "agent-name": "agentName", "ai-title": "aiTitle"}
# Rows of commands that Claude Code handles itself.
LOCAL_COMMAND = ("<command-name>", "<local-command-")
# The first of these found in a tool's input becomes the tool summary.
SUMMARY_KEYS = ("description", "command", "file_path", "notebook_path", "pattern", "query",
                "url", "summary", "skill", "subject", "path", "prompt", "message")


# ---------- small helpers ----------

def blocks(message, kind):
    return [b for b in as_list(as_dict(message).get("content"))
            if isinstance(b, dict) and b.get("type") == kind]


def tool_summary(tool_input):
    for key in SUMMARY_KEYS:
        value = as_dict(tool_input).get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def session_order(s):
    return s["status"] == "ended", -(s["startedAt"] or 0), s["id"]


def subagent_order(a):
    return a["startedAt"] or 0, a["id"]


# ---------- one object per file ----------

class Journal(LogFile):
    """Start and result rows of one workflow run."""
    wanted = ("started", "result")

    def clear(self):
        super().clear()
        self.started, self.results = set(), set()

    def on_row(self, row):
        group = {"started": self.started, "result": self.results}.get(row.get("type"))
        if group is not None and isinstance(row.get("agentId"), str):
            group.add(row["agentId"])


class Transcript(LogFile):
    """What main and subagent transcripts have in common."""
    wanted = ("assistant", "user")

    def __init__(self, path, session_id, shared):
        self.session_id = session_id
        self.shared = shared
        super().__init__(path)

    def clear(self):
        super().clear()
        self.first_at = self.last_at = None

    def touch(self, at):
        if at is not None:
            self.first_at = self.first_at or at
            self.last_at = max(self.last_at or at, at)

    def count_tokens(self, message, at):
        tokens = number(as_dict(message.get("usage")).get("output_tokens"))
        if message.get("id") and tokens is not None and at is not None:
            self.shared.add_tokens(message["id"], at, tokens, self.session_id)


class AgentTranscript(Transcript):
    def __init__(self, path, session_id, shared, agent_id, run_id):
        self.agent_id, self.run_id = agent_id, run_id
        super().__init__(path, session_id, shared)

    def clear(self):
        super().clear()
        self.spans = deque(maxlen=200)  # periods of work: a continued subagent has several

    def on_row(self, row):
        if row.get("type") not in self.wanted:
            return
        at = millis(row.get("timestamp"))
        self.touch(at)
        if at is not None:
            if self.spans and at - self.spans[-1][1] <= AGENT_GAP:
                self.spans[-1][1] = max(self.spans[-1][1], at)
            else:
                self.spans.append([at, at])
        message = as_dict(row.get("message"))
        if row["type"] == "assistant" and message.get("model") != "<synthetic>":
            self.count_tokens(message, at)


class MainTranscript(Transcript):
    wanted = MAIN_ROWS

    def clear(self):
        super().clear()
        self.model = self.context = self.cwd = self.version = None
        self.titles = {}
        self.prompt = self.reply = None
        self._raw_prompt = self._raw_reply = None
        self.prs = {}
        self.open_calls = {}    # tool use id -> call
        self.dropped_calls = {}  # calls of a turn that ended before their results came
        self.closed_ids = deque(maxlen=200)
        self.long_tools = deque(maxlen=5000)
        self.bars = deque(maxlen=5000)
        self.turn = None        # start of the unfinished turn
        self.done_agents = set()
        self.run_names = {}

    def finish(self):
        # Masking is the slow part, so only the texts that survived the read are masked.
        if self._raw_prompt is not None:
            self.prompt = clean(self._raw_prompt, 600)
        if self._raw_reply is not None:
            self.reply = clean(self._raw_reply, 600)
        self._raw_prompt = self._raw_reply = None
        for call in [*self.open_calls.values(), *self.dropped_calls.values()]:
            if "raw" in call:
                call["summary"] = clean(call.pop("raw"), 160)

    def on_row(self, row):
        kind = row.get("type")
        if kind not in self.wanted or row.get("isSidechain") is True:
            return
        at = millis(row.get("timestamp"))
        if kind == "assistant":
            self._assistant(row, at)
        elif kind == "user":
            self._user(row, at)
        elif kind == "attachment":
            self._origin(as_dict(row.get("attachment")).get("origin"), at)
        elif kind == "call-started":
            self._open_call(row.get("toolUseId"), row.get("name"), row.get("input"), at)
        elif kind == "last-prompt":
            if isinstance(row.get("lastPrompt"), str):
                self._raw_prompt = row["lastPrompt"]
        elif kind == "pr-link":
            self._pull_request(row)
        elif kind == "system":
            if row.get("subtype") == "turn_duration" and at is not None:
                if self.turn is None:
                    self.turn = at - (number(row.get("durationMs")) or 0)
                self._end_turn(at)
                self.touch(at)
        elif isinstance(row.get(TITLE_ROWS[kind]), str):
            self.titles[kind] = clean(row[TITLE_ROWS[kind]], 200)

    def _seen(self, row, at):
        self.touch(at)
        self.cwd = row.get("cwd") or self.cwd
        self.version = row.get("version") or self.version

    def _assistant(self, row, at):
        message = as_dict(row.get("message"))
        if self.turn is None:
            self.turn = at  # some turns start without a prompt row
        self._seen(row, at)
        if message.get("model") == "<synthetic>":
            return
        self.model = message.get("model") or self.model
        usage = as_dict(message.get("usage"))
        if usage:
            self.context = sum(number(usage.get(k)) or 0 for k in (
                "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
        self.count_tokens(message, at)
        for block in blocks(message, "text"):
            if isinstance(block.get("text"), str) and block["text"].strip():
                self._raw_reply = block["text"]
        for block in blocks(message, "tool_use"):
            self._open_call(block.get("id"), block.get("name"), block.get("input"), at)

    def _user(self, row, at):
        message = as_dict(row.get("message"))
        results = blocks(message, "tool_result")
        outcome = as_dict(row.get("toolUseResult"))
        for block in results:
            self._close_call(block.get("tool_use_id"), at, outcome)
        if outcome.get("status") == "completed" and isinstance(outcome.get("agentId"), str):
            self.done_agents.add(outcome["agentId"])
        if safe_name(outcome.get("runId")) and isinstance(outcome.get("workflowName"), str):
            self.run_names[outcome["runId"]] = clean(outcome["workflowName"], 200)
        self._origin(row.get("origin"), at)

        if not results and not row.get("isCompactSummary") and at is not None:
            content = message.get("content")
            text = content if isinstance(content, str) else "".join(
                str(b.get("text", "")) for b in blocks(message, "text"))
            if text.startswith("[Request interrupted"):
                self._end_turn(at)
            elif text.startswith(LOCAL_COMMAND) and not (
                    row.get("origin") or row.get("promptSource")):
                pass  # such as /model: no turn, and it can come while one runs
            elif row.get("origin") or row.get("promptSource") or not row.get("isMeta"):
                # Peer messages and task notifications can arrive while a tool still runs.
                sender = as_dict(row.get("origin")).get("kind")
                if sender in (None, "human") or self.turn is None or not self.open_calls:
                    self._end_turn(self.last_at)  # the previous turn never got its end row
                    self.turn = at
        self._seen(row, at)

    def _end_turn(self, at):
        if self.turn is not None and at is not None and at > self.turn:
            self.bars.append([self.turn, at])
        self.turn = None
        self.dropped_calls, self.open_calls = self.open_calls, {}

    def _open_call(self, use_id, name, tool_input, at):
        if not use_id or use_id in self.open_calls or use_id in self.closed_ids:
            return
        call = {"name": clean(name, 100), "startedAt": at, "raw": tool_summary(tool_input)}
        if name == "SendMessage":
            body = as_dict(tool_input)
            text = body.get("message")
            call["text"] = clean(text if isinstance(text, str) else body.get("summary"), 1000)
            call["to"] = clean(body.get("to"), 200)
        self.open_calls[use_id] = call

    def _close_call(self, use_id, at, outcome):
        call = self.open_calls.pop(use_id, None) or self.dropped_calls.pop(use_id, None)
        self.closed_ids.append(use_id)
        if not call or at is None:
            return
        start = call["startedAt"]
        if start is not None and at - start >= LONG_TOOL:
            self.long_tools.append({"name": call["name"], "start": start, "end": at})
        if "text" in call and shown_id(outcome.get("msg_id")):
            self.shared.sent(outcome["msg_id"], start or at, self.session_id,
                             call["to"], call["text"])

    def _origin(self, origin, at):
        origin = as_dict(origin)
        if origin.get("kind") != "peer":
            return
        if origin.get("senderTaskId"):  # from a subagent, not from another session
            if origin.get("handback"):
                self.done_agents.add(origin["senderTaskId"])
        elif shown_id(origin.get("msg_id")) and at is not None:
            self.shared.received(origin, at, self.session_id)

    def _pull_request(self, row):
        url = row.get("prUrl")
        # No user:password@ part, no spaces.
        if isinstance(url, str) and re.fullmatch(r"https://[^\s/@]+(/\S*)?", url):
            if url in self.prs or len(self.prs) < 50:
                self.prs[url] = {"repo": clean(row.get("prRepository"), 200),
                                 "number": number(row.get("prNumber")), "url": clean(url)}


class Shared:
    """Facts that join several files: tokens per API message, messages between sessions."""

    def __init__(self):
        # A forked transcript repeats rows of its original, so facts keep every session that has them.
        self.tokens = {}    # API message id -> [at, output tokens, session ids]
        self.messages = {}  # msg_id -> message
        self.cutoff = 0

    def prune(self, cutoff):
        self.cutoff = cutoff
        self.tokens = {k: v for k, v in self.tokens.items() if v[0] >= cutoff}
        self.messages = {k: v for k, v in self.messages.items() if v["at"] >= cutoff}

    def add_tokens(self, message_id, at, tokens, session_id):
        if at < self.cutoff:
            return
        entry = self.tokens.setdefault(message_id, [at, tokens, set()])
        entry[1] = max(entry[1], tokens)  # rows of one message rarely differ; the last is largest
        entry[2].add(session_id)

    def _message(self, msg_id, at):
        if at < self.cutoff:
            return {}
        return self.messages.setdefault(msg_id, {
            "at": at, "from": set(), "to": set(), "fromName": None, "toName": None,
            "text": None, "peer": None})

    def sent(self, msg_id, at, session_id, to_name, text):
        m = self._message(msg_id, at)
        if m:
            m.update(at=at, toName=to_name, text=text or m["text"])
            m["from"].add(session_id)

    def received(self, origin, at, session_id):
        m = self._message(origin["msg_id"], at)
        if m:
            m["to"].add(session_id)
            m["fromName"] = clean(origin.get("name"), 200)
            m["text"] = m["text"] or clean(origin.get("body"), 1000)
            m["peer"] = (number(origin.get("verifiedPeerPid")),
                         str(origin.get("verifiedPeerProcStart")))


# ---------- the collector ----------

class Collector:
    def __init__(self, claude_dir, proc_root="/proc", now=time.time, codex_dir=None, agy_dir=None):
        self.dir = Path(claude_dir)
        self.machine = Machine(proc_root)
        self.readers = {}   # the other programs; one without a folder is not read
        if codex_dir is not None:
            self.readers["codex"] = CodexReader(codex_dir, self.machine, self._warn)
        if agy_dir is not None:
            self.readers["agy"] = AgyReader(agy_dir, self.machine, self._warn)
        self.now = now
        self.shared = Shared()
        self.mains = {}     # path -> MainTranscript
        self.agents = {}    # path -> AgentTranscript
        self.journals = {}  # path -> Journal
        self.live = {}      # session id -> record from sessions/<pid>.json
        self.peers = {}     # (pid, procStart) -> session id, also for processes that ended
        self._json_cache = {}
        self._json_used = set()
        self._warnings = Counter()
        self._machine_summary = None
        self._snapshot = None
        self._lock = threading.RLock()

    def snapshot(self):
        """The result of the last refresh."""
        with self._lock:
            if self._snapshot is None:
                self.refresh()
            return self._snapshot

    def refresh(self):
        with self._lock:
            now = int(self.now() * 1000)
            self._warnings = Counter()
            self._json_used = set()
            self.shared.prune(now - DAY)
            try:
                self.machine.sample()
                self._machine_summary = self.machine.summary()
            except Exception as error:
                self._warn("machine data could not be read", error)
            self._find_live()
            self._find_files(now)
            self._read_files()
            self._snapshot = self._build(now)
            self._json_cache = {p: self._json_cache[p] for p in self._json_used}

    def _warn(self, text, error=None):
        """Never put file contents or paths in a warning."""
        self._warnings[f"{text} ({type(error).__name__})" if error else text] += 1

    def _json(self, path, pick):
        """pick(content) of a small JSON file, parsed again only after a change."""
        path = str(path)
        try:
            st = os.stat(path)
        except OSError:
            return None
        if not stat.S_ISREG(st.st_mode):  # opening a pipe would hang
            return None
        signature = (st.st_ino, st.st_size, st.st_mtime_ns)
        old = self._json_cache.get(path)
        # Two writes in one clock tick can leave the same time and size ("busy", "idle"),
        # so a file changed just now is always parsed again.
        if not old or old[0] != signature or time.time() - st.st_mtime < 2:
            value = old[1] if old else None  # keep the last good value while a file is rewritten
            error = None
            try:
                if st.st_size > MAX_JSON:
                    raise ValueError
                with open(path, "rb") as f:
                    value = pick(as_dict(json.load(f)))
            except Exception as e:
                error = e
            old = self._json_cache[path] = (signature, value, error)
        if old[2]:
            self._warn("a JSON file could not be read", old[2])
        self._json_used.add(path)
        return old[1]

    # ----- finding sessions and files -----

    def _find_live(self):
        live = {}
        try:
            names = os.listdir(self.dir / "sessions")
        except OSError as error:
            names = []
            # Someone who uses only another program has no Claude folder.
            if os.path.exists(self.dir) or not any(
                    os.path.exists(reader.home) for reader in self.readers.values()):
                self._warn("the sessions folder could not be read", error)
        for name in names:
            if not re.fullmatch(r"\d+\.json", name):  # the folder also holds key files
                continue
            record = self._json(self.dir / "sessions" / name, self._pick_session)
            if not record or not self.machine.alive(record["pid"], record["procStart"]):
                continue
            self.peers[record["pid"], record["procStart"]] = record["id"]
            other = live.get(record["id"])
            if not other or (record["statusSince"] or 0) >= (other["statusSince"] or 0):
                live[record["id"]] = record
        self.live = live
        while len(self.peers) > 1000:
            del self.peers[next(iter(self.peers))]

    @staticmethod
    def _pick_session(d):
        session_id, pid = shown_id(d.get("sessionId")), number(d.get("pid"))
        if not session_id or pid is None:
            raise ValueError
        return {
            "id": session_id, "pid": pid, "procStart": str(d.get("procStart")),
            "name": clean(d.get("name"), 200), "kind": clean(d.get("kind"), 40),
            "status": d.get("status"), "waitingFor": clean(d.get("waitingFor"), 300),
            "statusSince": number(d.get("statusUpdatedAt")),
            "startedAt": number(d.get("startedAt")), "cwd": clean(d.get("cwd")),
            "version": clean(d.get("version"), 40), "jobId": safe_name(d.get("jobId")),
            "socket": d.get("messagingSocketPath"),
        }

    def _find_files(self, now):
        """Follow transcripts of live sessions and everything changed in the last 24 h."""
        mains, agents = [], []
        for project in scan(self.dir / "projects", self._warn):
            for entry in scan(project.path, self._warn):
                if entry.name.endswith(".jsonl"):
                    session_id = shown_id(entry.name[:-6])
                    if not session_id:
                        continue
                    changed = mtime(entry)
                    if changed is not None and (session_id in self.live or changed >= now - DAY):
                        mains.append((entry.path, session_id))
                elif safe_name(entry.name) and entry.is_dir(follow_symlinks=False):
                    self._find_agents(f"{entry.path}/subagents", entry.name, None, now, agents)

        old_mains, old_agents = self.mains, self.agents
        self.mains = {path: old_mains.get(path) or MainTranscript(path, sid, self.shared)
                      for path, sid in mains}
        self.agents = {path: old_agents.get(path)
                       or AgentTranscript(path, sid, self.shared, agent_id, run_id)
                       for path, sid, agent_id, run_id in agents}
        runs = {f"{os.path.dirname(a.tail.path)}/journal.jsonl"
                for a in self.agents.values() if a.run_id}
        self.journals = {path: self.journals.get(path) or Journal(path) for path in runs}

    def _find_agents(self, folder, session_id, run_id, now, found):
        for entry in scan(folder, self._warn):
            if not safe_name(entry.name.removesuffix(".jsonl")):
                continue
            if entry.is_dir(follow_symlinks=False):
                in_workflows = os.path.basename(folder) == "workflows"
                self._find_agents(entry.path, session_id,
                                  entry.name if in_workflows else run_id, now, found)
            elif entry.name.startswith("agent-") and entry.name.endswith(".jsonl"):
                changed = mtime(entry)
                followed = session_id in self.live and entry.path in self.agents
                if changed is not None and (followed or changed >= now - DAY):
                    found.append((entry.path, session_id, entry.name[6:-6], run_id))

    def _read_files(self):
        corrupt = bad = 0
        for files in (self.mains, self.agents, self.journals):
            for f in files.values():
                try:
                    f.read()
                except FileNotFoundError:
                    pass
                except Exception as error:
                    self._warn("a transcript could not be read", error)
                corrupt += f.tail.corrupt
                bad += f.bad_rows
        if corrupt:
            self._warnings[f"corrupt lines skipped: {corrupt}"] = 1
        if bad:
            self._warnings[f"rows with an unexpected shape skipped: {bad}"] = 1

    # ----- building the snapshot -----

    def _build(self, now):
        by_session = {}
        for transcript in self.mains.values():
            by_session.setdefault(transcript.session_id, []).append(transcript)
        owner = self._owner(by_session)
        tokens = Counter()
        for at, count, session_ids in self.shared.tokens.values():
            if at >= now - HOUR:
                tokens[owner(session_ids)] += count

        agent_at = {}  # session id -> its latest subagent row
        for agent in self.agents.values():
            agent_at[agent.session_id] = max(agent_at.get(agent.session_id, 0), agent.last_at or 0)

        sessions, activity = [], {}
        for session_id in {**self.live, **by_session}:
            # One id can have files in two project folders; the most recent one leads.
            files = sorted(by_session.get(session_id, []), key=lambda t: t.last_at or 0)
            try:
                session = self._session(session_id, files, tokens[session_id], now)
                if session:
                    session["lastActivityAt"] = max(session["lastActivityAt"] or 0,
                                                    agent_at.get(session_id, 0)) or None
                    activity[session_id] = self._activity(session, files, now)
                    sessions.append(session)
            except Exception as error:
                self._warn("a session could not be shown", error)
        self._drop_copies(activity, owner, now)
        sessions.sort(key=session_order)

        subagents = []
        for agent in self.agents.values():
            if agent.session_id in self.live:
                try:
                    subagents += self._subagent(agent, by_session.get(agent.session_id, []), now)
                except Exception as error:
                    self._warn("a subagent could not be shown", error)
        subagents.sort(key=subagent_order)

        running = {(a["sessionId"], a["id"]) for a in subagents if a["status"] == "running"}
        self._add_agent_periods(activity, owner, running, now)

        messages = self._messages(sessions, owner)

        for program, reader in self.readers.items():
            try:
                sessions, subagents, activity = self._merge(
                    program, reader.read(now), sessions, subagents, activity)
            except Exception as error:
                self._warn(f"{program} sessions could not be read", error)

        versions = {}  # program -> its versions
        for s in sessions:
            if s.get("version"):
                versions.setdefault(s["program"], set()).add(s["version"])
        versions = {program: sorted(v, key=version_key) for program, v in versions.items()}
        return {
            "v": 1, "generatedAt": now,
            "claudeVersions": versions.get("claude", []), "versions": versions,
            "machine": self._machine_part(),
            "sessions": sessions, "subagents": subagents,
            "messages": messages, "activity": activity,
            "warnings": [text if n == 1 else f"{text}, {n} times"
                         for text, n in sorted(self._warnings.items())],
        }

    def _merge(self, program, found, sessions, subagents, activity):
        """All three, with what another program's reader found. They are not changed in place, so
        a bad result leaves no traces."""
        new = {}
        for session in found["sessions"]:
            if session["id"] in activity or session["id"] in new:
                self._warn("an id was used by two sessions, only one is shown")
            else:
                new[session["id"]] = {**session, "program": program}
        lanes = {session_id: {"bars": [], "tools": [], "agents": [],
                              **found["activity"].get(session_id, {})} for session_id in new}
        return (sorted([*sessions, *new.values()], key=session_order),
                sorted([*subagents, *(a for a in found["subagents"] if a["sessionId"] in new)],
                       key=subagent_order),
                {**activity, **lanes})

    @staticmethod
    def _drop_copies(activity, owner, now):
        """A forked transcript repeats finished turns and tools: only the original shows them."""
        def key(item):
            return tuple(item.values() if isinstance(item, dict) else item)

        for kind in ("bars", "tools"):
            holders = {}
            for session_id, lane in activity.items():
                for item in lane[kind]:
                    holders.setdefault(key(item), set()).add(session_id)
            for session_id, lane in activity.items():
                lane[kind] = [item for item in lane[kind]
                              if now in key(item) or owner(holders[key(item)]) == session_id]

    def _add_agent_periods(self, activity, owner, running, now):
        """Per session, the times when at least one of its subagents worked."""
        holders, spans = {}, {}
        for agent in self.agents.values():
            holders.setdefault(agent.agent_id, set()).add(agent.session_id)
        for agent in self.agents.values():
            if owner(holders[agent.agent_id]) != agent.session_id:
                continue
            own = [list(span) for span in agent.spans]
            # A subagent that never reported its end counts as running, but not as working for ever.
            if (own and (agent.session_id, agent.agent_id) in running
                    and now - own[-1][1] <= AGENT_GAP):
                own[-1][1] = max(own[-1][1], now)
            spans.setdefault(agent.session_id, []).extend(s for s in own if s[1] >= now - DAY)
        for session_id, lane in activity.items():
            lane["agents"] = merge_spans(spans.get(session_id, []))

    def _owner(self, by_session):
        """A function that picks the original among sessions that share a copied row."""
        never = float("inf")

        def age(session_id):
            # The first row counts most: a resumed original has a later startedAt than its fork.
            files = by_session.get(session_id, [])
            started = as_dict(self.live.get(session_id)).get("startedAt")
            return (min((f.first_at or never for f in files), default=never),
                    started or max((f.last_at or 0 for f in files), default=never), session_id)

        ages = {session_id: age(session_id) for session_id in {**self.live, **by_session}}
        return lambda ids: min(ids, key=lambda i: ages.get(i, (never, never, i)), default=None)

    def _machine_part(self):
        if self._machine_summary is None:
            return {"cpuPct": None, "cores": None, "load": [None] * 3,
                    "mem": {"total": None, "used": None, "available": None},
                    "swap": {"total": None, "used": None}, "disk": []}
        disks = [{**d, "path": clean(d["path"])} for d in self._machine_summary["disk"]]
        return {**self._machine_summary, "disk": disks}

    def _status(self, live):
        """(status, detail) of a running session."""
        status = live["status"]
        if status == "busy":
            return "working", None
        if status == "waiting":
            return "waiting", live["waitingFor"]
        if status == "shell":
            job = live["jobId"] and self._json(
                self.dir / "jobs" / live["jobId"] / "state.json",
                lambda d: {"tempo": d.get("tempo"), "needs": clean(d.get("needs"), 300)})
            if job and job["tempo"] == "blocked":
                return "waiting", job["needs"]
        elif status != "idle":
            self._warn("unknown session status, shown as idle")
        return "idle", None

    def _session(self, session_id, files, tokens, now):
        live = self.live.get(session_id)
        last = files[-1] if files else None
        last_at = last.last_at if last else None
        if live:
            status, detail = self._status(live)
            cpu, memory = self.machine.tree_usage(live["pid"])
        else:
            if last_at is None or last_at < now - DAY:
                return None
            status, detail, cpu, memory = "ended", None, None, None

        name = live and live["name"]
        for kind in TITLE_ROWS:
            name = name or (last and last.titles.get(kind))
        calls = list(last.open_calls.values()) if last and status in ("working", "waiting") else []
        call = max(calls, key=lambda c: c["startedAt"] or 0, default=None)
        prs = {url: pr for f in files for url, pr in f.prs.items()}
        live = live or {}
        return {
            "id": session_id, "program": "claude", "pid": live.get("pid"), "name": name or None,
            "kind": live.get("kind"), "status": status, "statusDetail": detail,
            "statusSince": live.get("statusSince") if live else last_at,
            "model": clean(last.model, 100) if last else None,
            "cwd": live.get("cwd") or (clean(last.cwd) if last else None),
            "contextTokens": last.context if last else None,
            "outputTokens60m": tokens,
            "tool": call and {k: call[k] for k in ("name", "summary", "startedAt")},
            "lastPrompt": last.prompt if last else None,
            "lastReply": last.reply if last else None,
            "prs": list(prs.values()), "cpuPct": cpu, "memBytes": memory,
            "startedAt": live.get("startedAt") or (files[0].first_at if files else None),
            "lastActivityAt": last_at or live.get("statusSince"),
            "version": live.get("version") or (clean(last.version, 40) if last else None),
        }

    @staticmethod
    def _activity(session, files, now):
        cutoff = now - DAY
        bars, tools = [], []
        for f in files:
            for done in (f.bars, f.long_tools):
                while done and (done[0][1] if done is f.bars else done[0]["end"]) < cutoff:
                    done.popleft()
            bars += [list(bar) for bar in f.bars]
            tools += [dict(tool) for tool in f.long_tools]
            if f.turn is not None:
                running = session["status"] == "working" and f is files[-1]
                end = now if running else f.last_at
                if end is not None and end > f.turn and end >= cutoff:
                    bars.append([f.turn, end])
            if session["status"] in ("working", "waiting") and f is files[-1]:
                tools += [{"name": c["name"], "start": c["startedAt"], "end": now}
                          for c in f.open_calls.values()
                          if c["startedAt"] is not None and now - c["startedAt"] >= LONG_TOOL]
        return {"bars": sorted(bars), "tools": sorted(tools, key=lambda t: t["start"])}

    def _subagent(self, agent, parents, now):
        """A list with one entry, or an empty one when the subagent is not to be shown."""
        if not shown_id(agent.agent_id):
            return []
        meta = self._json(agent.tail.path[:-6] + ".meta.json", lambda d: {
            "type": clean(d.get("agentType"), 100), "name": clean(d.get("description"), 200),
            "finished": d.get("finished") is True})
        workflow = None
        if agent.run_id:
            folder = Path(agent.tail.path).parent
            journal = self.journals[f"{folder}/journal.jsonl"]
            session_folder = agent.tail.path.rsplit("/subagents/", 1)[0]
            run = self._json(f"{session_folder}/workflows/{agent.run_id}.json", lambda d: {
                "status": d.get("status"), "name": clean(d.get("workflowName"), 200)}) or {}
            names = [p.run_names[agent.run_id] for p in parents if agent.run_id in p.run_names]
            workflow = run.get("name") or next(iter(names), None) or clean(agent.run_id)
            done = agent.agent_id in journal.results
            over = run.get("status") in ("completed", "killed")
            known = agent.agent_id in journal.started
        else:
            done = bool(meta and meta["finished"]) or any(
                agent.agent_id in p.done_agents for p in parents)
            over, known = False, meta is not None

        # A subagent lives inside its session's process, so it cannot survive a restart.
        started = self.live[agent.session_id]["startedAt"]
        if started and agent.last_at and agent.last_at < started:
            over = True
        status = "done" if done else "stopped" if over else "running" if known else "unknown"
        if status != "running" and (agent.last_at is None or agent.last_at < now - HOUR):
            return []
        return [{
            "id": agent.agent_id, "sessionId": agent.session_id,
            "name": meta and meta["name"], "type": meta and meta["type"], "status": status,
            "startedAt": agent.first_at, "lastActivityAt": agent.last_at, "workflow": workflow,
        }]

    def _messages(self, sessions, owner):
        names = {s["id"]: s["name"] for s in sessions}
        count = Counter(names.values())
        ids = {name: i for i, name in names.items() if name and count[name] == 1}
        ids.update({f"uds:{r['socket']}": i for i, r in self.live.items() if r["socket"]})
        out = []
        for msg_id, m in self.shared.messages.items():
            sender = owner(m["from"]) or self.peers.get(m["peer"])
            address = m["toName"]
            # An address can be "name" or "name [ref]".
            target = owner(m["to"]) or ids.get(address) or ids.get(
                re.sub(r" \[[^\]]*\]$", "", address or ""))
            if address and address.startswith("uds:"):
                address = None  # a socket path is not a name
            out.append({"id": msg_id, "at": m["at"], "from": sender, "to": target,
                        "fromName": names.get(sender) or m["fromName"],
                        "toName": names.get(target) or address, "text": m["text"]})
        return sorted(out, key=lambda m: (m["at"], m["id"]))
