"""What the supervisor, the platforms' process trees and the Windows helper share."""

import datetime
import json
import os
import sys
from collections import namedtuple

import runbudget

# A process of a run, as a breach lists it.
Process = namedtuple("Process", "pid parent cpu command")
# Instructions counted, why the count is not the run's work, or None when it is, and whether it is at most the
# run's work all the same, as a count that missed part of the run is.
Count = namedtuple("Count", "value problem floor", defaults=(True,))


def log(level, message):
    """One entry on standard error: time, level and message."""
    stamp = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    print(f"{stamp} {level} {message}", file=sys.stderr, flush=True)


def write_json(path, value):
    """Write `value` as JSON to `path` at once: a reader sees all of it or nothing."""
    partial = path.with_name(path.name + ".partial")
    partial.write_text(json.dumps(value))
    os.replace(partial, path)


def read_json(path):
    """The JSON value in `path`; Unchecked, naming the path, when it cannot be read."""
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError) as error:
        raise runbudget.Unchecked(f"{path} cannot be read: {error}") from error
