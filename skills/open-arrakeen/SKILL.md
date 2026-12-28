---
name: open-arrakeen
description: Start, open, check or stop Arrakeen, the local dashboard of the Claude Code sessions on this machine. Use when the user asks to serve, start, open or stop Arrakeen or their session dashboard, or says that its page is empty, shows no data, has no access or does not load.
---

# Open Arrakeen

The address of the page contains an access token. It works like a password for everything the page
shows, so do not run `url` with its output visible, read the `token` file, or put the token in a
message, a command argument or a log. The user runs `url` themselves.

## Start

1. Check whether it runs already. This prints no token:

        python3 "/path/to/arrakeen/arrakeen.py" url >/dev/null && echo running

2. If it does not, start it in tmux, so that it outlives this session:

        tmux new-session -d -s arrakeen 'python3 "/path/to/arrakeen/arrakeen.py" serve'

   Without tmux, run `serve` as a background task and say that it may stop with this session.
   If the port is in use, add `--port N` after `serve`. Do not stop the program that has the port.
3. Repeat step 1 until it prints `running`, for about 10 seconds. If it does not, run `serve`
   directly to see the error.
4. Tell the user to run this in a separate terminal and open the whole address, `#token=...` included:

        python3 "/path/to/arrakeen/arrakeen.py" url

   With `!` in the prompt it works too, but then the token is saved in this session's transcript.

If their browser is on another computer, they first need a tunnel with the same port on both ends:
`ssh -N -L 8787:127.0.0.1:8787 user@host`

## The page shows nothing

Ask what the page says, or go by what they told you:

| The page | Reason and remedy |
| --- | --- |
| "No access", "This page has no access key" | Opened without the token, often in a new tab: each tab needs the full address from `url` |
| "Access refused" | The token has changed: open the address from `url` again |
| "Disconnected" | The server stopped or the tunnel is down: check with step 1 |
| "Connected, no new data" | The server cannot read the sessions: look at its output with `tmux capture-pane -p -t arrakeen` |
| The browser cannot connect | The server does not run, or the browser is on another computer without a tunnel |
| Error 403 | The tunnel has different port numbers on its ends |

## Stop

Only when the user asks. If it runs in tmux: `tmux send-keys -t arrakeen C-c`. If another session or
terminal started it, tell the user where it runs instead of ending it.
