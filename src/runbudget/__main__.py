"""The runbudget command.

runbudget --budget PLATFORM=N... [--percent P] [--extra N] -- COMMAND...
    Run COMMAND held to the N instructions it measured on this platform, such as linux-x86_64, plus a margin.
runbudget --limit PLATFORM=N... -- COMMAND...
    Run COMMAND held to N instructions, an assigned number, with no margin.
runbudget measure -- COMMAND...
    Run COMMAND and report the instructions it took, and those of every run held below it beside the number that
    run was given. No run is held to its number meanwhile.
runbudget windows install --user USER
    Install the helper that counts instructions for USER's runs on Windows; as an administrator.
runbudget windows uninstall
    Remove it; as an administrator.

Reports go to standard error. The exit code is COMMAND's, 124 past the budget, 125 when the run could not be checked
or stopped, 126 when COMMAND cannot be started, 127 when it is not found.
"""

import argparse
import os
import re
import sys

import runbudget
from runbudget._common import log

if sys.platform == "win32":
    from runbudget import _install


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["windows"]:
        return _windows(argv[1:])
    if argv[:1] == ["measure"]:
        parser = argparse.ArgumentParser(prog="runbudget measure")
        parser.add_argument("command", nargs="+")
        command = parser.parse_args(argv[1:]).command
        return runbudget._exit_code(lambda: _measure(command))
    parser = argparse.ArgumentParser(
        prog="runbudget", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    numbers = parser.add_mutually_exclusive_group(required=True)
    numbers.add_argument("--budget", action="append", type=_number, metavar="PLATFORM=N")
    numbers.add_argument("--limit", action="append", type=_number, metavar="PLATFORM=N")
    parser.add_argument("--percent", type=float, default=runbudget.PERCENT)
    parser.add_argument("--extra", type=int, default=runbudget.EXTRA)
    parser.add_argument("command", nargs="+")
    args = parser.parse_args(argv)
    try:
        budget = runbudget._Budget(
            _numbers(args.budget),
            _numbers(args.limit),
            args.percent,
            args.extra,
        )
    except ValueError as error:
        print(f"{parser.format_usage()}runbudget: error: {error}", file=sys.stderr)
        raise SystemExit(2) from error
    return runbudget._exit_code(lambda: _supervise(args.command, budget))


def _measure(command):
    os.environ[runbudget.MEASURE] = runbudget._token()
    return _supervise(command, runbudget._Budget({}))


def _supervise(command, budget):
    try:
        with runbudget._Signals(runbudget._stops_and_ctrl_c()) as signals:
            return runbudget._supervise(
                command, budget, signals, name=runbudget._line(command), env=os.environ
            )
    except OSError as error:
        # An error about anything but the command is a failure of runbudget's own.
        if error.filename != command[0]:
            raise
        log("ERROR", f"{command[0]} cannot be started: {error.strerror}")
        missing = isinstance(error, FileNotFoundError)
        raise SystemExit(runbudget.NOT_FOUND if missing else runbudget.NOT_STARTED) from error


def _numbers(given):
    """The numbers of an option given once for each platform, or None when it was not given."""
    if given is None:
        return None
    numbers = {}
    for key, number in given:
        if key in numbers:
            raise ValueError(f"{key} is given twice, as {numbers[key]:_} and as {number:_}")
        numbers[key] = number
    return numbers


def _number(text):
    if not re.fullmatch(r"[^=]+=\d[\d_]*", text):
        raise argparse.ArgumentTypeError(f"{text!r} is not PLATFORM=N, such as linux-x86_64=12_660_000_000")
    key, _, number = text.partition("=")
    return key, int(number)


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


if __name__ == "__main__":
    sys.exit(main())
