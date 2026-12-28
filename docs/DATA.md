# Data contract

Checked against Claude Code 2.1.358 on Linux. The format is undocumented and may change.

## Hard rules
- Python 3 standard library only. Never write under `~/.claude`; never signal or control a session.
- Never open `~/.claude/.credentials.json`, `sessions/*.key` or `daemon/*`.
- All text leaving the collector passes through `mask.mask()` BEFORE it is truncated.
- The Claude folder is a constructor argument, so tests run on synthetic folders.

## Sources (under ~/.claude)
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

## Reading
Per file keep (st_dev, st_ino, offset). Read only appended bytes; hold back an unterminated last line;
skip and count corrupt lines; restart that file from 0 when the inode changes or the size shrinks.
First scan: transcripts of live sessions plus files modified in the last 24 h. Live transcripts reach
hundreds of MB, so stream, never load a whole file. Keep only bounded state in memory.

## Snapshot (times are epoch milliseconds, unknown values are null)
    {v:1, generatedAt, claudeVersions:[str],
     machine:{cpuPct, cores, load:[1m,5m,15m], mem:{total,used,available}, swap:{total,used},
              disk:[{path,total,used}]},
     sessions:[{id,pid,name,kind,status:"working|waiting|idle|ended",statusDetail,statusSince,
                model,cwd,contextTokens,outputTokens60m,tool:{name,summary,startedAt}|null,
                lastPrompt,lastReply,prs:[{repo,number,url}],cpuPct,memBytes,startedAt,
                lastActivityAt,version}],
     subagents:[{id,sessionId,name,type,status:"running|done|stopped|unknown",startedAt,
                 lastActivityAt,workflow}],
     messages:[{id,at,from,to,fromName,toName,text}],
     activity:{<sessionId>:{bars:[[start,end]],tools:[{name,start,end}],
                            agents:[[start,end]]}},
     warnings:[str]}
- sessions: running ones, plus `ended` ones active in the last 24 h (pid, cpuPct, memBytes, tool null).
- lastActivityAt: the newest row of the main transcript or of a subagent.
- cpuPct: percent of ONE core over the interval, summed over the process and its descendants, null on
  the first sample. machine.cpuPct is 0-100 of all cores. memBytes: RSS summed over the same tree
  (shared pages counted more than once).
- subagents: running ones, plus those finished in the last 60 min, of non-ended sessions.
  The same id can appear under two sessions: key by sessionId + id.
- messages: last 24 h, by time. from/to are session ids or null when unresolvable.
- activity: last 24 h. bar = one turn, from its prompt to turn_duration; an unfinished turn ends now if
  the session is working, else at its last row. tools: calls of 30 s or longer.
  A finished turn or tool that a forked transcript copied belongs to the original only.
  agents: when at least one subagent worked, merged. A pause of over 15 min splits a subagent's time; a
  running one counts up to now unless it has been silent for longer than that.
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
