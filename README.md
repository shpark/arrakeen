<h1 align="center"><img src="docs/logo.svg" height="30" alt=""> Arrakeen</h1>

<p align="center">A local, read-only dashboard for Claude Code sessions.</p>

<p align="center"><a href="https://arrakeen-demo.pages.dev"><b>Live demo</b></a></p>

[![The dashboard with invented demo data](docs/screenshot.png)](https://arrakeen-demo.pages.dev)

Arrakeen is unofficial and not affiliated with Anthropic. The name is a nod to the capital in Dune.

## What it shows

- **Sessions**: running ones, and those that ended but were active in the last 24 hours. Each has a status,
  folder, model, running tool, context tokens, output tokens of the last 60 minutes, last prompt and reply,
  pull requests, CPU and memory.
- **Graph**: sessions, their subagents, and the messages between sessions. It floats; drag a session and
  its partners follow. Hold Shift while letting go to pin it.
- **Activity**: turns, work of subagents, and tool calls of 30 seconds or longer, over the last 24 hours.
- **Messages** between sessions in the last 24 hours.
- **Notices** that sessions leave for you, to mark as done or snooze.
- **Machine**: CPU, load, memory and disks.

## Requirements

- Linux with `/proc`.
- Python 3.13 (used in development) or 3.11 (the test suite passes there too). Older versions are refused.
  Nothing to install.
- A modern browser. Tested, headless only: Chrome for Testing 151, Firefox 140 ESR and Playwright's Firefox 153.

## Run it

In this folder:

    python3 arrakeen.py serve       # runs until Ctrl+C; port 8787, or: serve --port N
    python3 arrakeen.py url         # in a second terminal: prints the address to open
    python3 arrakeen.py snapshot    # prints the data once as JSON, without a server

The address contains the access token, so treat it like a password. The page keeps the token for that tab
only; open the address again in a new tab.

- **State folder**: `~/.local/state/arrakeen` (or `$XDG_STATE_HOME/arrakeen`) holds the token, the port and
  the notices. `ARRAKEEN_STATE_DIR` chooses another folder; set it for all commands, `notices.py` included.
- **New token**: stop the server, delete the file `token` in the state folder, start again.
- **Claude folder**: `~/.claude`, or `CLAUDE_CONFIG_DIR`, or `python3 arrakeen.py --claude-dir DIR serve`.

**Demo.** Visit [arrakeen-demo.pages.dev](https://arrakeen-demo.pages.dev), or open `index.html#demo` as a file, or `http://127.0.0.1:8787/#demo`. It shows invented data and makes
no API request.

**From another computer.** Use an SSH tunnel with the *same* port number on both ends:

    ssh -N -L 8787:127.0.0.1:8787 user@host

Then open the address that `url` prints on the remote machine. With different numbers the server answers 403,
because it checks the `Host` header.

**From Claude Code.** The skill in `skills/arrakeen-start` lets a session start Arrakeen and help when the page is
empty, without seeing the token. Install it from this folder, and run this again after moving the folder:

    mkdir -p ~/.claude/skills/arrakeen-start
    sed "s#/path/to/arrakeen#$PWD#" skills/arrakeen-start/SKILL.md > ~/.claude/skills/arrakeen-start/SKILL.md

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

- The server listens on 127.0.0.1 only. It checks `Host` and `Origin`, and every `/api/*` request needs the token.
- The token is in a file only you can read (mode 0600), and never in logs or command arguments. It reaches the page
  after the `#` of the address, which browsers do not send, and the page then removes it from the address bar.
- The page loads nothing from elsewhere and has a content security policy with a new nonce per response.
  Transcript text is shown only as text, and only https links are clickable.
- It never writes to `~/.claude` and cannot control or end sessions. The page can change only notices.
- Likely secrets in texts are replaced with `[masked]` on the server.

It does **not** protect against:

- **Other programs running as your user.** They can read the token, and the transcripts themselves.
- **The token staying in the browser.** It leaves the address bar, but Chrome and Firefox both kept the full address
  in their history database. A new token makes the old address useless.
- **Secrets that the mask misses.** Masking is best effort. Known gaps: commands written as JSON argument lists,
  some commands nested in another command, numeric `PASS=` values of up to 5 digits, some random strings, and most
  secrets in ordinary prose. Check screenshots and `snapshot` output before you share them.

## Limitations

- **Undocumented format.** Claude Code's files can change at any time. Checked with version 2.1.358 only.
- **Status** comes from the session's own file in `~/.claude/sessions`:

  | Shown | Meaning |
  | --- | --- |
  | Working | the file says `busy` |
  | Waiting for input | `waiting`, or `shell` while the session's background job is blocked |
  | Idle | `idle`, or `shell` otherwise: the turn is over, a background command still runs. Unknown values also count as idle, with a warning |
  | Ended | the process is gone; the transcript was active in the last 24 hours |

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

[docs/DATA.md](docs/DATA.md) describes the data, its sources and the API. License: [MIT](LICENSE).
