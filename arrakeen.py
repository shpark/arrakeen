#!/usr/bin/env python3
"""Arrakeen: a read-only view of the Claude Code sessions on this machine."""

import argparse
import json
import os
import sys
import time

from arrakeen_app.collector import Collector


def cmd_snapshot(args):
    collector = Collector(args.claude_dir)
    collector.refresh()
    time.sleep(0.3)  # CPU rates need two samples
    collector.refresh()
    json.dump(collector.snapshot(), sys.stdout, ensure_ascii=False, indent=2)
    print()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--claude-dir", help="default: $CLAUDE_CONFIG_DIR or ~/.claude",
                        default=os.environ.get("CLAUDE_CONFIG_DIR")
                        or os.path.expanduser("~/.claude"))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("snapshot", help="print the data once as JSON").set_defaults(
        run=cmd_snapshot)
    args = parser.parse_args()
    args.run(args)


if __name__ == "__main__":
    main()
