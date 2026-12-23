"""Budget tables: one row per platform, and in it what each entry retired when it was measured.

[linux-x86_64]
"wing_nut.py" = 12_660_000_000
"dev.py check" = { measured = 1_300_000_000_000, percent = 7, extra = 2_000_000_000 }

A run's limit is what its entry measured plus a margin, `percent` of it and `extra` instructions, rounded up to a
whole instruction; an entry that sets neither, or one of them, takes DEFAULT_PERCENT and DEFAULT_EXTRA for the
rest. A run that retires as many as its limit breaks it. A run reads the whole table and fails on any row or
entry that is not a budget, its own or not.
"""

import json
import math
import os
import tomllib
from collections import namedtuple
from fractions import Fraction

import runbudget

DEFAULT_PERCENT = 3
DEFAULT_EXTRA = 2_000_000_000
# The margin an entry may set.
MARGIN = ("percent", "extra")
# What TOML writes with a backslash in a basic string; any other control character takes \uXXXX.
_ESCAPES = {'"': '\\"', "\\": "\\\\", "\b": "\\b", "\t": "\\t", "\n": "\\n", "\f": "\\f", "\r": "\\r"}


class Budget(namedtuple("Budget", "measured percent extra")):
    """What an entry retired when it was measured, and the margin its limit adds: `percent` of it and `extra`
    instructions."""

    __slots__ = ()

    @classmethod
    def of(cls, measured, margin):
        """The budget of `measured` instructions with `margin`, {"percent": ..., "extra": ...} or part of it."""
        return cls(measured, margin.get("percent", DEFAULT_PERCENT), margin.get("extra", DEFAULT_EXTRA))

    @property
    def limit(self):
        """The fewest instructions that break the budget."""
        return math.ceil(self.measured * (100 + Fraction(str(self.percent))) / 100) + self.extra

    def __str__(self):
        return f"{self.measured:_} measured plus {self.percent}% and {self.extra:_}"


def budget(table, key, entry, name, measure):
    """The Budget of `entry` in this platform's row `key` of `table`. Unchecked says what is missing or wrong
    and, when the budget is missing, the command `measure` that measures it."""

    def missing():
        return runbudget.Unchecked(
            f"{name} has no instruction budget for {key}: there is no table {table} to hold its entry "
            f"{json.dumps(entry)}. Measure it with `{measure}` and put what it prints there"
        )

    rows = _read(table, missing)
    value = rows.get(key, {}).get(entry)
    if value is None:
        raise runbudget.Unchecked(
            f"{name} has no instruction budget for {key}: {table} has no entry {json.dumps(entry)} in its "
            f"[{key}] row. Measure it with `{measure}` and add what it prints"
        )
    measured, margin = _parts(value)
    return Budget.of(measured, margin)


def carry(table, measured):
    """{(row, entry): (instructions, margin)} for what each entry of `measured`, {(row, entry): instructions},
    measured, with the margin it sets in `table` already, if any."""
    rows = (
        _read(table, lambda: runbudget.Unchecked(f"the budget table {table} went away"))
        if os.path.exists(table)
        else {}
    )
    carried = {}
    for (key, entry), instructions in measured.items():
        value = rows.get(key, {}).get(entry)
        carried[key, entry] = instructions, {} if value is None else _parts(value)[1]
    return carried


def fragment(carried):
    """The TOML lines that set `carried`, as carry() gives it, row by row."""
    lines = []
    for key in sorted({key for key, _ in carried}):
        lines.append(f"[{key}]")
        for (row, entry), (instructions, margin) in sorted(carried.items()):
            if row != key:
                continue
            if margin:
                fields = {"measured": instructions, **margin}
                value = (
                    "{ "
                    + ", ".join(f"{field} = {_number(number)}" for field, number in fields.items())
                    + " }"
                )
            else:
                value = _number(instructions)
            lines.append(f"{_quoted(entry)} = {value}")
    return "\n".join(lines)


def _read(table, missing):
    """The rows of `table`, every entry checked; `missing()`, an exception, raised when there is no such file."""
    try:
        with open(table, "rb") as file:
            rows = tomllib.load(file)
    except FileNotFoundError as error:
        raise missing() from error
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        raise runbudget.Unchecked(f"the budget table {table} cannot be read: {error}") from error
    for key, row in rows.items():
        if not isinstance(row, dict):
            raise runbudget.Unchecked(
                f"{table}: {key} is no row of budgets but {json.dumps(row, default=str)}"
            )
        for entry, value in row.items():
            if _parts(value) is None:
                raise runbudget.Unchecked(
                    f"{table}: [{key}] {json.dumps(entry)} = {json.dumps(value, default=str)} is no budget: a budget "
                    "is the instructions measured, a positive whole number, alone or as `measured` in a table that "
                    "may set the margin, `percent` of at least 0 and `extra` instructions, a whole number of at "
                    "least 0"
                )
    return rows


def _parts(value):
    """The instructions an entry's `value` measured and the margin it sets, or None when it is no budget."""
    fields = value if isinstance(value, dict) else {"measured": value}
    measured = fields.get("measured")
    percent = fields.get("percent", DEFAULT_PERCENT)
    extra = fields.get("extra", DEFAULT_EXTRA)
    if (
        set(fields) - {"measured", *MARGIN}
        or not (type(measured) is int and measured > 0)
        or not (type(percent) in (int, float) and math.isfinite(percent) and percent >= 0)
        or not (type(extra) is int and extra >= 0)
    ):
        return None
    return measured, {field: fields[field] for field in MARGIN if field in fields}


def _number(number):
    """`number` as TOML: a whole one with its thousands apart."""
    return f"{number:_}" if type(number) is int else repr(number)


def _quoted(text):
    """`text` as a TOML basic string."""
    escaped = "".join(
        _ESCAPES.get(character)
        or (f"\\u{ord(character):04X}" if character < " " or character == "\x7f" else character)
        for character in text
    )
    return f'"{escaped}"'
