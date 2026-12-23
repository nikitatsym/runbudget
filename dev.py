#!/usr/bin/env python3
"""Repository entry point: `lint`, `test`, `check` (lint + test, the pre-commit gate and CI's), `hook`.

Needs uv. Runs on whatever Python 3 is at hand; ruff and the tests run in the uv environment. The gate does
not hold itself to a budget: several of the hosted CI runners it also runs on count no instructions.
"""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
UV = ["uv", "run", "--locked"]
LINT = [
    [*UV, "ruff", "check", "."],
    [*UV, "ruff", "format", "--check", "."],
    ["uvx", "tackbox@latest", "lint", "."],
]
TEST = [[*UV, "python", "-m", "unittest", "discover", "-v", "-s", "tests"]]
HOOK = [["git", "config", "core.hooksPath", ".githooks"]]


def run(commands):
    for command in commands:
        sys.stdout.flush()
        code = subprocess.run(command, cwd=ROOT).returncode
        if code:
            return code
    return 0


COMMANDS = {"lint": LINT, "test": TEST, "check": LINT + TEST, "hook": HOOK}

if __name__ == "__main__":
    name = sys.argv[1] if len(sys.argv) > 1 else "check"
    if name not in COMMANDS or len(sys.argv) > 2:
        sys.exit(f"usage: dev.py [{'|'.join(COMMANDS)}]")
    sys.exit(run(COMMANDS[name]))
