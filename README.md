<h1 align="center"><img src="docs/logo.svg" height="30" alt=""> Arrakeen</h1>

<p align="center">A local, read-only dashboard for Claude Code, Codex and Antigravity (agy) sessions.</p>

<p align="center"><a href="https://arrakeen-demo.pages.dev"><b>Live demo</b></a></p>

[![The dashboard with invented demo data](docs/screenshot.png)](https://arrakeen-demo.pages.dev)

Arrakeen is unofficial and not affiliated with Anthropic, OpenAI or Google. The name is a nod to the capital in Dune.

## What it shows

- **Sessions** of Claude Code, Codex CLI and Antigravity CLI (agy) together: running ones, and those that ended
  but were active in the last 24 hours. Each has a status, folder, model, running tool, context tokens, output
  tokens of the last 60 minutes, last prompt and reply, pull requests, CPU and memory. What a program does not
  tell is shown as "–".
- **Programs**: a mark on every session says which program it runs in. With more than one, buttons show only some
  of them, on the whole page.
- **Graph**: sessions, their subagents, and the messages between sessions. It floats; drag a session and
  its partners follow. Hold Shift while letting go to pin it.
- **Activity**: turns, work of subagents, and tool calls of 30 seconds or longer, over the last 24 hours.
- **Messages** between sessions in the last 24 hours. Only Claude Code sessions send them.
- **Notices** that sessions leave for you, to mark as done or snooze.
- **Machine**: CPU, load, memory and disks.

## Requirements

- Linux with `/proc`.
- At least one of Claude Code, Codex CLI 0.147 or newer, and Antigravity CLI (agy).
- Python 3.13 (used in development) or 3.11 (the test suite passes there too). Older versions are refused.
  Nothing to install.
- A modern browser. Tested, headless only: Chrome for Testing 151, Firefox 140 ESR and Playwright's Firefox 153.

## Run it

In this folder:

    python3 arrakeen.py serve       # runs until Ctrl+C; port 8787, or: serve --port N
    python3 arrakeen.py open        # in a second terminal: opens the page in the browser
    python3 arrakeen.py url         # or prints the address, to open it yourself
    python3 arrakeen.py snapshot    # prints the data once as JSON, without a server

The address contains the access token, so treat it like a password. The page keeps the token for that tab
only: for a new tab, run `open` again. `open` uses `$BROWSER` if it is set, then the default browser.

- **State folder**: `~/.local/state/arrakeen` (or `$XDG_STATE_HOME/arrakeen`) holds the token, the port and
  the notices. `ARRAKEEN_STATE_DIR` chooses another folder; set it for all commands, `notices.py` included.
- **New token**: stop the server, delete the file `token` in the state folder, start again.
- **Folders of the programs**: a program without its folder is left out. The options go before the command:
  `python3 arrakeen.py --codex-dir DIR serve`.

  | Program | Folder | Variable | Option |
  | --- | --- | --- | --- |
  | Claude Code | `~/.claude` | `CLAUDE_CONFIG_DIR` | `--claude-dir` |
  | Codex | `~/.codex` | `CODEX_HOME` | `--codex-dir` |
  | agy | `~/.gemini/antigravity-cli` | | `--agy-dir` |

**Demo.** Visit [arrakeen-demo.pages.dev](https://arrakeen-demo.pages.dev), or open `index.html#demo` as a file, or `http://127.0.0.1:8787/#demo`. It shows invented data and makes
no API request.

**From another computer.** Arrakeen has to run on `desk`, and this folder has to be on the computer where you sit.
There, with any name that `ssh` knows, such as one of your Tailscale network:

    python3 arrakeen.py open desk          # opens the page of desk in the browser here
    python3 arrakeen.py open desk --end    # ends the connection, which stays until then

It carries the port over SSH, with the *same* number on both ends. If that port is taken here, for example by an
Arrakeen of this computer, start the other one with `serve --port N`. By hand, or without this folder:

    ssh -N -L 8787:127.0.0.1:8787 user@desk

Then open the address that `url` prints on `desk`. With different numbers the server answers 403, because it checks
the `Host` header.

**From your phone.** With [Tailscale](https://tailscale.com) on both devices, let it pass the page on inside your own
network. Arrakeen itself still listens on 127.0.0.1 only. `desk` stands for the Tailscale name of the computer:

    sudo tailscale serve --bg --http=8787 127.0.0.1:8787
    python3 arrakeen.py serve --allow-host desk:8787
    python3 arrakeen.py url --host desk:8787 | qrencode -t ansiutf8

Scan the code with the phone. It contains the token, so show it to nobody. `sudo tailscale serve --http=8787 off` ends it.

If you trust every device and program that can reach the server, `serve --no-token` leaves the token out. Then
`http://desk:8787` is the whole address.

**From Claude Code.** Two skills let a session help without seeing the token: `/arrakeen-start` starts the server, and
`/arrakeen-attach` opens the page in your browser, `/arrakeen-attach desk` that of another computer. Install them from this folder, and run this again after moving it:

    for skill in arrakeen-start arrakeen-attach; do
      mkdir -p ~/.claude/skills/$skill
      sed "s#/path/to/arrakeen#$PWD#" skills/$skill/SKILL.md > ~/.claude/skills/$skill/SKILL.md
    done

## Shortcuts

| Key | Action |
| --- | --- |
| `/` | Search |
| `j`, `k` | Next, previous session (or notice, with the focus in the notices) |
| `Enter` | Show details of the session |
| `Escape` | Close the notices, then clear the search, then the selection |
| `n` | Open or close the notices |
| `Space` | Pause or resume motion |
| `?` | Help, which also covers the mouse, the timeline keys and resizing panels |

## Theme

The colors are [Catppuccin](https://catppuccin.com). **Settings** offers Latte, Frappé, Macchiato and Mocha. The default,
Auto, follows your system: Latte when it is light, Mocha when it is dark.

The fonts are Funnel Display, Funnel Sans and Geist Mono, with Pretendard for Korean. They are in `fonts`, under the SIL
Open Font License, and Arrakeen serves them itself. Korean in code uses Sarasa Term K if it is installed.

## Notices

A session, or you, can post something that needs your attention. The server does not have to run.

    python3 notices.py add --kind todo --title "Renew the test certificate" --key test-cert
    python3 notices.py list
    python3 notices.py done test-cert

`python3 notices.py --help` explains the rest. The skill in `skills/arrakeen-notify` tells sessions when and how to
post. Arrakeen never writes to `~/.claude`, so you install it yourself, from this folder:

    mkdir -p ~/.claude/skills/arrakeen-notify
    sed "s#/path/to/arrakeen#$PWD#" skills/arrakeen-notify/SKILL.md > ~/.claude/skills/arrakeen-notify/SKILL.md

Run it again after moving the folder.

## Security

[docs/ACCESS.md](docs/ACCESS.md) explains the token and who can open the page.

- The server listens on 127.0.0.1 only. It checks `Host` and `Origin`, and every `/api/*` request needs the token,
  unless you start it with `--no-token`.
- The token is in a file only you can read (mode 0600), and never in logs or command arguments. It reaches the page
  after the `#` of the address, which browsers do not send, and the page then removes it from the address bar.
  `open` gives the browser a link that works once and for a minute, and the server answers it with that address.
- The page loads nothing from elsewhere and has a content security policy with a new nonce per response.
  Transcript text is shown only as text, and only https links are clickable.
- It never writes to the folders of the three programs, never opens their credential files, and cannot control or
  end sessions. The page can change only notices.
- Likely secrets in texts are replaced with `[masked]` on the server.

It does **not** protect against:

- **Other programs running as your user.** They can read the token, and the transcripts themselves.
- **The token staying in the browser.** It leaves the address bar, but Chrome and Firefox both kept the full address
  in their history database. A new token makes the old address useless.
- **Secrets that the mask misses.** Masking is best effort. Known gaps: commands written as JSON argument lists,
  some commands nested in another command, numeric `PASS=` values of up to 5 digits, some random strings, and most
  secrets in ordinary prose. Check screenshots and `snapshot` output before you share them.

## Limitations

- **Undocumented formats.** The files of all three programs can change at any time. Checked only with Claude Code
  2.1.358, Codex 0.180.0 and agy 1.6.4.
- **Status** comes from each program's own files:

  | Shown | Claude Code | Codex | agy |
  | --- | --- | --- | --- |
  | Working | the session's file says `busy` | a turn is open | its table says that it runs |
  | Waiting for input | `waiting`, or `shell` while its background job is blocked | a question or a permission request to you is open | the table says so, also for a subagent |
  | Idle | `idle`, or `shell` otherwise: a background command still runs | no turn is open | the table says so, also with work in the background |
  | Ended | the process is gone | no process has the session open | no process shows it or works on it |

  Unknown values of Claude Code and agy count as idle, with a warning.
- **Codex**: a command that waits for your approval looks like a running one, because no file tells the difference.
  If the command needs your approval, the page says "may be waiting for approval" until it ends. Sessions of its background server have no process id, CPU and
  memory, and stay idle for about a minute after their terminal closes.
- **agy**: a new session appears with its first prompt. Sessions of its daemon have no process id, CPU and memory,
  and ended ones no version. An older turn ends where its last reply began, so its bar is a little short.
- **No context percentage**, only the number of tokens.
- **Replies appear per finished block**, not word by word.
- **CPU and memory** cover the session's process and its descendants. Subagents are therefore counted with their
  parent, and servers that detached themselves are not counted. Memory is RSS, so shared pages count more than once.
- **Tabs**: about 6 live tabs per browser, because browsers limit connections to one server.
- **Many sessions** on a small screen: the graph hides some names.

## Tests

    python3 -m unittest discover -s tests -t .    # about 30 seconds
    node --test tests/*.test.mjs                  # Node 22 was used

They run on synthetic data. The browser checks were made by hand-written scripts that are not in this repository.

Not verified: a visible browser window, a real mouse or trackpad, touch, screen readers, Safari, Python 3.12, an
actual SSH tunnel (only the `Host` check), runs longer than about three minutes, and transcripts of forked sessions. The full
Firefox check came before the latest changes to the page; after them, only loading and connecting were tested there.

## Planned, not built

- A ping button.
- A plugin for the external timeline.

## More

[docs/DATA.md](docs/DATA.md) describes the data, its sources and the API. License: [MIT](LICENSE). The logos of Claude,
Codex and Antigravity belong to their owners; they only show which program a session runs in.
