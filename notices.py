#!/usr/bin/env python3
"""Post notices for the user: things only they can do, or that they should read themselves."""

import argparse
import json
import sys
from datetime import datetime

if sys.version_info < (3, 11):
    sys.exit("notices.py needs Python 3.11 or newer.")

from arrakeen_app import notices
from arrakeen_app.state import StateError

EXIT = {"refused": 2, "conflict": 2, "unknown": 3, "unavailable": 4}
HELP = f"""\
The user sees notices in the Arrakeen page. Nothing pops up there: a dot shows that there is
something new. The server does not have to run.

examples:
  notices.py add --kind todo --title "Approve the invoice for the test server" \\
      --body "It is due on Friday. The session is finished and waits for nothing else." \\
      --key invoice-test-server --priority high --link https://example.com/invoices
  some-command | notices.py add --kind read --title "Read the load test result" --body-file -
  notices.py done invoice-test-server

Posting with the same key updates the notice, it never makes a second one. A post is always the
complete notice: whatever you leave out becomes empty or the default. A notice the user has closed
opens again only if its content changed. Without --key the key comes from the kind and the title.

limits: title {notices.MAX_TITLE} characters, body {notices.MAX_BODY}, {notices.MAX_LINKS} https links. Likely secrets are masked.
exit codes: 0 good, 2 wrong usage or refused content, 3 no notice with this key,
4 not possible now (locked, full, damaged file, no access). Errors are one line on stderr.
"""


class Parser(argparse.ArgumentParser):
    def error(self, message):
        fail(2, f"{' '.join(message.split())} (see {self.prog} --help)")


def fail(code, message):
    print(f"error: {message}", file=sys.stderr)
    sys.exit(code)


def warn(text):
    print(f"warning: {text}", file=sys.stderr)


def read_body(name):
    limit = notices.MAX_BODY * 4  # bytes: a character has at most 4
    try:
        if name == "-":
            raw = sys.stdin.buffer.read(limit + 1)
        else:
            with open(name, "rb") as f:
                raw = f.read(limit + 1)
        if len(raw) > limit:
            fail(2, f"the body is too long, at most {notices.MAX_BODY} characters are allowed")
        return raw.decode()
    except OSError as error:
        fail(2, f"cannot read the body file: {error.strerror}")
    except UnicodeDecodeError:
        fail(2, "the body file is not UTF-8 text")


def cmd_add(store, args):
    body = args.body if args.body_file is None else read_body(args.body_file)
    notice = store.post(args.kind, args.title, body, args.key, args.priority, args.link,
                        args.source)
    print(notice["key"])
    if notice["status"] == "done":
        print("note: the user has already closed this notice, and it stays closed because its "
              "content is the same", file=sys.stderr)


def cmd_done(store, args):
    store.act(args.key, "done")
    print(args.key)


def cmd_list(store, args):
    shown = [n for n in store.read() if args.all or n["status"] == "open"]
    shown.sort(key=lambda n: (n["status"] == "done", notices.PRIORITIES.index(n["priority"]),
                              -n["updatedAt"]))
    problem = store.kept_aside()
    if problem:
        warn(problem)
    if args.json:
        json.dump({"v": 1, "notices": shown, "problem": problem}, sys.stdout,
                  ensure_ascii=False, indent=2)
        print()
        return
    for n in shown:
        state = n["status"]
        if state == "open" and (n["snoozedUntil"] or 0) > notices.now_ms():
            state = f"snoozed until {datetime.fromtimestamp(n['snoozedUntil'] / 1000):%F %H:%M}"
        print(f"{n['key']}  [{n['kind']}, {n['priority']}, {state}]  {n['title']}")


def main():
    parser = Parser(description=__doc__, epilog=HELP, allow_abbrev=False,
                    formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)

    add = commands.add_parser("add", allow_abbrev=False,
                              help="post a notice or update it; prints its key")
    add.add_argument("--kind", required=True, choices=notices.KINDS,
                     help="todo: the user must do it; read: the user should read it")
    add.add_argument("--title", required=True, help="one line that makes sense on its own")
    body = add.add_mutually_exclusive_group()
    body.add_argument("--body", default="", help="plain text, line breaks are kept")
    body.add_argument("--body-file", metavar="FILE", help="read the body from a file, - for stdin")
    add.add_argument("--key", help="stable name of the matter, such as deploy-orders-api; "
                                   "the same key means the same notice")
    add.add_argument("--priority", choices=notices.PRIORITIES, default="normal")
    add.add_argument("--link", action="append", default=[], metavar="URL",
                     help=f"https only, up to {notices.MAX_LINKS} times")
    add.add_argument("--source", default="", help="who posts: a session or project name")
    add.set_defaults(run=cmd_add)

    done = commands.add_parser("done", allow_abbrev=False, help="close a notice that is resolved")
    done.add_argument("key", metavar="KEY")
    done.set_defaults(run=cmd_done)

    show = commands.add_parser("list", allow_abbrev=False, help="show the open notices")
    show.add_argument("--all", action="store_true", help="also those that are done")
    show.add_argument("--json", action="store_true", help="all fields; times are epoch ms")
    show.set_defaults(run=cmd_list)

    args = parser.parse_args()
    try:
        args.run(notices.Store(notices.default_folder(), report=warn), args)
    except notices.NoticeError as error:
        fail(EXIT[error.reason], str(error))
    except StateError as error:
        fail(4, str(error))


if __name__ == "__main__":
    main()
