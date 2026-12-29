# Data contract

Checked on Linux with Claude Code 2.1.358, Codex CLI 0.180.0 (its background server: 0.177.4) and
Antigravity CLI (agy) 1.6.4. The formats are undocumented and may change.

## Hard rules
- Python 3 standard library only. Never write under `~/.claude`, `~/.codex` or `~/.gemini`; never lock
  a file there; never signal or control a session.
- SQLite never opens a file there: in WAL mode even a reader takes locks and can create files.
- Never open credentials: `~/.claude/.credentials.json`, `sessions/*.key`, `daemon/*`;
  `~/.codex/auth.json`; `~/.gemini/antigravity-cli/antigravity-oauth-token`, `daemon/cli-server.json`,
  `~/.config/antigravity/*`.
- All text leaving the collector passes through `mask.mask()` BEFORE it is truncated.
- The folders are constructor arguments, so tests run on synthetic folders.

`collector.py` reads Claude Code and merges in what `codex.py` and `agy.py` find. A reader that fails
costs one warning and only its own sessions. A program without a folder is not in use: no warning.

## Claude Code (under ~/.claude or $CLAUDE_CONFIG_DIR)
- `sessions/<pid>.json`: pid, procStart, sessionId, cwd, kind (`interactive`/`bg`), name, status,
  waitingFor, statusUpdatedAt, startedAt, promptedAt, version, jobId, optional tmux.
  Alive only if `/proc/<pid>/stat` field 22 equals `procStart` (parse after the last `)`).
- status: `busy` = working. `waiting` = waiting (waitingFor: `permission prompt`, `input needed`).
  `shell` = turn over, a background command still runs: idle, unless `jobs/<jobId>/state.json`
  has tempo `blocked`: waiting, detail = its `needs`. `idle` = idle. Unknown value: idle plus a warning.
- `projects/*/<sessionId>.jsonl`: main transcript; may be missing. Rows used:
  - `assistant`: message.{id,model,usage,content,stop_reason}. One API message spans several rows
    repeating the same id and usage: count output_tokens once per message id, GLOBALLY across files
    (resumed/forked transcripts copy rows). Ignore model `<synthetic>`.
    context = input_tokens + cache_read_input_tokens + cache_creation_input_tokens of the last real row
    of the main transcript.
  - `call-started` {toolUseId,name,input,timestamp} usually precedes the `tool_use` row, not always.
    Main transcripts only. `user` rows hold `tool_result` blocks with tool_use_id. Open call = running
    tool, only while the session is working or waiting. A tool that returns `async_launched` is finished.
  - `last-prompt`.lastPrompt; last non-empty assistant `text` block = last reply.
  - `pr-link` {prNumber,prUrl,prRepository}: repeats often, dedupe by URL. Only https URLs.
  - `system` subtype `turn_duration` {durationMs,timestamp}: end of a turn.
  - `user` rows without `origin` and `promptSource` whose text starts with `<command-name>` or
    `<local-command-` come from commands Claude Code handles itself (/model): not a prompt.
  - `custom-title`, `agent-name`, `ai-title`: name fallback, in that order, for ended sessions.
  - Sent message: assistant tool_use `SendMessage` (input.message, summary, to), whose user row has
    toolUseResult.msg_id. Received: `origin` {kind:"peer",msg_id,body,name,from,verifiedPeerPid,
    verifiedPeerProcStart} on a `user` row, or `attachment.origin` on an `attachment` row.
    Join by msg_id; sender = session owning the send. Peer rows with `senderTaskId` come from a
    subagent and are NOT session messages.
- `projects/*/<sessionId>/subagents/**/agent-<id>.jsonl` with `agent-<id>.meta.json`
  {agentType, description, workflowPhase, inWorkflowRun, toolUseId, finished, model}.
  Direct subagent: done when finished is true or its handback arrived.
  Workflow subagent (`subagents/workflows/<runId>/`): `journal.jsonl` rows `started`/`result` by agentId;
  `<sessionId>/workflows/<runId>.json` status `completed`/`killed` ends the rest.
  Subagent output tokens count toward the parent session.
- Other `api-request*`, `data-flow-records` rows are large (12 MB lines exist): skip by a cheap byte
  test before json parsing.

## Codex (under ~/.codex or $CODEX_HOME)
- `thread-writer-locks/<id>.lock`: the process that has a thread open holds a flock on it, since 0.147.
  `/proc/locks` tells its pid. The file can stay behind, so its existence means nothing. When this
  folder is missing or empty, no Codex session is shown and a warning says so.
