import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from arrakeen_app.codex import call_summary
from arrakeen_app.collector import Collector
from arrakeen_app.machine import PAGE, TICKS
from test_collector import HOUR, MINUTE, NOW, SECOND, SECRET, CollectorCase, iso

BOOT = NOW - 100 * HOUR
SERVER = "codex\0app-server\0--listen\0"


def uid(n):
    return f"019b7c00-0000-7000-8000-{n:012x}"


ONE, TWO, KID, OLD = (uid(n) for n in (1, 2, 3, 4))


def row(at, kind, ordinal=None, **payload):
    head = {} if ordinal is None else {"ordinal": ordinal}
    return {"timestamp": iso(at), **head, "type": kind, "payload": payload}


def header(at, thread_id=ONE, **extra):
    return row(at, "session_meta", 0, **{
        "id": thread_id, "session_id": thread_id, "timestamp": iso(at), "cwd": "/work/start",
        "originator": "codex-tui", "cli_version": "0.180.0", "source": "cli", **extra})


def child(at, thread_id=KID, parent=ONE, **extra):
    return header(at, thread_id, **{
        "session_id": parent, "parent_thread_id": parent, "source": {"subagent": {"thread_spawn": {
            "parent_thread_id": parent, "agent_path": "/root/helper", "agent_role": "tester"}}},
        **extra})


def start(at, turn="T1", **extra):
    return row(at, "event_msg", type="task_started", turn_id=turn, **extra)


def end(at, turn="T1", kind="task_complete", **extra):
    return row(at, "event_msg", type=kind, turn_id=turn, **extra)


def context(at, **extra):
    return row(at, "turn_context", **{"cwd": "/work/demo", "model": "gpt-test", **extra})


def said(at, text, who="AgentMessage"):
    return row(at, "event_msg", type="item_completed", item={
        "type": who, "content": [{"type": "text", "text": text}]})


def script(at, text, call_id="c1"):
    return row(at, "response_item", type="custom_tool_call", call_id=call_id, name="exec",
               input=text)


def call(at, name, call_id="c1", **arguments):
    return row(at, "response_item", type="function_call", call_id=call_id, name=name,
               arguments=json.dumps(arguments))


def output(at, call_id="c1", kind="custom_tool_call_output"):
    return row(at, "response_item", type=kind, call_id=call_id, output="secret output")


def usage(at, response, tokens, session=ONE):
    return row(at, "token_usage_record", session_id=session, response_id=response,
               usage={"input_tokens": 5, "output_tokens": tokens})


def count(at, **last):
    info = {"last_token_usage": last} if last else None
    return row(at, "event_msg", type="token_count", info=info)


class CodexCase(CollectorCase):
    def setUp(self):
        super().setUp()
        self.home = self.dir.parent / "codex"
        (self.home / "thread-writer-locks").mkdir(parents=True)
        (self.home / "thread-writer-locks" / ".coordination.lock").touch()
        with open(self.proc.root / "stat", "a") as f:
            f.write(f"btime {BOOT // 1000}\n")
        self.locks = {}
        self.write_locks()
        self.collector = Collector(self.dir, self.proc.root, now=lambda: self.time / 1000,
                                   codex_dir=self.home)

    def write_locks(self):
        lines = ["1: POSIX  ADVISORY  WRITE 9 08:01:77 0 EOF\n"]
        for n, (thread_id, (pid, waiting, device)) in enumerate(self.locks.items(), 2):
            st = os.stat(self.lock_file(thread_id))
            device = device or f"{os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x}"
            lines.append(f"{n}: {'-> ' if waiting else ''}FLOCK  ADVISORY  WRITE {pid} "
                         f"{device}:{st.st_ino} 0 EOF\n")
        (self.proc.root / "locks").write_text("".join(lines))

    def lock_file(self, thread_id):
        return self.home / "thread-writer-locks" / f"{thread_id}.lock"

    def hold(self, thread_id=ONE, pid=100, began=NOW - 20 * HOUR, command="codex\0",
             waiting=False, device=None):
        """A process that has the thread open."""
        self.proc.process(pid, start=(began - BOOT) * TICKS // 1000)
        (self.proc.root / str(pid) / "cmdline").write_text(command)
        self.lock_file(thread_id).touch()
        self.locks[thread_id] = (pid, waiting, device)
        self.write_locks()

    def release(self, thread_id=ONE):
        del self.locks[thread_id]
        self.write_locks()

    def path(self, thread_id=ONE, day="2027/01/14"):
        return self.home / "sessions" / day / f"rollout-2027-01-14T10-00-00-{thread_id}.jsonl"

    def rollout(self, *rows, thread_id=ONE, new=False, mtime=NOW, day="2027/01/14"):
        """Adds rows to a file, or puts a new file in its place."""
        path = self.path(thread_id, day)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path.with_suffix(".new") if new else path, "a") as f:
            f.writelines(r if isinstance(r, str) else json.dumps(r) + "\n" for r in rows)
        if new:
            os.replace(f.name, path)
        os.utime(path, (mtime / 1000, mtime / 1000))

    def session(self, session_id=ONE):
        return super().session(session_id)

    def activity(self, session_id=ONE):
        return self.snap()["activity"][session_id]

    def state(self):
        session = self.session()
        return session["status"], session["statusDetail"], session["statusSince"]


