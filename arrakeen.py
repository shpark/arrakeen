#!/usr/bin/env python3
"""Arrakeen: a read-only view of the Claude Code sessions on this machine."""

import argparse
import errno
import json
import os
import sys
import time

if sys.version_info < (3, 11):
    sys.exit("Arrakeen needs Python 3.11 or newer.")

from arrakeen_app import state
from arrakeen_app.collector import Collector
from arrakeen_app.server import Hub, Server


def cmd_snapshot(args):
    collector = Collector(args.claude_dir)
    collector.refresh()
    time.sleep(0.3)  # CPU rates need two samples
    collector.refresh()
    json.dump(collector.snapshot(), sys.stdout, ensure_ascii=False, indent=2)
    print()


def cmd_serve(args):
    folder = state.state_dir(args.claude_dir)
    token = state.load_token(folder)
    port_file = state.PortFile(folder)
    hub = Hub(Collector(args.claude_dir))
    try:
        server = Server(args.port, token, hub)
    except OSError as error:
        if error.errno == errno.EADDRINUSE:
            sys.exit(f"Port {args.port} is already in use. Choose another one: serve --port N")
        sys.exit(f"Cannot listen on port {args.port}: {error.strerror}")
    port_file.write(server.port)
    hub.start()
    print(f"Arrakeen is running on 127.0.0.1:{server.port}. Stop it with Ctrl+C.\n"
          "For the address to open, run: python3 arrakeen.py url", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print()
    finally:
        hub.close()
        server.server_close()
        port_file.close()


def cmd_url(args):
    folder = state.state_dir(args.claude_dir)
    port = state.running_port(folder)
    if port is None:  # without it another program could sit on the port and get the token
        sys.exit("The server is not running. Start it with: python3 arrakeen.py serve")
    print(f"http://127.0.0.1:{port}/#token={state.load_token(folder)}")


def port_number(text):
    port = int(text)
    if not 0 <= port <= 65535:
        raise ValueError
    return port


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--claude-dir", help="default: $CLAUDE_CONFIG_DIR or ~/.claude",
                        default=os.environ.get("CLAUDE_CONFIG_DIR")
                        or os.path.expanduser("~/.claude"))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("snapshot", help="print the data once as JSON").set_defaults(
        run=cmd_snapshot)
    serve = commands.add_parser("serve", help="run the dashboard on 127.0.0.1")
    serve.add_argument("--port", type=port_number, default=state.DEFAULT_PORT,
                       help="default: %(default)s; 0 picks a free one")
    serve.set_defaults(run=cmd_serve)
    commands.add_parser("url", help="print the address to open, with the access token"
                        ).set_defaults(run=cmd_url)
    args = parser.parse_args()
    try:
        args.run(args)
    except state.StateError as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()