- `session_index.jsonl` {id, thread_name}: names; the last row of an id counts. Else the first prompt.
- `sessions/YYYY/MM/DD/rollout-<time>-<id>.jsonl`, by the day of creation. Rows {timestamp, ordinal,
  type, payload}. `.zst` files are old and ignored. Rows used:
  - `session_meta`, first row only: id, session_id, timestamp, cwd, originator, cli_version, source.
    source is text or {custom}: a session. {subagent}: a subagent of session_id, also the automatic
    reviewer (`other`: `guardian`). Its rows with an ordinal below `subagent_history_start_ordinal`
    are copies of the parent's.
  - `event_msg` `task_started`, `task_complete`, `turn_aborted` {turn_id}: a turn. After a crash the end
    is missing: a turn older than its process is over and ends at its last row of work.
  - `turn_context`: model, cwd, approval_policy, approvals_reviewer.
  - `event_msg` `item_completed`: `UserMessage` = prompt, `AgentMessage` = reply.
  - `response_item` `custom_tool_call`, `function_call` and their `_output`, joined by call_id: tools.
    The tool `exec` runs JavaScript: name and summary are of the first `tools.<name>(` in it.
  - `event_msg` `token_count`: context = last_token_usage.input_tokens (total_tokens when that is 0).
  - `token_usage_record` {response_id, session_id, usage.output_tokens}: counted once per response_id.
- Status: lock not held = ended; no open turn = idle; else working, or waiting when one of these is open:
  - `request_user_input`, or `sleep` after an unanswered `request_user_input_async`: `input needed`.
  - `request_permissions`: `permission request`, only if the user answers it: approvals_reviewer is
    `user`, and approval_policy is neither `never` nor granular without this rule.
- No row says that a command waits for approval. A working session whose open command needs the user's
  (`require_escalated`) has the statusDetail `may be waiting for approval`, also while it runs.
- pid, cpuPct and memBytes are null when one process serves several sessions (`codex app-server`).
- kind: `interactive`, `exec`, or the name of the client. prs is always empty.

## agy (under ~/.gemini/antigravity-cli)
- Running: a process named `agy` holds `presence/<id>.lock` open. The file stays after the end, so
  alone it only says that the id is a session: subagents never have one. A process with
  `daemon/cli-server.lock` open serves many sessions: pid, cpuPct and memBytes are null. The version
  is in the first 4 KB of the process's own `log/cli-*.log`, so ended sessions have none.
- `conversation_summaries.db`, table `conversation_summaries`: title, preview, workspace_uris, status,
  has_waiting_steps, not_fully_idle, last_modified_time, agent_name, parent_conversation_id,
  non_top_level (1 on a session = `agy -p`, kind `print`). The only source for `waiting`; about 1 s
  late. The bytes of the `.db` and `-wal` files are read, the committed frames applied, and SQLite
  opens that copy in memory.
- State: has_waiting_steps = waiting, also of a subagent (statusDetail `subagent: ...`). RUNNING, BUSY,
  CANCELING = working. IDLE = idle, also with not_fully_idle (background work). Ignored when older
  than the process. Unknown value: idle plus a warning. Without the table: an unfinished turn is
  working, plus a warning; never waiting.
- A conversation that is not on screen runs while the process that had its files open lives and the
  table says that it is busy, waiting or not fully idle.
- `brain/<id>/.system_generated/logs/transcript.jsonl`: one row per finished step; created_at is its
  start in whole seconds.
  - `USER_INPUT` starts a turn (text inside `<USER_REQUEST>`), `SYSTEM_MESSAGE` too when none is open.
    `PLANNER_RESPONSE` without tool_calls ends it, as do status CANCELED and `CHECKPOINT` after
    `/compact`. A turn within one second counts as one second.
  - The result of call i (from 0) of the answer at step s is the `GENERIC` row at step s+1+i. Steps
    repeat after a rewind: match only the latest answer. RUNNING = went to the background: call over.
  - The end of an answer is the time of the file while it is the newest row, else unknown.
  - context = input_tokens + cache_read_tokens of the last answer, null after a `CHECKPOINT`.
  - Tool arguments are JSON inside strings. Texts from `<truncated N bytes>` on are dropped.
- Subagents: `brain/<id>/.system_generated/subagents/<child>.json` {subagentDescriptor:{role,typeName}}.
  One that was still not_fully_idle when its process was killed is stopped, not done.
  Helpers of a workflow: `tasks/task-<step>.log` lines `- [agent:type] label: done|error (<id>)`, written
  when they end; before that a helper is shown only if its process runs exactly one workflow.
- startedAt is the start of the conversation, not of the process. prs is always empty.

## Reading
Per file keep (st_dev, st_ino, offset). Read only appended bytes; hold back an unterminated last line;
skip and count corrupt lines; restart that file from 0 when the inode changes or the size shrinks.
Open only regular files: a pipe would hang the collector.
First scan: transcripts of live sessions plus files modified in the last 24 h. Live transcripts reach
hundreds of MB, so stream, never load a whole file. Keep only bounded state in memory.