class StatusTest(CodexCase):
    def test_shape(self):
        self.live("claude-one", pid=7)
        self.hold()
        self.rollout(header(NOW - HOUR), start(NOW - MINUTE), context(NOW - MINUTE))
        snap = self.snap()
        claude, codex = sorted(snap["sessions"], key=lambda s: s["program"])
        self.assertEqual(set(codex), set(claude))
        self.assertEqual(codex, {
            "id": ONE, "program": "codex", "pid": 100, "name": None, "kind": "interactive",
            "status": "working", "statusDetail": None, "statusSince": NOW - MINUTE,
            "model": "gpt-test", "cwd": "/work/demo", "contextTokens": None, "outputTokens60m": 0,
            "tool": None, "lastPrompt": None, "lastReply": None, "prs": [], "cpuPct": None,
            "memBytes": 10 * PAGE, "startedAt": NOW - HOUR, "lastActivityAt": NOW - MINUTE,
            "version": "0.180.0"})
        self.assertEqual(snap["versions"]["codex"], ["0.180.0"])
        self.assertEqual(snap["warnings"], [])
        json.dumps(snap, allow_nan=False)

    def test_turns_and_their_end(self):
        self.hold()
        self.rollout(header(NOW - HOUR))
        self.assertEqual(self.state(), ("idle", None, NOW - HOUR))
        self.rollout(start(NOW - 90), said(NOW - 80, "Done."))
        self.assertEqual(self.state(), ("working", None, NOW - 90))
        self.rollout(end(NOW - 70, "another"))
        self.assertEqual(self.state()[0], "working")
        self.rollout(end(NOW - 60), row(NOW - 50, "event_msg", type="thread_settings_applied"))
        self.assertEqual(self.state(), ("idle", None, NOW - 60))
        self.rollout(start(NOW - 40, "T2"), end(NOW - 30, "T2", "turn_aborted"))
        # An interrupted command can finish after its turn.
        self.rollout(row(NOW - 20, "event_msg", type="item_completed",
                         item={"type": "CommandExecution"}))
        self.assertEqual(self.state(), ("idle", None, NOW - 30))
        self.assertEqual(self.session()["lastActivityAt"], NOW - 20)

    def test_waiting(self):
        ask = script(NOW - 5, 'const r = await tools.request_permissions({reason: "x"});')
        more = script(NOW - 5, 'await tools.request_permissions({}); await tools.exec_command({})')
        question = [{"title": "Which port?"}]
        asked = [call(NOW - 9, "request_user_input_async", "c0", questions=question),
                 output(NOW - 8, "c0", "function_call_output")]
        nap = call(NOW - 5, "sleep", duration_ms=60000)
        user = context(NOW - 10, approvals_reviewer="user", approval_policy="on-request")
        for name, rows, expected in (
                ("question", [call(NOW - 5, "request_user_input", questions=question)],
                 ("waiting", "input needed", NOW - 5)),
                ("permission", [user, call(NOW - 5, "request_permissions")],
                 ("waiting", "permission request", NOW - 5)),
                ("in a script", [user, ask], ("waiting", "permission request", NOW - 5)),
                ("not known which", [user, more], ("working", None, NOW - 10)),
                ("asked, then sleeps", [*asked, nap], ("waiting", "input needed", NOW - 5)),
                ("asked, then works", [*asked, script(NOW - 5, "1")], ("working", None, NOW - 10)),
                ("answered", [*asked, said(NOW - 6, "80", "UserMessage"), nap],
                 ("working", None, NOW - 10)),
                ("asked in an earlier turn", [*asked, end(NOW - 7), start(NOW - 6, "T2"), nap],
                 ("working", None, NOW - 6)),
                ("only sleeps", [nap], ("working", None, NOW - 10))):
            with self.subTest(name):
                self.hold()
                self.rollout(header(NOW - HOUR), start(NOW - 10), *rows, new=True)
                self.assertEqual(self.state(), expected)
                self.assertIsNotNone(self.session()["tool"])
                self.rollout(output(NOW - 2, kind="function_call_output"))
                self.assertEqual(self.state()[:2], ("working", None))
                self.release()
                self.assertEqual(self.state()[0], "ended")
                self.path().unlink()

    def test_who_answers_a_permission_request(self):
        def rules(**granular):
            return {"granular": {"sandbox_approval": True, **granular}}

        self.hold()
        for reviewer, policy, expected in (
                ("user", "on-request", "waiting"), ("user", "untrusted", "waiting"),
                ("user", rules(request_permissions=True), "waiting"),
                ("user", rules(request_permissions=False), "working"),
                ("user", rules(), "working"), ("user", "never", "working"),
                ("auto_review", "on-request", "working"), (None, None, "working")):
            with self.subTest(reviewer=reviewer, policy=policy):
                about = {"approvals_reviewer": reviewer, "approval_policy": policy}
                self.rollout(header(NOW - HOUR), start(NOW - 10), context(NOW - 9, **about),
                             call(NOW - 5, "request_permissions"), new=True)
                self.assertEqual(self.state()[0], expected)

    def test_an_approval_that_may_be_pending(self):
        user = {"approvals_reviewer": "user", "approval_policy": "on-request"}
        outside = 'await tools.exec_command({cmd:"ls",sandbox_permissions:"require_escalated"})'
        maybe = "may be waiting for approval"

        def granular(allowed):
            return {**user, "approval_policy": {"granular": {"sandbox_approval": allowed}}}

        self.hold()
        for policy, text, expected in (
                (user, outside, maybe), (user, 'await tools.exec_command({cmd:"ls"})', None),
                (user, 'await tools.exec_command({cmd:"grep require_escalated"})', None),
                ({**user, "approvals_reviewer": "auto_review"}, outside, None),
                ({**user, "approval_policy": "never"}, outside, None),
                (granular(True), outside, maybe),
                (granular(False), outside, None),
                ({}, outside, None)):
            with self.subTest(policy=policy, text=text):
                self.rollout(header(NOW - HOUR), start(NOW - 10), context(NOW - 9, **policy),
                             script(NOW - 5, text), new=True)
                self.assertEqual(self.state(), ("working", expected, NOW - 10))
        self.rollout(header(NOW - HOUR), start(NOW - 10), context(NOW - 9, **user), call(
            NOW - 5, "exec_command", cmd="ls", sandbox_permissions="require_escalated"), new=True)
        self.assertEqual(self.state()[1], maybe)

    def test_ended(self):
        self.rollout(header(NOW - HOUR), start(NOW - 10), script(NOW - 5, "1"))
        ended = ("ended", None, NOW - 5)
        self.assertEqual(self.state(), ended)
        self.lock_file(ONE).touch()  # left behind by a killed process
        self.write_locks()
        self.assertEqual(self.state(), ended)
        self.hold(waiting=True)
        self.assertEqual(self.state(), ended)
        self.hold()
        self.assertEqual(self.state()[0], "working")
        (self.proc.root / "100" / "cmdline").unlink()
        self.proc.remove(100)
        session = self.session()
        self.assertEqual([session[k] for k in ("status", "pid", "cpuPct", "memBytes", "tool")],
                         ["ended", None, None, None, None])
        self.time += 24 * HOUR
        self.assertEqual(self.snap()["sessions"], [])

    def test_a_lock_on_another_device(self):
        self.rollout(header(NOW - HOUR), start(NOW - 10))
        self.hold(device="fe:99")
        self.assertEqual(self.state()[0], "ended")  # some other file with the same inode
        (self.proc.root / "100" / "fd").mkdir()
        (self.proc.root / "100" / "fd" / "3").symlink_to(self.lock_file(ONE))
        self.assertEqual(self.state()[0], "working")

    def test_a_turn_does_not_outlive_its_process(self):
        self.hold()
        self.rollout(header(NOW - 9 * HOUR), start(NOW - 8 * HOUR), script(NOW - 7 * HOUR, "1"))
        self.assertEqual(self.state()[0], "working")
        self.hold(began=NOW - HOUR)  # killed, and later opened again
        self.rollout(row(NOW - HOUR, "event_msg", type="thread_settings_applied"))
        self.assertEqual(self.state(), ("idle", None, NOW - 7 * HOUR))
        self.assertIsNone(self.session()["tool"])
        bar = [NOW - 8 * HOUR, NOW - 7 * HOUR]
        self.assertEqual(self.activity()["bars"], [bar])
        self.rollout(start(NOW - MINUTE, "T2"))
        self.assertEqual(self.state(), ("working", None, NOW - MINUTE))
        self.assertIsNone(self.session()["tool"])
        self.assertEqual(self.activity()["bars"], [bar, [NOW - MINUTE, NOW]])

    def test_processes(self):
        def usage_of(thread_id=ONE):
            return [self.session(thread_id)[k] for k in ("pid", "memBytes")]

        self.rollout(header(NOW - HOUR))
        self.rollout(child(NOW - HOUR), thread_id=KID)
        self.hold()
        self.hold(KID)
        self.hold(OLD)  # a terminal without a prompt has no file yet
        self.proc.process(101, ppid=100, pages=5)
        self.assertEqual(usage_of(), [100, 15 * PAGE])
        self.assertEqual([s["id"] for s in self.snap()["sessions"]], [ONE])
        self.rollout(header(NOW - HOUR, TWO), thread_id=TWO)
        self.hold(TWO)  # one process with two sessions
        self.assertEqual(usage_of(), [None, None])
        self.assertEqual(usage_of(TWO), [None, None])
        self.release(TWO)
        self.assertEqual(usage_of(), [100, 15 * PAGE])
        self.hold(command=SERVER)
        self.assertEqual(usage_of(), [None, None])
        self.assertEqual(self.session()["status"], "idle")

    def test_kinds(self):
        for extra, kind in (({}, "interactive"), ({"source": "vscode"}, "interactive"),
                            ({"source": "exec", "originator": "codex_exec"}, "exec"),
                            ({"source": "vscode", "originator": "Some Desktop"}, "Some Desktop"),
                            ({"source": {"custom": "app"}, "originator": "app"}, "app")):
            with self.subTest(kind):
                self.rollout(header(NOW - HOUR, **extra), new=True)
                self.assertEqual(self.session()["kind"], kind)


