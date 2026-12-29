import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import arrakeen
from arrakeen_app.collector import Collector
from test_machine import FakeProc

NOW = 1_800_000_000_000
SECOND = 1000
MINUTE = 60 * SECOND
HOUR = 60 * MINUTE
# Built from pieces so that secret scanners do not report this file.
SECRET = "sk-" + "ant-" + "api03-" + "Zz9" * 12


def iso(at):
    return datetime.fromtimestamp(at / 1000, timezone.utc).isoformat().replace("+00:00", "Z")


def user(at, text="hello", **extra):
    return {"type": "user", "timestamp": iso(at), "promptSource": "typed",
            "message": {"role": "user", "content": text}, **extra}


def result(at, use_id, outcome=None):
    return {"type": "user", "timestamp": iso(at), "toolUseResult": outcome or {},
            "message": {"content": [{"type": "tool_result", "tool_use_id": use_id}]}}


def assistant(at, message_id="m1", tokens=10, text=None, tool=None, model="claude-test-1", **usage):
    content = [{"type": "text", "text": text}] if text is not None else []
    if tool:
        use_id, name, tool_input = tool
        content.append({"type": "tool_use", "id": use_id, "name": name, "input": tool_input})
    return {"parentUuid": None, "type": "assistant", "timestamp": iso(at), "message": {
        "id": message_id, "model": model, "content": content,
        "usage": {"input_tokens": 1, "output_tokens": tokens, **usage}}}


def call_started(at, use_id, name, tool_input):
    return {"type": "call-started", "timestamp": iso(at), "toolUseId": use_id, "name": name,
            "input": tool_input}


def turn_end(at, duration=0):
    return {"type": "system", "subtype": "turn_duration", "timestamp": iso(at),
            "durationMs": duration}


def peer(msg_id, body="hi there", **extra):
    return {"kind": "peer", "msg_id": msg_id, "body": body, "name": "sender-name",
            "from": "uds:/nowhere", **extra}


class CollectorCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name) / "claude"
        (self.dir / "sessions").mkdir(parents=True)
        (self.dir / "projects").mkdir()
        (Path(folder.name) / "proc").mkdir()
        # Commands started by a test must not find the real sessions of the other programs.
        home = mock.patch.dict(os.environ, HOME=folder.name, CODEX_HOME=f"{folder.name}/codex")
        home.start()
        self.addCleanup(home.stop)
        self.proc = FakeProc(Path(folder.name) / "proc")
        self.time = NOW
        self.collector = Collector(self.dir, self.proc.root, now=lambda: self.time / 1000)

    def json(self, path, content):
        path = self.dir / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(content))
        return path

    def live(self, session_id="one", pid=100, status="busy", **extra):
        self.proc.process(pid, start=pid * 10)
        self.json(f"sessions/{pid}.json", {
            "pid": pid, "procStart": str(pid * 10), "sessionId": session_id, "status": status,
            "name": f"name-{session_id}", "kind": "interactive", "cwd": "/work/demo",
            "startedAt": NOW - 20 * HOUR, "statusUpdatedAt": NOW - MINUTE, "version": "2.1.0",
            **extra})

    def write(self, path, *rows, mode="a", mtime=NOW):
        path = self.dir / "projects" / "demo" / path
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, mode) as f:
            for row in rows:
                f.write((row if isinstance(row, str) else
                         json.dumps(row, separators=(",", ":"))) + "\n")
        os.utime(path, (mtime / 1000, mtime / 1000))
        return path

    def snap(self):
        self.collector.refresh()
        return self.collector.snapshot()

    def session(self, session_id="one"):
        return next((s for s in self.snap()["sessions"] if s["id"] == session_id), None)