## Snapshot (times are epoch milliseconds, unknown values are null)
    {v:1, generatedAt, claudeVersions:[str], versions:{<program>:[str]},
     machine:{cpuPct, cores, load:[1m,5m,15m], mem:{total,used,available}, swap:{total,used},
              disk:[{path,total,used}]},
     sessions:[{id,program:"claude|codex|agy",pid,name,kind,
                status:"working|waiting|idle|ended",statusDetail,statusSince,
                model,cwd,contextTokens,outputTokens60m,tool:{name,summary,startedAt}|null,
                lastPrompt,lastReply,prs:[{repo,number,url}],cpuPct,memBytes,startedAt,
                lastActivityAt,version}],
     subagents:[{id,sessionId,name,type,status:"running|done|stopped|unknown",startedAt,
                 lastActivityAt,workflow}],
     messages:[{id,at,from,to,fromName,toName,text}],
     activity:{<sessionId>:{bars:[[start,end]],tools:[{name,start,end}],
                            agents:[[start,end]]}},
     warnings:[str]}
- program: the page takes a session without it as `claude`. versions: only programs with a known one.
  claudeVersions is the same as versions.claude, for older pages.
- sessions: running ones, plus `ended` ones active in the last 24 h (pid, cpuPct, memBytes, tool null).
- What a program does not tell is null, also in a running session. outputTokens60m is null for Codex
  versions that do not record it (before about 0.151).
- lastActivityAt: the newest row of the main transcript or of a subagent.
- cpuPct: percent of ONE core over the interval, summed over the process and its descendants, null on
  the first sample. machine.cpuPct is 0-100 of all cores. memBytes: RSS summed over the same tree
  (shared pages counted more than once).
- subagents: running ones, plus those finished in the last 60 min, of non-ended sessions.
  The same id can appear under two sessions: key by sessionId + id.
- messages: between Claude Code sessions only, last 24 h, by time. from/to are session ids or null when
  unresolvable.
- activity: last 24 h. bar = one turn, from its prompt to its end; an unfinished turn ends now if
  the session is working, else at its last row. tools: calls of 30 s or longer.
  A finished turn or tool that a forked transcript copied belongs to the original only.
  agents: when at least one subagent worked, merged. In Codex these are its turns. Else a pause of over
  15 min splits a subagent's time; a running one counts up to now unless it has been silent for longer
  than that.
- lastPrompt/lastReply: 600 chars; tool.summary: 160; message text: 1000; ellipsis when cut.
- Bars and tools that began before the window keep their true start: the page must clip them.

## Events (GET /api/events, server-sent events, one JSON object per event)
- `snapshot`: the snapshot above; when it changed, and after a problem ended.
- `problem` {message}: collecting fails; the last snapshot stays valid but old.
- `notices`: the same object as GET /api/notices; on connect and within about a second of a change.
  Independent of the collector.
- `heartbeat` {at, collectedAt}: every 5 s, also while the collector hangs.

## Notices
Stored in `notices.json` in the state folder, written by `notices.py` (agents) and the page (user).

    GET /api/notices -> {v:1, notices:[notice], problem:str|null}
    notice: {key, kind:"todo|read", title, body, priority:"high|normal|low", links:[https url],
             source, createdAt, updatedAt, count, status:"open|done", doneAt|null, snoozedUntil|null}
    POST /api/notices/action {key, action:"done|reopen|snooze|unsnooze|undo", until?, undoToken?}
      -> 200 {notice, undoToken:str|null}   or an error status with {error:str}
- `problem`: the file is unusable (then notices is empty), or a damaged one was put aside. For the user.
- Snoozed means open and snoozedUntil > now. The value stays when that time has passed.
- updatedAt changes only when a post changed the content (kind, title, body, priority, links).
  Identical posts raise count only; user actions change neither.
- A post reopens a done notice only if the content changed. It wakes a snoozed one only if the
  priority rises to high.
- undoToken is null when the action changed nothing. Any later post or action on the notice ends it.
- Errors: 400 bad request, 404 unknown key, 409 not possible (undo too late, snoozing a done notice),
  411/413/415 body rules, 503 locked, full or no access. Bodies up to 16 KB, `application/json` only.
- Every change happens under a lock on `notices.lock` and replaces the whole file, so reading needs
  no lock. Damaged files are kept as `notices.damaged-<time>.json` by the next change.
- Limits: title 200, body 4000, source 100 characters, 5 links, 1000 notices. Done notices go after
  30 days, or earlier (oldest first) when room is needed.