class TextTest(CodexCase):
    def test_model_folder_context_and_reply(self):
        self.rollout(header(NOW - HOUR), count(NOW - 99), said(NOW - 98, "r" * 700),
                     said(NOW - 97, "  "))
        session = self.session()
        self.assertEqual([session[k] for k in ("model", "cwd", "contextTokens")],
                         [None, "/work/start", None])
        self.assertEqual(session["lastReply"], "r" * 599 + "…")
        self.rollout(context(NOW - 90), count(NOW - 89, input_tokens=700, total_tokens=900),
                     count(NOW - 88))
        session = self.session()
        self.assertEqual([session[k] for k in ("model", "cwd", "contextTokens")],
                         ["gpt-test", "/work/demo", 700])
        self.rollout(count(NOW - 80, input_tokens=0, total_tokens=300))  # after a compaction
        self.assertEqual(self.session()["contextTokens"], 300)

    def test_prompts(self):
        reply = "<send_user_message_question_reply>\n{}\n</send_user_message_question_reply>"
        answers = json.dumps([{"question": "Which?", "answer": "port 80"},
                              {"question": "Sure?", "answer": "yes"}])
        for text, expected in (
                ("Build it", "Build it"), ("p" * 700, "p" * 599 + "…"), ("", None),
                ("# Context from my IDE:\n- a.py\n\n## My request for Codex:\nFix it", "Fix it"),
                ("# Files mentioned by the user:\n\n## My request:\nLook\n## My request:\n",
                 "Look\n## My request:"),
                ("# Context from nowhere", "# Context from nowhere"),
                (reply.format(answers), "port 80\nyes"),
                (reply.format(answers) + "\nGo on", "port 80\nyes\nGo on"),
                (reply.format("[oops"), reply.format("[oops")),
                (reply.format("[" * 9000), reply.format("[" * 9000)[:599] + "…")):
            with self.subTest(text[:40]):
                self.rollout(header(NOW - HOUR), said(NOW - 9, "before", "UserMessage"),
                             said(NOW - 8, text, "UserMessage"), new=True)
                self.assertEqual(self.session()["lastPrompt"], expected)

    def test_only_messages_of_the_user_are_prompts(self):
        self.rollout(header(NOW - HOUR), said(NOW - 9, "Build it", "UserMessage"),
                     row(NOW - 8, "response_item", type="message", role="user",
                         content=[{"type": "input_text", "text": "# AGENTS.md instructions"}]))
        self.assertEqual(self.session()["lastPrompt"], "Build it")

    def test_names(self):
        def index(*rows):
            with open(self.home / "session_index.jsonl", "a") as f:
                f.writelines(r if isinstance(r, str) else json.dumps(r) + "\n" for r in rows)

        self.rollout(header(NOW - HOUR))
        self.assertIsNone(self.session()["name"])
        self.rollout(said(NOW - 9, "", "UserMessage"), said(NOW - 8, "Build it", "UserMessage"))
        self.rollout(said(NOW - 7, "Now test it", "UserMessage"))
        self.assertEqual(self.session()["name"], "Build it")  # until it has a title
        index({"id": ONE, "thread_name": "First"}, {"id": TWO, "thread_name": "Other"},
              {"id": 5, "thread_name": []}, '{"id": "')
        self.assertEqual(self.session()["name"], "First")
        index(ONE + '", "thread_name": "Second"}\n')
        self.assertEqual(self.session()["name"], "Second")
        self.assertEqual(self.snap()["warnings"], [])

    def test_secrets_are_masked_everywhere(self):
        key = f"key {SECRET} "
        self.hold()
        self.rollout(
            header(NOW - HOUR, cli_version=SECRET, source="vscode", originator=SECRET),
            start(NOW - 2 * MINUTE), context(NOW - 9, cwd=f"/work/{SECRET}", model=SECRET),
            said(NOW - 8, key, "UserMessage"), said(NOW - 7, key),
            call(NOW - MINUTE, SECRET, "done"), output(NOW - 6, "done"),
            script(NOW - 5, f'await tools.exec_command({{cmd: "curl {SECRET}"}})'))
        self.rollout(child(NOW - 9, source={"subagent": {"thread_spawn": {
            "agent_path": f"/root/{SECRET}", "agent_role": SECRET}}}), thread_id=KID)
        (self.home / "session_index.jsonl").write_text(
            json.dumps({"id": ONE, "thread_name": key}) + "\n")
        for inner in (f'await tools.web__run({{q: "{SECRET}"}})', f"// note\n{SECRET}",
                      f"*** Update File: /a/{SECRET}"):
            snap = json.dumps(self.snap())
            self.assertNotIn(SECRET[7:], snap)
            self.assertGreaterEqual(snap.count("[masked]"), 11)
            self.rollout(output(NOW - 4), script(NOW - 3, inner))
        self.assertNotIn("secret output", snap)