class SessionTest(CollectorCase):
    def test_every_status(self):
        cases = [("busy", {}, "working", None), ("idle", {}, "idle", None),
                 ("waiting", {"waitingFor": "permission prompt"}, "waiting", "permission prompt"),
                 ("waiting", {"waitingFor": "input needed"}, "waiting", "input needed"),
                 ("shell", {}, "idle", None),
                 ("shell", {"jobId": "calm"}, "idle", None),
                 ("shell", {"jobId": "stuck"}, "waiting", "an answer"),
                 ("shell", {"jobId": "../jobs/stuck"}, "idle", None)]
        self.json("jobs/calm/state.json", {"tempo": "idle", "needs": "old"})
        self.json("jobs/stuck/state.json", {"tempo": "blocked", "needs": "an answer"})
        for status, extra, expected, detail in cases:
            with self.subTest(status=status, **extra):
                self.live(status=status, **extra)
                session = self.session()
                self.assertEqual((session["status"], session["statusDetail"]), (expected, detail))
                self.assertEqual(self.snap()["warnings"], [])

    def test_unknown_status(self):
        self.live(status="dancing")
        self.assertEqual(self.session()["status"], "idle")
        warnings = self.snap()["warnings"]
        self.assertEqual(len(warnings), 1)
        self.assertNotIn("dancing", warnings[0])

    def test_contract_shape_and_missing_transcript(self):
        self.live()
        snap = self.snap()
        self.assertEqual(set(snap), {
            "v", "generatedAt", "claudeVersions", "versions", "machine", "sessions", "subagents",
            "messages", "activity", "warnings"})
        self.assertEqual((snap["v"], snap["generatedAt"], snap["claudeVersions"]),
                         (1, NOW, ["2.1.0"]))
        self.assertEqual(snap["versions"], {"claude": ["2.1.0"]})
        session = snap["sessions"][0]
        self.assertEqual(set(session), {
            "id", "program", "pid", "name", "kind", "status", "statusDetail", "statusSince", "model", "cwd",
            "contextTokens", "outputTokens60m", "tool", "lastPrompt", "lastReply", "prs", "cpuPct",
            "memBytes", "startedAt", "lastActivityAt", "version"})
        self.assertEqual(session["program"], "claude")
        self.assertEqual((session["model"], session["outputTokens60m"]), (None, 0))
        self.assertGreater(session["memBytes"], 0)
        self.assertEqual(snap["activity"], {"one": {"bars": [], "tools": [], "agents": []}})
        json.dumps(snap)

    def test_reused_pid_ends_the_session(self):
        self.live()
        self.write("one.jsonl", user(NOW - HOUR), assistant(NOW - HOUR + MINUTE),
                   {"type": "ai-title", "aiTitle": "ai"})
        self.assertEqual(self.session()["status"], "working")
        self.proc.process(100, start=5)
        session = self.session()
        self.assertEqual(session["status"], "ended")
        self.assertEqual((session["pid"], session["cpuPct"], session["memBytes"], session["tool"]),
                         (None, None, None, None))

    def test_ended_sessions_and_names(self):
        rows = [user(NOW - HOUR), {"type": "ai-title", "aiTitle": "from-ai"}]
        self.write("ai.jsonl", *rows)
        self.write("agent.jsonl", {"type": "agent-name", "agentName": "from-agent"}, *rows)
        self.write("custom.jsonl", {"type": "custom-title", "customTitle": "from-user"},
                   {"type": "agent-name", "agentName": "from-agent"}, *rows)
        self.write("old.jsonl", user(NOW - 25 * HOUR))
        self.write("untouched.jsonl", user(NOW - 25 * HOUR), mtime=NOW - 25 * HOUR)
        snap = self.snap()
        self.assertEqual({s["id"]: s["name"] for s in snap["sessions"]},
                         {"ai": "from-ai", "agent": "from-agent", "custom": "from-user"})
        self.assertEqual({s["status"] for s in snap["sessions"]}, {"ended"})
        self.assertNotIn("untouched", {t.session_id for t in self.collector.mains.values()})
        self.time += 24 * HOUR + 1
        self.assertEqual(self.snap()["sessions"], [])
        self.assertEqual(self.collector.mains, {})

    def test_live_session_with_old_transcript(self):
        self.live(status="idle")
        self.write("one.jsonl", user(NOW - 90 * HOUR), assistant(NOW - 89 * HOUR, text="old"),
                   mtime=NOW - 89 * HOUR)
        snap = self.snap()
        self.assertEqual(snap["sessions"][0]["lastReply"], "old")
        self.assertEqual(snap["activity"]["one"]["bars"], [])

    def test_model_context_prompt_reply_and_prs(self):
        self.live()
        url = "https://example.com/o/r/pull/3"
        link = {"type": "pr-link", "prNumber": 3, "prUrl": url, "prRepository": "o/r"}
        self.write("one.jsonl", {"type": "last-prompt", "lastPrompt": "p" * 700},
                   assistant(NOW - 9, text="r" * 700, cache_read_input_tokens=20,
                             cache_creation_input_tokens=300),
                   assistant(NOW - 8, "m1", text="  ", cache_read_input_tokens=20,
                             cache_creation_input_tokens=300),
                   assistant(NOW - 7, "m2", text="API error", model="<synthetic>"),
                   link, link, {**link, "prUrl": "javascript:alert(1)"},
                   {**link, "prUrl": "http://example.com/1"})
        session = self.session()
        self.assertEqual((session["model"], session["contextTokens"]), ("claude-test-1", 321))
        self.assertEqual(session["lastPrompt"], "p" * 599 + "…")
        self.assertEqual(session["lastReply"], "r" * 599 + "…")
        self.assertEqual(session["prs"], [{"repo": "o/r", "number": 3, "url": url}])

    def test_order_of_sessions(self):
        self.live("late", 101, startedAt=NOW - HOUR)
        self.live("early", 102, startedAt=NOW - 2 * HOUR)
        self.write("gone.jsonl", user(NOW - 5))
        self.assertEqual([s["id"] for s in self.snap()["sessions"]], ["late", "early", "gone"])

    def test_two_session_files_with_one_id(self):
        self.live(pid=101, status="idle", statusUpdatedAt=NOW - 5)
        self.live(pid=102, status="busy", statusUpdatedAt=NOW - 9)
        self.live(pid=100, status="busy", statusUpdatedAt=NOW - 9)
        self.assertEqual([(s["pid"], s["status"]) for s in self.snap()["sessions"]],
                         [(101, "idle")])

    def test_side_chains_are_ignored(self):
        self.live()
        self.write("one.jsonl", assistant(NOW - 9, text="main"),
                   {**assistant(NOW - 5, "m2", 50, text="side"), "isSidechain": True})
        session = self.session()
        self.assertEqual((session["lastReply"], session["outputTokens60m"]), ("main", 10))

    def test_at_most_50_pull_requests(self):
        self.live()
        self.write("one.jsonl", *({"type": "pr-link", "prNumber": i, "prRepository": "o/r",
                                   "prUrl": f"https://example.com/{i}"} for i in range(60)))
        self.assertEqual(len(self.session()["prs"]), 50)

    def test_huge_json_files_are_not_read(self):
        self.live()
        with mock.patch("arrakeen_app.collector.MAX_JSON", 10):
            snap = self.snap()
        self.assertEqual(snap["sessions"], [])
        self.assertEqual(len(snap["warnings"]), 1)

    def test_cpu_needs_two_samples(self):
        self.live()
        self.assertIsNone(self.session()["cpuPct"])
        self.proc.system(uptime=1001, busy=1, idle=1)
        self.assertEqual(self.session()["cpuPct"], 0.0)


