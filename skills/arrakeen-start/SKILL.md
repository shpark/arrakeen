---
name: arrakeen-start
description: Start or stop the server of Arrakeen, the local dashboard of the Claude Code, Codex and agy sessions on this machine. Use when the user asks to start, restart or stop Arrakeen. To open its page in the browser, use arrakeen-attach.
---

# Start Arrakeen

1. Check whether it runs: `python3 "/path/to/arrakeen/arrakeen.py" url >/dev/null && echo running`
2. If not, start it: `tmux new-session -d -s arrakeen-server 'python3 "/path/to/arrakeen/arrakeen.py" serve'`,
   then check again.
3. Tell the user that it runs, and that `/arrakeen-attach` opens the page in the browser. The address that `url`
   prints contains the access token, so never print it yourself.

For anything else, see
`/path/to/arrakeen/README.md`. Stop it only when asked: `tmux send-keys -t =arrakeen-server: C-c`.