class ToolTest(CodexCase):
    def test_names_and_summaries(self):
        cases = [
            (script(NOW, 'let r=await tools.exec_command({cmd:"make \\"all\\"",yield_time_ms:9});'),
             "exec_command", 'make "all"'),
            (script(NOW, 'await tools.exec_command({workdir: "/w", "cmd": "ls"});'),
             "exec_command", "ls"),
            (script(NOW, "await tools.exec_command({cmd: `ls \"$X\" 'a' \\`b\\` \\u{1}\n\\x41`})"),
             "exec_command", "ls \"$X\" 'a' `b` u{1}\nA"),
            (script(NOW, "await tools.exec_command({\n  cmd: 'echo \"\\'\\ud83d\\ude00\"',\n})"),
             "exec_command", "echo \"'\U0001f600\""),
            (script(NOW, "// first\n\n  const c = `ls`;\nawait tools.exec_command({cmd: c});"),
             "exec_command", "const c = `ls`;"),
            # Name and summary are of the same call.
            (script(NOW, 'const p = 1;\nawait tools.update_plan({}); tools.exec_command({cmd:"ls"})'),
             "update_plan", "const p = 1;"),
            (script(NOW, 'const c = 1;\nawait tools.exec_command({cmd: c}, {cmd:"ls"});'),
             "exec_command", "const c = 1;"),
            (script(NOW, 'const c = 1;\ntools.exec_command({cmd: c}); tools.exec_command({cmd:"ls"})'),
             "exec_command", "const c = 1;"),
            (script(NOW, 'await tools.exec_command({cmd: c}); tools.apply_patch("*** Add File: /x")'),
             "exec_command", 'await tools.exec_command({cmd: c}); tools.apply_patch("*** Add File: /x")'),
            (script(NOW, 'await tools.apply_patch("*** Update File: /a b.py\\n");'),
             "apply_patch", "/a b.py"),
            (script(NOW, "text(1 + 1)"), "exec", "text(1 + 1)"),
            (script(NOW, "// only a note"), "exec", None),
            (row(NOW, "response_item", type="custom_tool_call", call_id="c1", name="apply_patch",
                 input="*** Begin Patch\n*** Add File: /new.py\n+tools.exec_command({cmd:'ls'})"),
             "apply_patch", "/new.py"),
            (call(NOW, "exec_command", cmd="x" * 200), "exec_command", "x" * 159 + "…"),
            (call(NOW, "shell", command=["bash", "-lc", "ls"]), "shell", "bash -lc ls"),
            (call(NOW, "request_user_input", questions=[{"question": "Which?"}]),
             "request_user_input", "Which?"),
            (call(NOW, "spawn_agent", task_name="kid", message="gAAAA"), "spawn_agent", "kid"),
            (call(NOW, "send_message", target="x", message="gAAAA"), "send_message", None),
            (call(NOW, "write_stdin", chars="typed password"), "write_stdin", None),
            (row(NOW, "response_item", type="function_call", call_id="c1", name="odd",
                 arguments="[" * 9000), "odd", None),
            (row(NOW, "response_item", type="function_call", call_id="c1", name=["odd"],
                 arguments=5), None, None)]
        self.hold()
        for opened, name, summary in cases:
            with self.subTest(name=name, summary=summary):
                self.rollout(header(NOW - HOUR), start(NOW - 9), opened, new=True)
                self.assertEqual(self.session()["tool"],
                                 {"name": name, "summary": summary, "startedAt": NOW})
                self.assertEqual(self.snap()["warnings"], [])

    def test_long_scripts_are_quick(self):
        for text in ("tools.exec_command({a, " * 5000 + '"' + "\\" * 50_000,
                     "tools.exec_command({" + " " * 100_000 + "x",
                     "tools.exec_command({" + ", " * 100_000 + "x",
                     "tools.exec_command({cmd:`" + "a\\`'" * 100_000):
            before = time.monotonic()
            call_summary({"name": "exec", "input": text})
            self.assertLess(time.monotonic() - before, 5)  # was minutes

    def test_running_and_finished(self):
        self.hold()
        self.rollout(header(NOW - HOUR), start(NOW - 10 * MINUTE),
                     script(NOW - 9 * MINUTE, "await tools.exec_command({})", "long"),
                     script(NOW - 40 * SECOND, "await tools.web__run({})", "new"),
                     script(NOW - 45 * SECOND, "1", "short"), output(NOW - 44 * SECOND, "short"))
        self.assertEqual(self.session()["tool"]["name"], "web__run")
        self.assertEqual(self.activity()["tools"], [
            {"name": "exec_command", "start": NOW - 9 * MINUTE, "end": NOW},
            {"name": "web__run", "start": NOW - 40 * SECOND, "end": NOW}])
        self.rollout(output(NOW - 8 * MINUTE, "long"), output(NOW - 8 * MINUTE, "long"),
                     end(NOW - 5, kind="turn_aborted"))
        self.assertIsNone(self.session()["tool"])
        self.assertEqual(self.activity(), {
            "bars": [[NOW - 10 * MINUTE, NOW - 5]], "agents": [], "tools": [
                {"name": "exec_command", "start": NOW - 9 * MINUTE, "end": NOW - 8 * MINUTE}]})

    def test_only_the_last_24_hours(self):
        self.hold()
        self.rollout(header(NOW - 40 * HOUR), start(NOW - 30 * HOUR), end(NOW - 29 * HOUR),
                     start(NOW - 25 * HOUR, "T2"), script(NOW - 25 * HOUR, "1"),
                     output(NOW - 23 * HOUR), end(NOW - 23 * HOUR, "T2"))
        span = [NOW - 25 * HOUR, NOW - 23 * HOUR]
        self.assertEqual(self.activity(), {
            "bars": [span], "agents": [], "tools": [
                {"name": "exec", "start": span[0], "end": span[1]}]})


