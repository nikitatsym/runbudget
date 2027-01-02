# Choosing a budget

[Measure the command](../README.md#measure-a-check) that runs one set of checks.
A budget for the whole build has to allow for an empty cache. On a warm cache
that leaves room for a check to double its work unnoticed.

Use `--budget` to catch a change from a measured count. Use `--limit` to set
what you're willing to spend, with no margin. If the checks grow past that
limit, cut them down to the ones you need.

```sh
runbudget --limit linux-x86_64=7_500_000_000 -- python -m unittest discover -s tests
```

To aim for a particular duration, measure that same command on a quiet machine.
If 60 billion instructions took 40 seconds of wall time, allow about
`60 * 5 / 40 = 7.5` billion for 5 seconds. The ratio depends on the work and
the machine. An instruction limit can't guarantee a deadline.

## When counts vary

With the default margin, a 30% increase trips the check only if the original
count was above 20 billion. For a smaller check with a steady count, reduce
the fixed allowance, for example with `--extra 500_000_000`. `--percent` sets
the percentage added to the measured count. Neither option goes with `--limit`.

If the same command gives different counts, check what changes between runs:

- **Bytecode.** Compiling it on the first run can double the count for a small
  check. Measure in the state the check runs in, or compile on install. `pip`
  does this by default; with `uv`, set `UV_COMPILE_BYTECODE=1`.
- **Threads.** Pools sized by CPU count can do more work on bigger machines.
  OpenBLAS threads also spend instructions waiting. Fix the pool size, for
  example with `OPENBLAS_NUM_THREADS=1`.
- **File access.** macOS and Windows count kernel work too. Reading and writing
  many files can move the total by a few percent.
- **Python loops.** A loop at the top level of a script can cost much more on
  one run than another because Python randomizes its name tables. Move it into
  a function or set `PYTHONHASHSEED=0`.

## Python

### Give a script its own budget

Call `hold()` once from the main thread in `check.py`. It restarts the script
from the top as a child and supervises it. Only the child returns from
`hold()`. Code before the call runs twice, so put expensive imports after it.

```python
from runbudget import hold

if __name__ == "__main__":
    hold({"linux-x86_64": 31_200_000_000, "macos-arm64": 33_900_000_000})

    import unittest

    suite = unittest.defaultTestLoader.discover("tests")
    result = unittest.TextTestRunner().run(suite)
    raise SystemExit(not result.wasSuccessful())
```

The child gets empty standard input, so a script passed to `python -` cannot
restart and fails as unchecked.

Runs can nest. Each has its own budget, and the outer count includes the inner
ones. Put `runbudget measure --` before the command to measure them all without
enforcing any budgets or limits:

```console
$ runbudget measure -- python check.py
... INFO check.py: 41_876_020_115 instructions on linux-x86_64, was 31_200_000_000 (+34.2%); 19.0 s CPU, 13.1 s wall
... INFO python check.py: 42_003_417_902 instructions on linux-x86_64; 19.1 s CPU, 13.3 s wall
```

To update `hold()`, use `41_876_020_115` from the `check.py` line. The last
line already includes that work plus the supervisor. With a `limit`, a
successful run shows the percentage used instead of a comparison with the
previous measurement.

### Run a command from Python

```python
import sys

from runbudget import run

code = run(
    [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
    limit={"linux-x86_64": 7_500_000_000},
    name="unit tests",
)
raise SystemExit(code)
```

Both `run()` and `hold()` take either a `budget` with optional `percent=20`
and `extra=2_000_000_000`, or a `limit` with no margin. `runbudget.platform_key()`
returns the key for this machine: `linux-`, `macos-` or `windows-` followed by
`x86_64` or `arm64`. WSL2 uses Linux keys.

`run()` uses the caller's working directory and environment unless you supply
`cwd` or `env`. It returns the command's `subprocess.Popen.returncode`
(negative on Unix if a signal killed it). It raises `OSError` if it can't
start the command, `BudgetExceeded` if the run exceeds its budget or limit,
or `Unchecked` if it can't check or stop the run.

Call `run()` from the main thread. On Linux the caller must not ignore
`SIGCHLD` or have any other children during the run: it adopts orphaned
processes. For parallel runs, start separate `runbudget` commands.

## Exit codes

The CLI and `hold()` pass on the command's status (128 + signal number if a
signal killed it). If the command can return any of the codes below, check
standard error to see whether the command or runbudget reported the error.

| Code | Meaning | Reported by |
|---|---|---|
| 124 | The run exceeded its budget or limit | CLI and `hold()` |
| 125 | The run could not be checked or stopped | CLI and `hold()` |
| 126 | The command could not start | CLI |
| 127 | Command not found | CLI |
| 2 | Invalid runbudget arguments | CLI |

## Stopping processes

If a run exceeds its budget or the command leaves processes running when it
exits, runbudget sends `SIGTERM` (`CTRL_BREAK` on Windows). After 2 seconds it
tries to kill any remaining processes. Work started by a system service on the
command's behalf is outside the count.

On Linux and macOS, runbudget may lack permission to send `SIGKILL`, for
example to a process running as root under `sudo`. If only such processes
remain, runbudget lists their PIDs and names. `run()` raises `Unchecked`;
`hold()` and the CLI exit with 125 even if the run already exceeded its budget.
In that case the count is a lower bound, not a final total.

Killing runbudget itself with `SIGKILL` on Linux or macOS can leave the
command running. Linux can also send `SIGKILL` when it runs out of memory.
