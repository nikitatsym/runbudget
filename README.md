# runbudget

Hold a run of checks, with every process it starts, to a budget of processor
instructions. Past the budget the run is killed and fails, so a check that
suddenly costs a third more gets noticed, and checks that should be small stay
small. Seconds cannot do this: they grow on a busy machine, where the number of
instructions hardly moves.

A run is either counted or fails, saying why.

**Where it does not count.** On an Intel processor with two kinds of cores,
performance and efficient, under Linux or Windows; in a virtual machine or
container that hides the processor's counter, which includes all of GitHub's
Macs. Windows needs [a helper](#windows), installed once by an administrator.
On [Linux](#linux), keep `sudo` out of the command you measure or check.

**What it does not see.** Work on a GPU is not counted. Waiting takes no
instructions: a run that got slower because of the network, a `sleep`, a queue,
or work that no longer goes in parallel keeps its count. A run that hangs is not
noticed either.

## Use

**1. Install** it, with Python 3.13 or later:

```sh
pip install runbudget    # or: uv add --dev runbudget; uv tool install runbudget
```

**2. Measure** any command:

```console
$ runbudget measure -- python -m unittest
... INFO python -m unittest: 31_204_518_377 instructions on linux-x86_64; 14.2 s CPU, 9.8 s wall
```

`python` is the Python of the active virtual environment. On Windows an
environment has no `python3`, so that name finds another Python or none.

**3. Check** it against that number, one for each platform it runs on:

```sh
runbudget --budget linux-x86_64=31_200_000_000 --budget macos-arm64=33_900_000_000 -- python -m unittest
```

The command's standard input is empty, so give it its script and data as files:
`python -` would find nothing to run there and pass, or on Windows wait
forever.

A Python script can hold itself instead:

```python
from runbudget import hold

if __name__ == "__main__":
    hold({"linux-x86_64": 31_200_000_000, "macos-arm64": 33_900_000_000})

import build123d  # and other heavy imports, after hold()
```

A run may go over its number by 20% plus 2 G (2 * 10^9) instructions: with
31.2 G as its number it is stopped at about 39.4 G. On a platform that you gave
no number for, the run fails without starting.

**4. Update** the number when the run fails. First find what got dearer: this
is what the budget is for. If the run is worth its new price, put
`runbudget measure --` in front of the same command, and every held run in it
prints the new number beside the old one. The last line is the whole command:

```console
$ runbudget measure -- python check.py
... INFO check.py: 41_876_020_115 instructions on linux-x86_64, was 31_200_000_000 (+34.2%); 19.0 s CPU, 13.1 s wall
... INFO python check.py: 42_003_417_902 instructions on linux-x86_64; 19.1 s CPU, 13.3 s wall
```

Nothing is held to its number under `measure`, and nothing is written anywhere:
you change the number yourself.

## What to give a number

**Each set of checks gets its own number.** The whole gate does not: its price
jumps with every new part of the project and with what is already built or
cached, so a number for it is either always wrong or too loose to catch
anything. Give the gate a `limit` at most. Held runs may be nested to any depth:
each is held to its own number, and the outer one counts it too.

**A `limit` is a number you assign** rather than measure, with no margin. It is
for checks that have grown out of proportion: this is what they may cost, so cut
them down to the key ones.

```python
hold(limit={"linux-x86_64": 7_500_000_000})
```

**To assign seconds,** measure that very run on a quiet machine and scale its
number: 60 G instructions in 40 s of wall time make 60 * 5 / 40 = 7.5 G for
5 seconds. There is no common factor: a plain Python loop takes about 13 G per
second of CPU time, FreeCAD about 2 G, and both take fewer on a busy machine.

**The margin** is for what moves a count by itself. The default one catches a
30% jump only in runs above 20 G. Give a smaller run a smaller margin, such as
`extra=500_000_000`, if its count is steady.

What makes a count unsteady:

- The first run in a new environment compiles bytecode, which can double the
  price of a small check. Measure in the state the check runs in, or compile on
  install: `pip` does, `uv` does with `UV_COMPILE_BYTECODE=1`.
- Thread pools sized by the number of CPUs do more work on bigger machines, and
  OpenBLAS threads burn instructions while they wait. Fix their size, for
  example `OPENBLAS_NUM_THREADS=1`.
- macOS and Windows also count the kernel's work for the run, so reading and
  writing many files costs a few percent more or less from run to run.
- A heavy loop at the top level of a script, outside any function, can cost up
  to 38% more in one run than in another: Python lays out its tables of names
  at random on every start. Move the loop into a function or set
  `PYTHONHASHSEED=0`.

## Reference

```python
hold(budget, *, percent=20, extra=2_000_000_000)
hold(limit=...)
run(command, budget, ..., name=None, cwd=None, env=None)
platform_key()
```

- `hold()` goes first in a script: it starts the script again, from the top,
  as a child process and supervises it. The child's standard input is empty, so
  a script that itself came through standard input fails as unchecked.
- `run()` holds one command, takes the same numbers as `hold()`, and returns the
  command's exit code. It raises `BudgetExceeded`, or `Unchecked` when the run
  could not be checked. On Linux the calling process must not ignore `SIGCHLD`
  and must have no other children, so start parallel runs through the
  `runbudget` command.
- `platform_key()` is this machine's platform: `linux-`, `macos-` or `windows-`
  with `x86_64` or `arm64`. WSL2 is Linux.

On the command line these are `--budget`, `--limit`, `--percent` and `--extra`.
Reports go to standard error. `hold()` and the `runbudget` command exit with the
run's own exit code or one of these, of which `hold()` has only 124 and 125:

| Code | Meaning |
|---|---|
| 124 | the run went past its budget |
| 125 | the run could not be checked or stopped |
| 126 | the command to run cannot be started |
| 127 | the command to run is not found |
| 2 | runbudget's own arguments are wrong |

When a run goes over budget or the command exits leaving processes behind,
runbudget sends SIGTERM (CTRL_BREAK on Windows). After 2 seconds it tries to
kill any remaining processes.

On Linux and macOS, runbudget may lack permission to send SIGKILL, for example
to a process running as root under `sudo`. If only such processes remain,
runbudget lists their PIDs and names. `run()` raises `Unchecked`; `hold()` and
the command line exit with 125. If the count before cleanup already exceeded
the budget, the report gives that count as a lower bound, not a final total.

On Linux and macOS, sending SIGKILL to runbudget itself can leave the
command running. Linux can also send SIGKILL when it runs out of memory. A
process that a system service starts for the run is not counted.

## GitHub Actions

```yaml
jobs:
  check:
    runs-on: ubuntu-26.04-arm
    steps:
      - uses: actions/checkout@v7
      - uses: actions/setup-python@v7
        with:
          python-version: "3.x"
      - run: pip install runbudget
      - run: sudo sysctl -w kernel.perf_event_paranoid=2
      - run: runbudget --budget linux-arm64=33_100_000_000 -- python -m unittest
```

Take the number from a job that runs `runbudget measure -- python -m unittest`.
Which runners count, as tried in December 2026:

| Runner | Counts |
|---|---|
| `ubuntu-26.04-arm`, `ubuntu-24.04-arm`, `ubuntu-22.04-arm` | yes, after the `sysctl` line |
| `windows-11-arm`, `windows-11-vs2026-arm` | yes, with [the helper](#windows) |
| `ubuntu-26.04`, `ubuntu-latest` | on some hosts only |
| `ubuntu-24.04`, `ubuntu-22.04`, `ubuntu-slim`, x64 Windows, every Mac | no |

## Platforms

### Linux

It needs `kernel.perf_event_paranoid` at 2 or lower, or `CAP_PERFMON`
(`CAP_SYS_ADMIN` where Debian's kernel sets it to 3). Docker's default profile
asks for the capability in any case: `docker run --cap-add PERFMON`. Each run
needs one file descriptor and at least 36 KB of locked memory per available
CPU. The more CPUs runbudget monitors, the longer it takes to start each
process or thread. This adds up in runs that start thousands of them.

Starting hundreds of programs at once can overflow a perf buffer. If the run
fails as unchecked (125) with "process records may be missing", try starting
fewer programs at once.

When a process gains privileges on starting a program or runs a file it
cannot read, Linux stops counting it and everything it starts from then on.
Even `ping` or a helper such as `newuidmap` in rootless Podman can trigger
this. If runbudget detects the loss, it tries to stop the whole run.

At the end of the run, runbudget also checks whether it used a CPU that was
unavailable at the start, for example after a change to a container's CPU set.
On that CPU, runbudget cannot tell whether Linux stopped counting.

In either case the run fails as unchecked (125) unless the count proves a
budget breach and runbudget can stop the run (124).

If the work needs root, start runbudget itself as root instead of using
`sudo` inside the run. The whole command then runs as root, so do this only
if you trust all of it.

### macOS

Nothing to set up. A command that clears `RUNBUDGET_OUTER` hides nested runs
from the outer run. By default `sudo` clears it, so the outer run does not
count the command in `sudo runbudget ...`. If `sudo` preserves the variable
but switches users, the inner run fails as unchecked (125) before its command
starts. The outer run needs permission to stop the inner one.

### Windows

Only an administrator may read the processor's counter, so a helper does it: a
scheduled task that runs as SYSTEM, from files only administrators may change,
and counts one account's runs. From an administrator's PowerShell:

```powershell
$env:UV_PYTHON_INSTALL_DIR = "C:\Program Files\uv-python"
$env:UV_TOOL_DIR = "C:\Program Files\uv-tools"
$env:UV_TOOL_BIN_DIR = "C:\Program Files\uv-tools\bin"
$env:UV_LINK_MODE = "copy"
uv tool install --managed-python runbudget
& "C:\Program Files\uv-tools\bin\runbudget.exe" windows install --user USER
```

Install it again after upgrading runbudget; `runbudget windows uninstall`
removes it. A run fails as unchecked while a profiler samples the processors.

runbudget starts no batch file, which is what `npm` and many other `.cmd` and
`.bat` tools are: `cmd` would read its arguments by rules of its own. Start one
through `cmd` yourself: `runbudget measure -- cmd /c npm test`.

## Development

```sh
python3 dev.py hook    # pre-commit runs `dev.py check`
python3 dev.py check   # ruff, tackbox, the tests
```

The tests fail where this machine cannot count. `RUNBUDGET_TEST_UNCOUNTED`, set
to the reason a run fails here, makes them test that failure instead. On Linux
give `failed with ENOENT` rather than `ENOENT`: the message ends with a list of
possible causes, which always names it.