class TokenTest(CodexCase):
    def test_each_response_counts_once_for_its_session(self):
        self.rollout(header(NOW - 3 * HOUR), usage(NOW - 2 * HOUR, "old", 1000),
                     usage(NOW - 9, "a", 10), usage(NOW - 8, "a", 10), usage(NOW - 7, "b", 5),
                     row(NOW - 6, "event_msg", type="raw_response_completed", response_id="r",
                         token_usage={"output_tokens": 7}))
        self.rollout(header(NOW - 3 * HOUR, TWO), usage(NOW - 5, "b", 5), thread_id=TWO)
        self.rollout(child(NOW - HOUR), usage(NOW - 9, "k", 100), thread_id=KID)
        self.rollout(child(NOW - HOUR, OLD, source={"subagent": {"other": "guardian"}}),
                     usage(NOW - 9, "r", 7), thread_id=OLD)
        self.assertEqual(self.session()["outputTokens60m"], 122)
        self.assertEqual(self.session(TWO)["outputTokens60m"], 0)
        self.time += HOUR
        self.assertEqual(self.session()["outputTokens60m"], 0)

    def test_unknown_in_older_versions(self):
        self.rollout(header(NOW - HOUR), count(NOW - 9, input_tokens=5))
        self.assertIsNone(self.session()["outputTokens60m"])


