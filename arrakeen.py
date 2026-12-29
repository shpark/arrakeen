#!/usr/bin/env python3
"""Arrakeen: a read-only view of the Claude Code, Codex and Antigravity sessions on this machine."""

import argparse
import errno
import json
import os
import re
import sys
import time

if sys.version_info < (3, 11):
    sys.exit("Arrakeen needs Python 3.11 or newer.")

from arrakeen_app import opener, state
from arrakeen_app.collector import Collector
from arrakeen_app.server import Hub, Server


def new_collector(args):
    return Collector(args.claude_dir, codex_dir=args.codex_dir, agy_dir=args.agy_dir)


def state_folder(args):
    return state.state_dir(args.claude_dir, others=(args.codex_dir, args.agy_dir))


def cmd_snapshot(args):
    collector = new_collector(args)
    collector.refresh()
    time.sleep(0.3)  # CPU rates need two samples
    collector.refresh()
    json.dump(collector.snapshot(), sys.stdout, ensure_ascii=False, indent=2)
    print()


def cmd_serve(args):
    folder = state_folder(args)
    token = state.load_token(folder)
    port_file = state.PortFile(folder)
    hub = Hub(new_collector(args))
    try:
        server = Server(args.port, None if args.no_token else token, hub, allow_hosts=args.allow_host,
                        folder=folder)
    except OSError as error:
        if error.errno == errno.EADDRINUSE:
            sys.exit(f"Port {args.port} is already in use. Choose another one: serve --port N")
        sys.exit(f"Cannot listen on port {args.port}: {error.strerror}")
    port_file.write(server.port)
    hub.start()
    print(f"Arrakeen is running on 127.0.0.1:{server.port}. Stop it with Ctrl+C.\n"
          + ("Everyone who can reach it can read it: it asks for no token." if args.no_token
             else "To open the page, run: python3 arrakeen.py open"), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print()
    finally:
        hub.close()
        server.server_close()
        port_file.close()


def cmd_open(args):
    folder = state_folder(args)
    if args.end:
        if not args.host:
            sys.exit("Say which connection to end: open HOST --end")
        ended = opener.Connection(folder, args.host).end()
        print(f"The connection to {args.host} has ended." if ended else f"There is no connection to {args.host}.")
    elif args.host:
        command = opener.open_remote(folder, args.host, args.wait)
        print(f"The page of {args.host} is open in the browser that {command} uses.\nThe connection stays. "
              f"To end it: python3 arrakeen.py open {args.host} --end")
    else:
        print(f"The page is open in the browser that {opener.open_local(folder, args.wait)} uses.")


def cmd_url(args):
    folder = state_folder(args)
    port = state.running_port(folder)
    if port is None:  # without it another program could sit on the port and get the token
        sys.exit("The server is not running. Start it with: python3 arrakeen.py serve")
    print(f"http://{args.host or f'127.0.0.1:{port}'}/#token={state.load_token(folder)}")


def port_number(text):
    port = int(text)
    if not 0 <= port <= 65535:
        raise ValueError
    return port


def host_name(text):
    if not re.fullmatch(r"[a-z0-9.-]+(:[0-9]{1,5})?", text.lower()):
        raise ValueError
    return text.lower()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--claude-dir", help="default: $CLAUDE_CONFIG_DIR or ~/.claude",
                        default=os.environ.get("CLAUDE_CONFIG_DIR")
                        or os.path.expanduser("~/.claude"))
    parser.add_argument("--codex-dir", help="default: $CODEX_HOME or ~/.codex",
                        default=os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex"))
    parser.add_argument("--agy-dir", help="default: ~/.gemini/antigravity-cli",
                        default=os.path.expanduser("~/.gemini/antigravity-cli"))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("snapshot", help="print the data once as JSON").set_defaults(
        run=cmd_snapshot)
    serve = commands.add_parser("serve", help="run the dashboard on 127.0.0.1")
    serve.add_argument("--port", type=port_number, default=state.DEFAULT_PORT,
                       help="default: %(default)s; 0 picks a free one")
    serve.add_argument("--allow-host", type=host_name, action="append", default=[],
                       metavar="NAME:PORT",
                       help="also answer to this name, for a proxy such as tailscale serve")
    serve.add_argument("--no-token", action="store_true",
                       help="ask for no token: everyone who can reach the server can read it")
    serve.set_defaults(run=cmd_serve)
    show = commands.add_parser("open", help="open the page in the browser of this computer")
    show.add_argument("host", nargs="?", type=opener.host_name, metavar="HOST",
                      help="show the Arrakeen of this other computer, over SSH")
    show.add_argument("--end", action="store_true", help="end the connection to HOST")
    show.add_argument("--wait", type=float, default=20, metavar="SECONDS",
                      help="for the browser to ask for the page; default: %(default)s")
    show.set_defaults(run=cmd_open)
    url = commands.add_parser("url", help="print the address to open, with the access token")
    url.add_argument("--host", type=host_name, metavar="NAME:PORT",
                     help="for another device: the name given to serve --allow-host")
    url.set_defaults(run=cmd_url)
    args = parser.parse_args()
    try:
        args.run(args)
    except state.StateError as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()
