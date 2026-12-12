#!/usr/bin/env python3
"""Entry point: python3 -I run.py <subcommand> ...

-I drops the script directory from sys.path, so the parent directory (the one
that contains the `inspector` package) is inserted explicitly.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from inspector import cli  # noqa: E402

if __name__ == "__main__":
    sys.exit(cli.main(sys.argv[1:]))