class SubagentTest(CodexCase):
    def setUp(self):
        super().setUp()
        self.hold(command=SERVER)
        self.hold(KID, command=SERVER)
        self.rollout(header(NOW - HOUR))

    def subagents(self):
        return self.snap()["subagents"]

    def status(self):
        return [a["status"] for a in self.subagents()]

    def test_states(self):
        self.rollout(child(NOW - 20 * MINUTE), thread_id=KID)
        self.assertEqual(self.subagents(), [{
            "id": KID, "sessionId": ONE, "name": "helper", "type": "tester", "status": "unknown",
            "startedAt": NOW - 20 * MINUTE, "lastActivityAt": NOW - 20 * MINUTE, "workflow": None}])
        self.rollout(start(NOW - 19 * MINUTE), thread_id=KID)
        self.assertEqual(self.status(), ["running"])
        self.assertEqual(self.activity()["agents"], [[NOW - 19 * MINUTE, NOW]])
        self.release(KID)
        self.assertEqual(self.status(), ["stopped"])
        self.hold(KID, command=SERVER)
        self.rollout(end(NOW - 9 * MINUTE), thread_id=KID)
        self.assertEqual(self.status(), ["done"])  # although its lock is still held
        self.assertEqual(self.session()["lastActivityAt"], NOW - 9 * MINUTE)
        self.assertEqual(self.session()["status"], "idle")
        self.rollout(start(NOW - 8 * MINUTE, "T2"), end(NOW - 7 * MINUTE, "T2", "turn_aborted"),
                     thread_id=KID)
        self.assertEqual(self.status(), ["stopped"])
        self.rollout(start(NOW - 6 * MINUTE, "T3"), said(NOW - 5 * MINUTE, "x"), thread_id=KID)
        self.assertEqual(self.status(), ["running"])
        self.release(KID)
        self.assertEqual(self.status(), ["stopped"])
        self.assertEqual(self.activity()["agents"], [
            [NOW - 19 * MINUTE, NOW - 9 * MINUTE], [NOW - 8 * MINUTE, NOW - 7 * MINUTE],
            [NOW - 6 * MINUTE, NOW - 5 * MINUTE]])
        self.time += HOUR
        self.assertEqual(self.status(), [])

    def test_only_of_running_sessions(self):
        self.rollout(child(NOW - 9), start(NOW - 8), thread_id=KID)
        self.release()
        self.assertEqual(self.status(), [])
        self.assertEqual([s["id"] for s in self.snap()["sessions"]], [ONE])

    def test_copied_rows_are_the_parents(self):
        def copy(ordinal, r):
            return {**r, "ordinal": ordinal}

        self.rollout(
            child(NOW - 90, subagent_history_start_ordinal=5), copy(1, header(NOW - 90)),
            copy(2, start(NOW - 90, "P")), copy(3, usage(NOW - 90, "copied", 50)),
            copy(4, end(NOW - 90, "P", "turn_aborted")), copy(5, start(NOW - 80)),
            thread_id=KID)
        [agent] = self.subagents()
        self.assertEqual((agent["id"], agent["status"], agent["name"]), (KID, "running", "helper"))
        self.rollout(copy(6, end(NOW - 50)), thread_id=KID)
        self.assertEqual(self.status(), ["done"])
        self.assertEqual(self.activity()["agents"], [[NOW - 80, NOW - 50]])
        self.assertEqual(self.session()["outputTokens60m"], 0)

    def test_reviewers_and_internal_threads(self):
        self.rollout(child(NOW - 90, source={"subagent": {"other": "guardian"}}), start(NOW - 80),
                     end(NOW - 70), thread_id=KID)
        [agent] = self.subagents()
        self.assertEqual([agent[k] for k in ("name", "type", "status")],
                         [None, "guardian", "done"])
        for source in ({"subagent": "review"}, {"internal": "memory_consolidation"}):
            self.rollout(header(NOW - 90, KID, source=source), thread_id=KID, new=True)
            snap = self.snap()  # without a parent it belongs nowhere
            self.assertEqual(([s["id"] for s in snap["sessions"]], snap["subagents"]), ([ONE], []))

    def test_a_fork_of_the_user_is_a_session(self):
        self.rollout({**header(NOW - 90, TWO, forked_from_id=ONE), "ordinal": 61}, thread_id=TWO)
        session = self.session(TWO)
        self.assertEqual([session[k] for k in ("status", "model", "lastPrompt", "contextTokens")],
                         ["ended", None, None, None])


