---
name: arrakeen-attach
argument-hint: "[hostname]"
description: Open the page of Arrakeen, the local dashboard of the Claude Code, Codex and agy sessions on this machine, in the user's browser; with a hostname, that of another computer over SSH, for example in the tailnet. Use when the user wants to see, open or attach to Arrakeen or their session dashboard, or says that its page is empty or has no access key.
---

# Open the Arrakeen page

## Without a hostname: this computer

1. Run `python3 "/path/to/arrakeen/arrakeen.py" open`. It opens a new browser tab that has access, and waits until
   the browser has asked for the page.
2. If it says that the server is not running, start it:
   `tmux new-session -d -s arrakeen-server 'python3 "/path/to/arrakeen/arrakeen.py" serve'`, then run `open` again.
3. Tell the user where the tab is. The output names the program that opened it: `xdg-open` and `open` use the screen of
   this computer. Any other name comes from `$BROWSER`, which some remote terminals set so that pages open on the
   device where the user sits.

## With a hostname: another computer

Run `python3 "/path/to/arrakeen/arrakeen.py" open HOSTNAME`. It uses the user's own SSH settings and opens the page of
that computer in the browser of this one. The SSH connection stays, for the page needs it. Tell the user that
`python3 "/path/to/arrakeen/arrakeen.py" open HOSTNAME --end` ends it, and run that only when asked.

If it fails, the message says why. Do not start or stop anything on the other computer, and do not change its ports or
SSH settings, unless the user agrees.

## If the user has to open it

If no browser opened, or the user sits at another device, tell them to run
`python3 "/path/to/arrakeen/arrakeen.py" url` in their own terminal and open the whole address in a new tab. It
contains the access token, so never run `url` yourself without hiding its output. For a phone, see
`/path/to/arrakeen/README.md`.

Access belongs to one tab. A tab opened with only `localhost:8787` says that it has no access key: run `open` again.
