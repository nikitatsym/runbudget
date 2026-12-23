"""`runbudget measure -- COMMAND`: run COMMAND and print what every run it holds retired, as budget table lines.

The measure names in COMMAND's environment a directory for each time it runs COMMAND, inside one of its own that
says which process it is. A run supervised under it, at any depth, checks that this measure still runs, holds no
instruction budget, and records there its start, before anything can fail, and how it ended.
"""

import json
import os
import subprocess
import sys
import tempfile
import uuid
from collections import Counter
from pathlib import Path

import runbudget
from runbudget import _table
from runbudget._common import log, read_json, write_json

VARIABLE = "RUNBUDGET_MEASURE"
# The file, in the directory above a run's, that says which process the measure is.
_OWNER = "measure.json"


def current():
    """The live measure this process runs under, or None when it runs under none."""
    directory = os.environ.get(VARIABLE)
    if directory is None:
        return None
    try:
        owner = json.loads(Path(directory).parent.joinpath(_OWNER).read_text())
        running = runbudget._runs(owner)
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise runbudget.Unchecked(
            f"{VARIABLE} names {directory}, which no running `runbudget measure` holds ({error!r}). Unset it to "
            "hold the run to its budget"
        ) from error
    if not running:
        raise runbudget.Unchecked(
            f"{VARIABLE} names {directory}, whose `runbudget measure`, process {owner['pid']}, has exited. Unset "
            "it to hold the run to its budget"
        )
    return _Measure(Path(directory))


def passed_on():
    """The environment a run passes on to its command, whatever environment it is given, so that runs below
    it are measured too."""
    directory = os.environ.get(VARIABLE)
    return {} if directory is None else {VARIABLE: directory}


class _Measure:
    def __init__(self, directory):
        self.directory = directory

    def start(self, table, entry):
        """Record a run's start and return what records its end."""
        record = self.directory / uuid.uuid4().hex
        write_json(record.with_suffix(".start"), {"table": str(Path(table).resolve()), "entry": entry})
        return _Record(record)


class _Record:
    def __init__(self, path):
        self.path = path

    def end(self, key, ended, error):
        """Record how the run ended: on the platform `key`, with `ended`, its exit code, breach and count, or
        with `error`."""
        code, breach, counted = ended or (None, None, None)
        write_json(
            self.path.with_suffix(".end"),
            {
                "key": key,
                "code": code,
                "breach": breach,
                "instructions": None if counted is None else counted.value,
                "failure": None
                if error is None
                else str(error)
                if isinstance(error, runbudget.Unchecked)
                else repr(error),
            },
        )


def main(command, runs):
    """Run `command` `runs` times under a measure, its standard output going to standard error, and print the
    most each run it holds retired to standard output, as lines of its table that keep the margin its entry sets
    there already, when each time it held the same runs and every one of them succeeded and was counted whole;
    return the exit code."""
    owner = runbudget._identity()
    line = subprocess.list2cmdline(command)
    problems = []
    measured = {}
    held = []
    code = 0
    with tempfile.TemporaryDirectory(prefix="runbudget-measure-") as scratch:
        write_json(Path(scratch, _OWNER), owner)
        for number in range(1, runs + 1):
            directory = Path(scratch, str(number))
            directory.mkdir()
            code = subprocess.run(
                command, env={**os.environ, VARIABLE: str(directory)}, stdout=sys.stderr
            ).returncode
            records = _records(directory)
            held.append(Counter((start["table"], start["entry"]) for start, _ in records))
            if not records:
                problems.append(f"run {number}: {line} held no run: nothing called hold() or run()")
            for start, end in records:
                name = f"run {number}: {start['table']} [{end and end['key'] or '?'}] {json.dumps(start['entry'])}"
                if end is None:
                    problems.append(f"{name} never finished: its supervisor was killed")
                elif end["failure"]:
                    problems.append(f"{name} failed: {end['failure']}")
                elif end["breach"]:
                    problems.append(f"{name} was stopped: {end['breach']}")
                elif end["code"]:
                    problems.append(f"{name} exited with {end['code']}")
                else:
                    measured.setdefault((start["table"], end["key"], start["entry"]), []).append(
                        end["instructions"]
                    )
            if code:
                problems.append(f"run {number}: {line} exited with {code}")
                break
    if not problems and any(counts != held[0] for counts in held):
        problems.append(
            "its runs held different runs, which would be measured in different states:\n"
            + "\n".join(
                f"{table} {json.dumps(entry)}: held {', '.join(str(counts[table, entry]) for counts in held)} times"
                for table, entry in sorted(set().union(*held))
                if len({counts[table, entry] for counts in held}) > 1
            )
        )
    if problems:
        log("ERROR", "runbudget measure: no budget, since\n" + "\n".join(problems))
        return code or runbudget.UNCHECKED
    for table in sorted({table for table, _, _ in measured}):
        carried = _table.carry(
            Path(table),
            {(key, entry): max(counts) for (path, key, entry), counts in measured.items() if path == table},
        )
        for (key, entry), (instructions, margin) in sorted(carried.items()):
            budget = _table.Budget.of(instructions, margin)
            counts = ", ".join(f"{count:_}" for count in measured[table, key, entry])
            log(
                "INFO",
                f"{table} [{key}] {json.dumps(entry)}: measured {counts}; limit {budget.limit:_}, {budget}",
            )
        print(f"# {table}\n{_table.fragment(carried)}\n", flush=True)
    return 0


def _records(directory):
    """(start, end or None) of every run recorded in `directory`, by entry."""
    starts = sorted(name.removesuffix(".start") for name in os.listdir(directory) if name.endswith(".start"))
    records = []
    for run in starts:
        end = directory / f"{run}.end"
        records.append((read_json(directory / f"{run}.start"), read_json(end) if end.exists() else None))
    return sorted(records, key=lambda record: record[0]["entry"])
