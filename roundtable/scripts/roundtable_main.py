#!/usr/bin/env python3
"""Isolated bootstrap entrypoint for source-tree Roundtable wrappers.

Must be invoked with ``python3 -I -B /abs/path/roundtable_main.py ...``.
Because ``-I`` omits CWD, ``PYTHONPATH``, ``PYTHONSTARTUP``, and the script
directory from ``sys.path``, this launcher inserts only its own real directory
so repository files can never hijack imports.
"""

from __future__ import annotations

import os
import sys


def _bootstrap() -> int:
    script_dir = os.path.dirname(os.path.realpath(__file__))
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)
    from roundtable_rt.cli import main

    return main()


if __name__ == "__main__":
    raise SystemExit(_bootstrap())