class ToolTest(CollectorCase):
    def tool(self):
        return self.session()["tool"]

    def test_open_then_closed(self):
        self.live()
        self.write("one.jsonl", user(NOW - 50 * SECOND),
                   call_started(NOW - 40 * SECOND, "t1", "Bash", {"command": "x" * 200}),
                   assistant(NOW - 39 * SECOND, tool=("t1", "Bash", {"command": "x" * 200})))
        self.assertEqual(self.tool(), {"name": "Bash", "summary": "x" * 159 + "…",
                                       "startedAt": NOW - 40 * SECOND})
        self.assertEqual(self.snap()["activity"]["one"]["tools"],
                         [{"name": "Bash", "start": NOW - 40 * SECOND, "end": NOW}])
        self.write("one.jsonl", result(NOW - 5 * SECOND, "t1"))
        self.assertIsNone(self.tool())
        self.assertEqual(self.snap()["activity"]["one"]["tools"],
                         [{"name": "Bash", "start": NOW - 40 * SECOND, "end": NOW - 5 * SECOND}])

    def test_without_call_started_and_only_when_active(self):
        self.write("one.jsonl", assistant(NOW - 9, tool=("t1", "Read", {"file_path": "/a"})))
        for status, shown in (("busy", True), ("waiting", True), ("idle", False), ("shell", False)):
            self.live(status=status)
            self.assertEqual(self.tool() is not None, shown, status)

    def test_delivery_during_a_turn_keeps_the_running_tool(self):
        self.live()
        self.write("one.jsonl", user(NOW - 90 * SECOND),
                   assistant(NOW - 80 * SECOND, tool=("t1", "Bash", {"command": "ls"})),
                   user(NOW - 70 * SECOND, isMeta=True, origin=peer("p")),
                   user(NOW - 60 * SECOND, isMeta=True, origin={"kind": "task-notification"}))
        self.assertEqual(self.tool()["name"], "Bash")
        self.assertEqual(self.snap()["activity"]["one"]["bars"], [[NOW - 90 * SECOND, NOW]])

    def test_background_launch_is_finished(self):
        self.live()
        self.write("one.jsonl", assistant(NOW - 9, tool=("t1", "Agent", {"description": "d"})),
                   result(NOW - 8, "t1", {"status": "async_launched", "agentId": "a1"}))
        self.assertIsNone(self.tool())

    def test_a_new_prompt_forgets_abandoned_calls(self):
        self.live()
        self.write("one.jsonl", user(NOW - 9),
                   assistant(NOW - 8, tool=("t1", "Bash", {"command": "ls"})), user(NOW - 3))
        self.assertIsNone(self.tool())


    def test_local_command_rows_are_no_prompt(self):
        self.live()
        self.write("one.jsonl", user(NOW - 90 * SECOND),
                   assistant(NOW - 80 * SECOND, tool=("t1", "Bash", {"command": "ls"})),
                   user(NOW - 50 * SECOND, "<command-name>/model</command-name>", promptSource=None),
                   user(NOW - 50 * SECOND, "<local-command-stdout>ok</local-command-stdout>",
                        promptSource=None))
        self.assertEqual(self.tool()["name"], "Bash")
        self.assertEqual(self.snap()["activity"]["one"]["bars"], [[NOW - 90 * SECOND, NOW]])
        self.write("one.jsonl", user(NOW - 9, "<command-name>typed by the user"))
        self.assertIsNone(self.tool())

    def test_the_newest_of_several_tools(self):
        self.live()
        self.write("one.jsonl", *(assistant(NOW - ago, name, tool=(name, name, {}))
                                  for name, ago in (("old", 9), ("new", 5), ("middle", 7))))
        self.assertEqual(self.tool()["name"], "new")


class ActivityTest(CollectorCase):
    def bars(self):
        return self.snap()["activity"]["one"]["bars"]

    def test_turns(self):
        self.live()
        a, b = NOW - 3 * HOUR, NOW - HOUR
        self.write("one.jsonl",
                   user(NOW - 30 * HOUR), turn_end(NOW - 29 * HOUR),   # out of the window
                   user(a), user(a + 5, isMeta=True, promptSource=None),
                   user(a + 6, isCompactSummary=True), assistant(a + MINUTE),
                   turn_end(a + 2 * MINUTE),
                   turn_end(a + 9 * MINUTE, MINUTE),                   # its prompt is missing
                   user(b), assistant(b + MINUTE))
        done = [[a, a + 2 * MINUTE], [a + 8 * MINUTE, a + 9 * MINUTE]]
        self.assertEqual(self.bars(), done + [[b, NOW]])
        self.live(status="idle")
        self.assertEqual(self.bars(), done + [[b, b + MINUTE]])

    def test_turn_without_an_end_row(self):
        self.live(status="idle")
        a = NOW - HOUR
        interrupted = user(a + 4 * MINUTE, [{"type": "text", "text": "[Request interrupted by user]"}])
        self.write("one.jsonl", user(a), assistant(a + MINUTE), user(a + 3 * MINUTE), interrupted)
        self.assertEqual(self.bars(), [[a, a + MINUTE], [a + 3 * MINUTE, a + 4 * MINUTE]])

    def test_short_and_old_tools_are_left_out(self):
        self.live()
        rows = []
        for use_id, start, length in (("old", NOW - 26 * HOUR, HOUR),
                                      ("short", NOW - HOUR, 29 * SECOND),
                                      ("long", NOW - HOUR, 30 * SECOND)):
            rows += [assistant(start, use_id, tool=(use_id, use_id, {})),
                     result(start + length, use_id)]
        self.write("one.jsonl", *rows)
        self.assertEqual([t["name"] for t in self.snap()["activity"]["one"]["tools"]], ["long"])

    def test_a_fork_does_not_repeat_the_work_of_its_original(self):
        a, b = NOW - 10 * HOUR, NOW - HOUR
        copied = [user(a), assistant(a + 1, tool=("t1", "Bash", {})),
                  result(a + MINUTE, "t1"), turn_end(a + 2 * MINUTE)]
        self.live("a-fork", pid=101, startedAt=NOW - HOUR)
        self.live("b-original", pid=102, startedAt=NOW - 11 * HOUR)
        self.write("b-original.jsonl", *copied)
        self.write("a-fork.jsonl", *copied, user(b), turn_end(b + MINUTE))
        activity = self.snap()["activity"]
        self.assertEqual(activity["b-original"], {
            "bars": [[a, a + 2 * MINUTE]],
            "tools": [{"name": "Bash", "start": a + 1, "end": a + MINUTE}], "agents": []})
        self.assertEqual(activity["a-fork"], {"bars": [[b, b + MINUTE]], "tools": [], "agents": []})

    def test_last_activity_includes_subagents(self):
        self.live()
        self.write("one.jsonl", user(NOW - HOUR), turn_end(NOW - 50 * MINUTE))
        self.assertEqual(self.session()["lastActivityAt"], NOW - 50 * MINUTE)
        self.write("one/subagents/workflows/wf_1/agent-a1.jsonl", assistant(NOW - 9))
        self.assertEqual(self.session()["lastActivityAt"], NOW - 9)


