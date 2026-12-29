---
name: arrakeen-start
description: Start, open or stop Arrakeen, the local dashboard of the Claude Code, Codex and agy sessions on this machine. Use when the user asks for Arrakeen or their session dashboard, or says that its page is empty.
---

# Open Arrakeen

1. Check whether it runs: `python3 "/path/to/arrakeen/arrakeen.py" url >/dev/null && echo running`
2. If not, start it: `tmux new-session -d -s arrakeen-server 'python3 "/path/to/arrakeen/arrakeen.py" serve'`,
   then check again.
3. Tell the user to run `python3 "/path/to/arrakeen/arrakeen.py" url` in their own terminal and open the
   whole address. It contains the access token, so never print it yourself.

An empty page usually means that it was opened without the token. For anything else, see
`/path/to/arrakeen/README.md`. Stop it only when asked: `tmux send-keys -t =arrakeen-server: C-c`.
