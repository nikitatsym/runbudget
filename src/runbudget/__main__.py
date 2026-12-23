"""The runbudget command.

runbudget [--table PATH] [--entry NAME] --wall-seconds S -- COMMAND...
    Run COMMAND held to its entry's instruction budget for this platform in PATH (budgets.toml) and to S
    seconds of wall time; exit with its exit code, BROKE past a budget or stalled, UNCHECKED when it
    cannot be checked. Its report and any breach go to standard error.
runbudget measure [--runs N] -- COMMAND...
    Run COMMAND N times (1), each of which must exit 0 and hold the same runs, and print the most every run it
    holds retired, nested ones included, as TOML lines for each table that keep the margin an entry sets there
    already. COMMAND's standard output, each run's counts and its limit go to standard error. Writes nothing.
runbudget platform
    Print this machine's row in a budget table.
runbudget windows install --user USER
    Install the helper that counts instructions for USER's runs on Windows; as an administrator.
runbudget windows uninstall
    Remove it; as an administrator.
"""

import argparse
import math
import os
import sys
from pathlib import Path

import runbudget
from runbudget import _measure

if sys.platform == "win32":
    from runbudget import _install


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["measure"]:
        parser = argparse.ArgumentParser(prog="runbudget measure")
        parser.add_argument("--runs", type=_positive, default=1, help="how many times to run COMMAND")
        parser.add_argument("command", nargs="+")
        args = parser.parse_args(argv[1:])
        return runbudget._exit_code(lambda: (_measure.main(args.command, args.runs), None))
    if argv == ["platform"]:
        return runbudget._exit_code(_platform)
    if argv[:1] == ["windows"]:
        return _windows(argv[1:])
    parser = argparse.ArgumentParser(prog="runbudget", description=__doc__.split("\n\n")[1].strip())
    parser.add_argument("--table", type=Path, default=Path(runbudget.TABLE))
    parser.add_argument("--entry", help="the entry's name in the table; the command line by default")
    parser.add_argument("--wall-seconds", type=_seconds, required=True)
    parser.add_argument("command", nargs="+")
    args = parser.parse_args(argv)
    entry = args.entry or " ".join(args.command)
    return runbudget._exit_code(
        lambda: runbudget._supervise(
            args.command,
            wall_seconds=args.wall_seconds,
            table=args.table,
            entry=entry,
            name=entry,
            cwd=None,
            env=os.environ,
            stops=runbudget._STOPS,
            hint=["runbudget", *argv],
        )
    )


def _platform():
    print(runbudget.platform_key())
    return 0, None


def _windows(argv):
    parser = argparse.ArgumentParser(prog="runbudget windows")
    commands = parser.add_subparsers(dest="action", required=True)
    install = commands.add_parser("install", help="install the helper, as an administrator")
    install.add_argument("--user", required=True, help="the account whose runs the helper counts")
    commands.add_parser("uninstall", help="remove the helper, as an administrator")
    args = parser.parse_args(argv)
    if sys.platform != "win32":
        parser.error("the helper is for native Windows")
    act = (lambda: _install.install(args.user)) if args.action == "install" else _install.uninstall
    return runbudget._exit_code(lambda: (act(), None))


def _positive(text):
    number = int(text)
    if number < 1:
        raise argparse.ArgumentTypeError(f"{text} is not a positive number")
    return number


def _seconds(text):
    seconds = float(text)
    if not (math.isfinite(seconds) and seconds > 0):
        raise argparse.ArgumentTypeError(f"{text} is not a positive finite number of seconds")
    return seconds


if __name__ == "__main__":
    sys.exit(main())