class TokenTest(CollectorCase):
    def test_repeated_rows_and_60_minutes(self):
        self.live()
        self.write("one.jsonl", assistant(NOW - 61 * MINUTE, "old", 1000),
                   assistant(NOW - 59 * MINUTE, "m1", 10), assistant(NOW - 58 * MINUTE, "m1", 10),
                   assistant(NOW - MINUTE, "m2", 5),
                   assistant(NOW - MINUTE, "m3", 7, model="<synthetic>"))
        self.assertEqual(self.session()["outputTokens60m"], 15)
        self.time += 2 * MINUTE
        self.assertEqual(self.session()["outputTokens60m"], 5)

    def test_same_message_in_two_files(self):
        copied = assistant(NOW - MINUTE, "m1", 10)
        # The fork comes first by name, but the original is older and must own the message.
        self.live("a-fork", pid=101, startedAt=NOW - HOUR)
        self.live("b-original", pid=102, startedAt=NOW - 2 * HOUR)
        self.write("a-fork.jsonl", copied, assistant(NOW, "m2", 1))
        self.write("b-original.jsonl", copied)
        tokens = {s["id"]: s["outputTokens60m"] for s in self.snap()["sessions"]}
        self.assertEqual(tokens, {"a-fork": 1, "b-original": 10})

    def test_resumed_original_keeps_its_tokens(self):
        rows = [user(NOW - 30 * MINUTE), assistant(NOW - 20 * MINUTE, "m1", 10)]
        self.live("original", startedAt=NOW - MINUTE)  # resumed after the fork ended
        self.write("original.jsonl", user(NOW - 40 * MINUTE), *rows)
        self.write("fork.jsonl", *rows, mtime=NOW - 10 * MINUTE)
        tokens = {s["id"]: s["outputTokens60m"] for s in self.snap()["sessions"]}
        self.assertEqual(tokens, {"original": 10, "fork": 0})

    def test_copied_subagent_belongs_to_the_session_with_a_transcript(self):
        self.live("a-copy", pid=101, startedAt=NOW - 9 * HOUR)
        self.live("b-original", pid=102, startedAt=NOW - HOUR)
        self.write("b-original.jsonl", user(NOW - 2 * HOUR))
        for session_id in ("a-copy", "b-original"):
            self.write(f"{session_id}/subagents/agent-a1.jsonl", assistant(NOW - 9, "m1", 10))
        tokens = {s["id"]: s["outputTokens60m"] for s in self.snap()["sessions"]}
        self.assertEqual(tokens, {"a-copy": 0, "b-original": 10})

    def test_subagent_tokens_belong_to_the_parent(self):
        self.live()
        self.write("one.jsonl", assistant(NOW - 9, "m1", 10))
        self.write("one/subagents/agent-a1.jsonl", assistant(NOW - 8, "m2", 5))
        self.write("one/subagents/workflows/wf_1/agent-a2.jsonl", assistant(NOW - 7, "m3", 2))
        session = self.session()
        self.assertEqual((session["outputTokens60m"], session["contextTokens"]), (17, 1))


class SubagentTest(CollectorCase):
    def agent(self, name, *rows, folder="one/subagents", at=NOW - MINUTE, **meta):
        self.write(f"{folder}/agent-{name}.jsonl", *(rows or [user(at - 5), assistant(at, name)]))
        if meta:
            self.json(f"projects/demo/{folder}/agent-{name}.meta.json",
                      {"agentType": "general", "description": f"task {name}", **meta})

    def states(self):
        return {a["id"]: a["status"] for a in self.snap()["subagents"]}

    def test_direct_subagents(self):
        self.live()
        self.agent("run", finished=False)
        self.agent("fin", finished=True)
        self.agent("sync", model="x")
        self.agent("hand", model="x")
        self.agent("bare")
        self.agent("late", finished=True, at=NOW - 61 * MINUTE)
        self.agent("quiet", finished=False, at=NOW - 5 * HOUR)
        self.agent("before", finished=False, at=NOW - 30 * MINUTE)
        self.write("one.jsonl", result(NOW, "t", {"status": "completed", "agentId": "sync"}),
                   {"type": "attachment", "timestamp": iso(NOW), "attachment": {"origin": {
                       "kind": "peer", "senderTaskId": "hand", "handback": True}}})
        self.assertEqual(self.states(), {
            "run": "running", "fin": "done", "sync": "done", "hand": "done", "bare": "unknown",
            "quiet": "running", "before": "running"})
        entry = next(a for a in self.snap()["subagents"] if a["id"] == "run")
        self.assertEqual(entry, {
            "id": "run", "sessionId": "one", "name": "task run", "type": "general",
            "status": "running", "startedAt": NOW - MINUTE - 5, "lastActivityAt": NOW - MINUTE,
            "workflow": None})
        self.assertEqual(self.snap()["messages"], [])
        # The session was restarted: what had not finished by then is gone.
        self.live(startedAt=NOW - 10 * MINUTE)
        states = self.states()
        self.assertEqual((states["before"], states["run"]), ("stopped", "running"))
        self.assertNotIn("quiet", states)

    def test_agent_periods(self):
        self.live(status="busy")
        at = lambda minutes: NOW - minutes * MINUTE
        self.agent("a", assistant(at(120), "a1"), assistant(at(110), "a2"),
                   assistant(at(60), "a3"), assistant(at(50), "a4"), finished=True)
        self.agent("b", assistant(at(112), "b1"), assistant(at(105), "b2"), finished=True)
        self.agent("open", assistant(at(5), "c1"), assistant(at(2), "c2"), finished=False)
        self.agent("lost", assistant(at(300), "d1"), finished=False)
        self.agent("old", assistant(at(26 * 60), "e1"), finished=True)
        self.assertEqual(self.snap()["activity"]["one"]["agents"], [
            [at(300), at(300)], [at(120), at(105)], [at(60), at(50)], [at(5), NOW]])

    def test_workflow_subagents(self):
        self.live()
        folder = "one/subagents/workflows/wf_1"
        for name in ("w1", "w2", "w3"):
            self.agent(name, folder=folder, inWorkflowRun=True)
        self.write(f"{folder}/journal.jsonl", {"type": "started", "agentId": "w1"},
                   {"type": "started", "agentId": "w2"})
        self.assertEqual(self.states(), {"w1": "running", "w2": "running", "w3": "unknown"})
        self.assertEqual({a["workflow"] for a in self.snap()["subagents"]}, {"wf_1"})
        self.write("one.jsonl", result(NOW, "t", {
            "status": "async_launched", "runId": "wf_1", "workflowName": "build it"}))
        self.assertEqual({a["workflow"] for a in self.snap()["subagents"]}, {"build it"})
        self.write(f"{folder}/journal.jsonl", {"type": "result", "agentId": "w1", "result": {}})
        self.assertEqual(self.states()["w1"], "done")
        for status in ("completed", "killed"):
            self.json("projects/demo/one/workflows/wf_1.json", {"status": status})
            self.assertEqual(self.states(), {"w1": "done", "w2": "stopped", "w3": "stopped"})

    def test_ended_session_shows_none(self):
        self.write("one.jsonl", user(NOW - 5))
        self.agent("run", finished=False)
        self.assertEqual(self.states(), {})


