#!/usr/bin/env python3
"""Command entry point for RQ1 experiments."""

import importlib
import sys


COMMANDS = {
    "setup": "runtime_setup",
    "campaign": "baselines.campaign",
    "coverage": "baselines.coverage",
    "report": "report",
    "reproduce": "reproduce",
    "lantern": "lantern.campaign",
    "lantern-coverage": "lantern.coverage",
}


def main():
    if len(sys.argv) < 2 or sys.argv[1] in {"-h", "--help"}:
        print("Usage: python rq1.py COMMAND [OPTIONS]\nCommands: " + ", ".join(COMMANDS))
        return 0
    command = sys.argv.pop(1)
    if command not in COMMANDS:
        raise SystemExit("Unknown command: " + command)
    return importlib.import_module(COMMANDS[command]).main()


if __name__ == "__main__":
    raise SystemExit(main())