class FileTest(CodexCase):
    def test_which_files_are_followed(self):
        old = NOW - 90 * HOUR
        self.rollout(header(old), thread_id=ONE, mtime=old, day="2026/11/02")
        self.rollout(header(old, OLD), thread_id=OLD, mtime=old)
        self.rollout(header(old, KID), thread_id=KID)  # touched, but without new rows
        self.rollout(header(NOW - 9, TWO), thread_id=TWO)
        folder = self.path().parent
        for name in (f"rollout-2027-01-14T10-00-00-{uid(9)}.jsonl.zst", "notes.jsonl",
                     "rollout-2027-01-14T10-00-00-../../x.jsonl".replace("/", "")):
            (folder / name).write_text("{}\n")
        (folder / f"rollout-2027-01-14T10-00-00-{uid(10)}.jsonl").mkdir()
        self.hold()
        snap = self.snap()
        self.assertEqual([(s["id"], s["status"]) for s in snap["sessions"]],
                         [(ONE, "idle"), (TWO, "ended")])
        self.assertEqual(set(self.collector.readers["codex"].threads), {ONE, TWO, KID})
        self.assertEqual(snap["warnings"], [])

    def test_two_files_with_one_id(self):
        self.rollout(header(NOW - HOUR), said(NOW - 9, "new"))
        self.rollout(header(NOW - HOUR), said(NOW - 8, "old"), mtime=NOW - 9, day="2027/01/13")
        self.assertEqual(self.session()["lastReply"], "new")
        self.assertEqual(len(self.snap()["sessions"]), 1)

    def test_resumed_rewritten_and_half_written(self):
        self.hold()
        first = json.dumps(header(NOW - HOUR))
        self.rollout(first[:50])
        self.assertEqual(self.snap()["sessions"], [])
        self.assertEqual(self.snap()["warnings"], [])
        self.rollout(first[50:] + "\n", start(NOW - 90), usage(NOW - 80, "a", 10), end(NOW - 70))
        self.assertEqual(self.session()["outputTokens60m"], 10)
        line = json.dumps(start(NOW - 60, "T2"))
        self.rollout(line[:-9])
        self.assertEqual(self.state()[0], "idle")
        self.rollout(line[-9:] + "\n")
        self.assertEqual(self.state()[0], "working")
        self.assertEqual(self.activity()["bars"], [[NOW - 90, NOW - 70], [NOW - 60, NOW]])

        self.rollout(header(NOW - HOUR), usage(NOW - 50, "b", 3), new=True)
        self.assertEqual(self.state()[0], "idle")
        self.assertEqual(self.session()["outputTokens60m"], 3)
        with open(self.path(), "w") as f:  # shorter
            f.write(json.dumps(header(NOW - HOUR, cli_version="0.181.0")) + "\n")
        session = self.session()
        self.assertEqual((session["version"], session["outputTokens60m"]), ("0.181.0", 0))
        self.assertEqual(self.activity()["bars"], [])

    def test_corrupt_lines_and_files_without_a_header(self):
        self.rollout(header(NOW - HOUR), "{oops\n", "[]\n", said(NOW - 9, "fine"))
        self.rollout(start(NOW - 9), header(NOW - 9, OLD), thread_id=TWO)
        snap = self.snap()
        self.assertEqual([(s["id"], s["lastReply"]) for s in snap["sessions"]], [(ONE, "fine")])
        self.assertEqual(snap["warnings"], ["a Codex file without its first row was skipped",
                                            "corrupt Codex lines skipped: 2"])

    def test_strange_shapes(self):
        self.hold()
        strange = (None, 5, -1, 1e999, "", "x", [], [None, 5, [], {}], {}, {"type": 5}, True)
        rows = [start(NOW - 90), context(NOW - 80), said(NOW - 70, "x"), usage(NOW - 60, "a", 1),
                count(NOW - 50, input_tokens=1), script(NOW - 40, "1"), output(NOW - 30),
                call(NOW - 20, "shell", "c2", command=["ls"]), end(NOW - 10)]
        self.rollout(header(NOW - HOUR), start(NOW - 99, "T0"))
        for r in (header(NOW - HOUR), *rows):
            self.rollout({**r, "payload": None}, *({**r, "timestamp": v} for v in strange),
                         *({**r, "payload": {**r["payload"], key: v}}
                           for key in r["payload"] for v in strange))
        for n, key in enumerate(header(0)["payload"], 20):
            for m, value in enumerate(strange):
                bad = header(NOW - HOUR, uid(100 * n + m), subagent_history_start_ordinal=value)
                if key != "id":
                    bad["payload"][key] = value
                self.rollout(bad, *rows[:-1], thread_id=uid(100 * n + m))
        snap = self.snap()
        json.dumps(snap, allow_nan=False)
        # All but the two whose source is an object without "custom".
        self.assertEqual(len(snap["sessions"]), 1 + 7 * len(strange) - 2)
        self.assertEqual(snap["warnings"], [])
        self.rollout(start(NOW - 5, "T9"))
        self.assertEqual(self.state(), ("working", None, NOW - 5))

    def test_missing_folders(self):
        (self.proc.root / "locks").unlink()  # not needed as long as there is no thread
        self.assertEqual(self.snap()["warnings"], [])
        for folder in (self.home, self.home / "nowhere"):
            self.collector = Collector(self.dir, self.proc.root, now=lambda: self.time / 1000,
                                       codex_dir=folder)
            snap = self.snap()
            self.assertEqual((snap["sessions"], snap["warnings"]), ([], []))

    def test_nothing_is_claimed_without_locks(self):
        self.live("claude-one", pid=7)
        self.rollout(header(NOW - HOUR), start(NOW - 9))
        self.hold()
        (self.proc.root / "locks").unlink()
        snap = self.snap()
        self.assertEqual([s["id"] for s in snap["sessions"]], ["claude-one"])
        self.assertEqual(snap["warnings"], ["codex sessions could not be read (FileNotFoundError)"])
        self.write_locks()
        for file in (self.home / "thread-writer-locks").iterdir():
            file.unlink()
        snap = self.snap()
        self.assertEqual([s["id"] for s in snap["sessions"]], ["claude-one"])
        self.assertEqual(len(snap["warnings"]), 1)

    def test_nothing_is_written(self):
        def tree():
            return {str(p): (p.stat().st_size, p.stat().st_mtime_ns)
                    for p in [self.home, *self.home.rglob("*")]}

        self.hold()
        self.rollout(header(NOW - HOUR), start(NOW - 9))
        before = tree()
        self.snap()
        self.assertEqual(tree(), before)