class MessageTest(CollectorCase):
    def send(self, msg_id, at, use_id="s1", to="name-two", text="hello two"):
        return [assistant(at, use_id, tool=(use_id, "SendMessage", {"to": to, "message": text})),
                result(at + 5, use_id, {"success": True, "msg_id": msg_id})]

    def test_joined_by_msg_id(self):
        for as_attachment in (False, True):
            with self.subTest(as_attachment=as_attachment):
                msg_id = f"id-{as_attachment}"
                self.live("one", 101)
                self.live("two", 102)
                self.write("one.jsonl", *self.send(msg_id, NOW - 50, use_id=msg_id))
                origin = peer(msg_id, "hello two")
                self.write("two.jsonl", {"type": "attachment", "timestamp": iso(NOW - 40),
                                         "attachment": {"origin": origin}}
                           if as_attachment else user(NOW - 40, isMeta=True, origin=origin))
                message = next(m for m in self.snap()["messages"] if m["id"] == msg_id)
                self.assertEqual(message, {
                    "id": msg_id, "at": NOW - 50, "from": "one", "to": "two",
                    "fromName": "name-one", "toName": "name-two", "text": "hello two"})

    def test_sent_while_another_prompt_arrives(self):
        self.live("one", 101)
        for use_id, extra in (("s1", {"origin": peer("other")}), ("s2", {})):
            call, outcome = self.send(use_id, NOW - 50, use_id)
            self.write("one.jsonl", user(NOW - 60), call, user(NOW - 48, **extra), outcome)
        sent = {m["id"]: m["from"] for m in self.snap()["messages"]}
        self.assertEqual((sent["s1"], sent["s2"]), ("one", "one"))

    def test_forked_sender(self):
        self.live("original", 101, startedAt=NOW - MINUTE)
        rows = self.send("a", NOW - 50 * MINUTE)
        self.write("original.jsonl", user(NOW - HOUR), *rows)
        self.write("fork.jsonl", *rows, mtime=NOW - 10 * MINUTE)
        self.assertEqual([m["from"] for m in self.snap()["messages"]], ["original"])

    def test_unresolved_ends(self):
        self.live("one", 101)
        self.live("two", 102)
        self.write("one.jsonl", *self.send("a", NOW - 50),
                   *self.send("b", NOW - 40, "s2", to="stranger"),
                   *self.send("e", NOW - 35, "s3", to="name-two [x1]"),
                   user(NOW - 30, origin=peer("c")),
                   user(NOW - 20, origin=peer("d", verifiedPeerPid=102,
                                              verifiedPeerProcStart="1020")),
                   user(NOW - 10, origin=peer("sub", senderTaskId="a1")))
        got = [(m["id"], m["from"], m["to"], m["fromName"], m["toName"])
               for m in self.snap()["messages"]]
        self.assertEqual(got, [("a", "one", "two", "name-one", "name-two"),
                               ("b", "one", None, "name-one", "stranger"),
                               ("e", "one", "two", "name-one", "name-two"),
                               ("c", None, "one", "sender-name", "name-one"),
                               ("d", "two", "one", "name-two", "name-one")])

    def test_addresses_of_receivers(self):
        self.live("one", 101)
        self.live("two", 102, messagingSocketPath="/run/demo.sock")
        self.live("three", 103, name="twin")
        self.live("four", 104, name="twin")
        self.write("one.jsonl", *self.send("a", NOW - 50, to="uds:/run/demo.sock"),
                   *self.send("b", NOW - 40, "s2", to="uds:/run/other.sock"),
                   *self.send("c", NOW - 30, "s3", to="twin"))
        self.assertEqual([(m["to"], m["toName"]) for m in self.snap()["messages"]],
                         [("two", "name-two"), (None, None), (None, "twin")])

    def test_24_hours_and_length(self):
        self.live("one", 101)
        self.write("one.jsonl", *self.send("old", NOW - 25 * HOUR, "s0"),
                   *self.send("new", NOW - 23 * HOUR, text="y" * 1100))
        messages = self.snap()["messages"]
        self.assertEqual([m["id"] for m in messages], ["new"])
        self.assertEqual(messages[0]["text"], "y" * 999 + "…")
        self.time += 2 * HOUR
        self.assertEqual(self.snap()["messages"], [])


class SafetyTest(CollectorCase):
    def test_secrets_are_masked_before_cutting(self):
        def at_cut(limit):  # the cut would fall inside the secret
            return "a " * ((limit - 12) // 2) + SECRET
        self.live("one", 101, name=f"n {SECRET}", status="waiting", waitingFor=f"w {SECRET}")
        self.live("two", 102)
        self.write("one.jsonl", user(NOW - 90),
                   assistant(NOW - 80, text=at_cut(600)),
                   assistant(NOW - 70, "m2", tool=("s1", "SendMessage", {
                       "to": "name-two", "message": at_cut(1000)})),
                   result(NOW - 60, "s1", {"msg_id": "x"}),
                   {"type": "last-prompt", "lastPrompt": at_cut(600)},
                   assistant(NOW - 50, "m3", tool=("t1", "Bash", {"command": at_cut(160)})))
        self.write("two.jsonl", user(NOW - 40, origin=peer("y", at_cut(1000))))
        self.write("gone.jsonl", user(NOW - 40), {"type": "ai-title", "aiTitle": f"t {SECRET}"})
        snap = self.snap()
        one = next(s for s in snap["sessions"] if s["id"] == "one")
        gone = next(s for s in snap["sessions"] if s["id"] == "gone")
        texts = [one["name"], one["statusDetail"], one["lastPrompt"], one["lastReply"],
                 one["tool"]["summary"], gone["name"]] + [m["text"] for m in snap["messages"]]
        self.assertEqual(len(texts), 8)
        for text in texts:
            self.assertIn("[mask", text)
        self.assertNotIn(SECRET[:8], json.dumps(snap))

    def test_every_text_field_is_masked(self):
        name = f"n {SECRET}"
        self.live("one", 101, name=name, cwd=f"/work/{SECRET}", kind=name, version=name,
                  status="shell", jobId="job")
        self.json("jobs/job/state.json", {"tempo": "blocked", "needs": name})
        self.write("one.jsonl", assistant(NOW - 50, text=name, model=name),
                   {"type": "pr-link", "prNumber": 1, "prRepository": name,
                    "prUrl": f"https://example.com/{SECRET}"},
                   assistant(NOW - 40, "m2", tool=("t1", name, {"command": name})),
                   assistant(NOW - 30, "m3", model=name, tool=("s1", "SendMessage", {
                       "to": name, "message": name})),
                   result(NOW - 20, "s1", {"msg_id": "x"}),
                   user(NOW - 10, name, origin=peer("y", name, name=name)))
        self.write("gone.jsonl", {**user(NOW - 40), "cwd": f"/work/{SECRET}", "version": name},
                   {"type": "custom-title", "customTitle": name})
        meta = {"agentType": name, "description": name}
        self.write("one/subagents/agent-a1.jsonl", assistant(NOW - 9, "m4"))
        self.json("projects/demo/one/subagents/agent-a1.meta.json", meta)
        for run in ("wf_1", "wf_2", SECRET):
            self.write(f"one/subagents/workflows/{run}/agent-{run[:4]}.jsonl",
                       assistant(NOW - 9, "m5"))
        self.json("projects/demo/one/workflows/wf_1.json", {"workflowName": name})
        self.write("one.jsonl", result(NOW, "t", {"runId": "wf_2", "workflowName": name}))
        # Ids cannot be masked, so what looks like a secret is left out.
        self.write(f"one/subagents/agent-{SECRET}.jsonl", assistant(NOW - 9, "m6"))
        self.write(f"{SECRET}.jsonl", user(NOW - 9))
        self.live(SECRET, 103, name="odd", cwd="/work")
        snap = self.snap()
        self.assertNotIn(SECRET[8:20], json.dumps(snap))
        self.assertEqual([s["id"] for s in snap["sessions"]], ["one", "gone"])
        self.assertEqual(len(snap["subagents"]), 4)
        one, gone = snap["sessions"]
        texts = [one[k] for k in ("name", "cwd", "kind", "version", "statusDetail", "model")]
        texts += [one["tool"]["name"], one["tool"]["summary"], gone["cwd"], gone["version"]]
        texts += [one["prs"][0]["url"], one["prs"][0]["repo"], one["lastReply"], gone["name"]]
        texts += [a["workflow"] for a in snap["subagents"] if a["id"] != "a1"]
        texts += [a[k] for a in snap["subagents"] if a["id"] == "a1" for k in ("name", "type")]
        texts += [m["text"] for m in snap["messages"]]
        self.assertEqual(len(texts), 21)
        for text in texts:
            self.assertIn("[mask", text)

    def test_corrupt_and_odd_rows(self):
        self.live()
        self.write("one.jsonl", "{broken SECRETWORD", assistant(NOW - 9, text="fine"),
                   {"type": "assistant", "timestamp": 5, "message": "SECRETWORD"},
                   {"type": "assistant", "timestamp": iso(NOW), "message": {
                       "id": ["SECRETWORD"], "usage": {"output_tokens": 1}}},
                   {"type": "user", "message": None, "toolUseResult": "x", "origin": 3})
        snap = self.snap()
        self.assertEqual(snap["sessions"][0]["lastReply"], "fine")
        self.assertEqual(len(snap["warnings"]), 2)
        self.assertNotIn("SECRETWORD", json.dumps(snap))

    def test_impossible_numbers_become_null(self):
        for value in (-1, 10 ** 30, float("inf"), float("nan"), True):
            with self.subTest(value=value):
                self.live(startedAt=value, statusUpdatedAt=value)
                self.write("one.jsonl", assistant(NOW - 9, "m1", value, input_tokens=value),
                           mode="w")
                session = self.session()
                self.assertEqual((session["startedAt"], session["statusSince"]), (NOW - 9, None))
                self.assertEqual((session["contextTokens"], session["outputTokens60m"]), (0, 0))

    def test_unsafe_ids_are_left_out(self):
        self.live()
        self.write("one.jsonl", *(user(NOW - 9, origin=peer(msg_id))
                                  for msg_id in ("\ud800", "A" * 5000, SECRET, "good")))
        odd = os.fsencode(self.dir / "projects" / "demo") + b"/\xff.jsonl"
        with open(odd, "w") as f:
            f.write(json.dumps(user(NOW - 9)) + "\n")
        os.utime(odd, (NOW / 1000, NOW / 1000))
        snap = self.snap()
        self.assertEqual([m["id"] for m in snap["messages"]], ["good"])
        self.assertEqual([s["id"] for s in snap["sessions"]], ["one"])
        json.dumps(snap, ensure_ascii=False).encode()

    def test_pipes_and_link_loops(self):
        self.live()
        os.mkfifo(self.dir / "sessions" / "7.json")  # opening it would hang
        os.symlink("loop", self.dir / "projects" / "loop")
        self.assertEqual(self.session()["status"], "working")

    def test_broken_files_do_not_hide_other_sessions(self):
        self.live("one", 101)
        self.live("two", 102)
        (self.dir / "sessions" / "103.json").write_text("{SECRETWORD")
        (self.dir / "sessions" / "104.key").write_text("never read")
        self.json("sessions/105.json", {"pid": "x"})
        locked = self.write("one.jsonl", user(NOW - 5))
        self.write("two.jsonl", assistant(NOW - 5, text="fine"))
        locked.unlink()
        locked.mkdir()  # not a regular file
        snap = self.snap()
        self.assertEqual({s["id"] for s in snap["sessions"]}, {"one", "two"})
        self.assertTrue(snap["warnings"])
        self.assertNotIn("SECRETWORD", json.dumps(snap))

    def test_session_file_caught_half_written(self):
        self.live()
        self.snap()
        (self.dir / "sessions" / "100.json").write_text('{"pid": 1')
        self.assertEqual(self.session()["status"], "working")

    def test_missing_folders(self):
        collector = Collector(self.dir / "nothing", self.dir / "no-proc", now=lambda: NOW / 1000,
                              codex_dir=self.dir / "nothing", agy_dir=self.dir / "nothing")
        snap = collector.snapshot()
        self.assertEqual(snap["sessions"], [])
        self.assertIsNone(snap["machine"]["cpuPct"])
        self.assertEqual(len(snap["warnings"]), 2)

    def test_replaced_transcript_starts_over(self):
        self.live()
        self.write("one.jsonl", user(NOW - HOUR), turn_end(NOW - HOUR + MINUTE),
                   assistant(NOW - 60, "m1", 10, text="a longer first reply"))
        self.snap()
        self.write("one.jsonl", assistant(NOW - 50, "m1", 10, text="new"), mode="w")
        snap = self.snap()
        self.assertEqual(snap["sessions"][0]["lastReply"], "new")
        self.assertEqual(snap["sessions"][0]["outputTokens60m"], 10)
        self.assertEqual(snap["activity"]["one"]["bars"], [[NOW - 50, NOW]])

    def test_nothing_is_written(self):
        self.live()
        self.write("one.jsonl", user(NOW - 5))
        def listing():
            return sorted((str(p), p.stat().st_mtime_ns, p.stat().st_size)
                          for p in self.dir.rglob("*"))
        before = listing()
        self.snap()
        self.assertEqual(listing(), before)

    def test_command_line(self):
        out = subprocess.run([sys.executable, str(ROOT / "arrakeen.py"),
                              "--claude-dir", str(self.dir), "snapshot"],
                             capture_output=True, text=True, timeout=20, check=True)
        self.assertEqual(json.loads(out.stdout)["v"], 1)


class FakeReader:
    """Stands in for the reader of another program."""

    def __init__(self, *sessions, subagents=(), activity=None):
        self.found = {"sessions": list(sessions), "subagents": list(subagents),
                      "activity": activity or {}}
        self.asked = []

    def read(self, now):
        self.asked.append(now)
        if isinstance(self.found, Exception):
            raise self.found
        return self.found


def other(session_id, program="codex", **extra):
    empty = dict.fromkeys((
        "pid", "name", "kind", "statusDetail", "statusSince", "model", "cwd", "contextTokens",
        "outputTokens60m", "tool", "lastPrompt", "lastReply", "cpuPct", "memBytes", "startedAt",
        "lastActivityAt", "version"))
    return {**empty, "id": session_id, "program": program, "status": "idle", "prs": [], **extra}


def subagent(agent_id, session_id, **extra):
    return {"id": agent_id, "sessionId": session_id, "name": None, "type": None, "workflow": None,
            "status": "running", "startedAt": NOW - 9, "lastActivityAt": NOW, **extra}


class ProgramTest(CollectorCase):
    def test_programs_are_read_only_with_a_folder(self):
        self.assertEqual(self.collector.readers, {})
        with mock.patch("arrakeen_app.collector.CodexReader") as codex:
            collector = Collector(self.dir, self.proc.root, codex_dir="/c")
        self.assertEqual(collector.readers, {"codex": codex.return_value})
        codex.assert_called_once_with("/c", collector.machine, collector._warn)
        with mock.patch("arrakeen_app.collector.AgyReader") as agy:
            collector = Collector(self.dir, self.proc.root, agy_dir="/a")
        self.assertEqual(collector.readers, {"agy": agy.return_value})
        agy.assert_called_once_with("/a", collector.machine, collector._warn)

    def test_folders_on_the_command_line(self):
        home = os.environ["HOME"]
        agy = f"{home}/.gemini/antigravity-cli"
        cases = [([], {}, f"{home}/.codex", agy), ([], {"CODEX_HOME": "/env"}, "/env", agy),
                 (["--codex-dir", "/c", "--agy-dir", "/a"], {"CODEX_HOME": "/env"}, "/c", "/a")]
        for options, env, codex_dir, agy_dir in cases:
            with (self.subTest(options=options, **env),
                  mock.patch.dict(os.environ, {"CODEX_HOME": "", **env}),
                  mock.patch.object(sys, "argv", ["arrakeen.py", *options, "snapshot"]),
                  mock.patch.object(arrakeen, "Collector", side_effect=SystemExit) as made):
                self.assertRaises(SystemExit, arrakeen.main)
                self.assertEqual(made.call_args.kwargs,
                                 {"codex_dir": codex_dir, "agy_dir": agy_dir})

    def test_results_are_merged_in_order(self):
        self.live("early", 101, startedAt=NOW - 3 * HOUR)
        self.live("late", 102, startedAt=NOW - HOUR)
        self.write("gone.jsonl", user(NOW - 50))
        self.write("late/subagents/agent-a1.jsonl", assistant(NOW - 5, "m2"))
        self.json("projects/demo/late/subagents/agent-a1.meta.json", {})
        alone = self.snap()
        lane = {"bars": [[NOW - 9, NOW]], "agents": [[NOW - 9, NOW]],
                "tools": [{"name": "shell", "start": NOW - MINUTE, "end": NOW}]}
        codex = self.collector.readers["codex"] = FakeReader(
            other("c-ended", status="ended", startedAt=NOW - 5, version="0.10.0"),
            other("c-new", status="working", startedAt=NOW - 2 * HOUR, version="0.9.0"),
            other("c-old", version="0.10.0"),
            subagents=[subagent("s1", "c-new")], activity={"c-new": lane})
        self.collector.readers["agy"] = FakeReader(other("a-one", "agy", startedAt=NOW))
        snap = self.snap()
        self.assertEqual([(s["id"], s["program"]) for s in snap["sessions"]], [
            ("a-one", "agy"), ("late", "claude"), ("c-new", "codex"), ("early", "claude"),
            ("c-old", "codex"), ("c-ended", "codex"), ("gone", "claude")])
        self.assertEqual([(a["id"], a["sessionId"]) for a in snap["subagents"]],
                         [("s1", "c-new"), ("a1", "late")])
        self.assertEqual(snap["activity"]["c-new"], lane)
        self.assertEqual(snap["activity"]["c-old"], {"bars": [], "tools": [], "agents": []})
        self.assertEqual(set(snap["activity"]), {s["id"] for s in snap["sessions"]})
        self.assertEqual(snap["versions"], {"claude": ["2.1.0"], "codex": ["0.9.0", "0.10.0"]})
        self.assertEqual((snap["claudeVersions"], snap["warnings"]), (["2.1.0"], []))
        self.assertEqual(codex.asked, [NOW])
        # The Claude part is the same as without the others.
        self.assertEqual([s for s in snap["sessions"] if s["program"] == "claude"],
                         alone["sessions"])
        self.assertEqual({i: snap["activity"][i] for i in alone["activity"]}, alone["activity"])

    def test_names_of_other_programs_do_not_receive_messages(self):
        self.live("one", 101)
        self.write("one.jsonl", assistant(NOW - 9, tool=("s1", "SendMessage", {
            "to": "shared-name", "message": "hi"})), result(NOW - 8, "s1", {"msg_id": "x"}))
        self.collector.readers["codex"] = FakeReader(other("c-one", name="shared-name"))
        self.assertEqual([(m["from"], m["to"]) for m in self.snap()["messages"]], [("one", None)])

    def test_a_reader_that_fails_costs_one_warning(self):
        self.live()
        codex = self.collector.readers["codex"] = FakeReader()
        self.collector.readers["agy"] = FakeReader(other("a-one", "agy"))
        good = {"sessions": [other("c-one")], "subagents": [], "activity": {}}
        for found in (ValueError("SECRETWORD"), None, {}, {**good, "activity": None},
                      {**good, "sessions": [other("c-one"), {"id": "c-two"}]},
                      {**good, "subagents": [{"id": "s1"}]}):
            with self.subTest(found=found):
                codex.found = found
                snap = self.snap()
                self.assertEqual({s["id"] for s in snap["sessions"]}, {"one", "a-one"})
                self.assertEqual(set(snap["activity"]), {"one", "a-one"})
                self.assertEqual(len(snap["warnings"]), 1)
                self.assertIn("codex", snap["warnings"][0])
                self.assertNotIn("SECRETWORD", json.dumps(snap))
        codex.found = good
        snap = self.snap()
        self.assertEqual((len(snap["sessions"]), snap["warnings"]), (3, []))

    def test_warnings_of_a_reader_last_one_refresh(self):
        def read(now):
            reader.warn("odd")
            return FakeReader().found
        self.collector = Collector(self.dir, self.proc.root, codex_dir=self.dir / "nothing")
        reader = self.collector.readers["codex"]
        with mock.patch.object(reader, "read", read):
            self.snap()
            self.assertEqual(self.snap()["warnings"], ["odd"])
        self.assertEqual(self.snap()["warnings"], [])

    def test_without_a_claude_folder(self):
        missing = "the sessions folder could not be read (FileNotFoundError)"
        codex = self.dir.parent / "codex"
        for there, warnings in ((False, [missing]), (True, [])):
            if there:
                codex.mkdir()
            collector = Collector(self.dir / "typo", self.proc.root, codex_dir=codex)
            self.assertEqual(collector.snapshot()["warnings"], warnings)
        (self.dir / "sessions").rmdir()
        self.assertEqual(Collector(self.dir, self.proc.root, codex_dir=codex)
                         .snapshot()["warnings"], [missing])

    def test_one_id_in_two_programs(self):
        self.live()
        self.collector.readers["codex"] = FakeReader(
            other("one"), other("two", name="first"), other("two", name="second"),
            subagents=[subagent("s1", "one"), subagent("s2", "two")],
            activity={"one": {"bars": [[1, 2]]}})
        snap = self.snap()
        self.assertEqual([(s["id"], s["program"], s["name"]) for s in snap["sessions"]],
                         [("one", "claude", "name-one"), ("two", "codex", "first")])
        self.assertEqual([a["id"] for a in snap["subagents"]], ["s2"])
        self.assertEqual(snap["activity"]["one"]["bars"], [])
        self.assertEqual(len(snap["warnings"]), 1)


if __name__ == "__main__":
    unittest.main()
