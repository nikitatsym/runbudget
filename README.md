# runbudget

Hold a run, with every process it starts, to an instruction budget, and kill
it when it stalls or outlasts its wall budget. Standard library only; Linux,
macOS and Windows.

```sh
pip install runbudget    # or: uv add runbudget
```

A run's work is the instructions its whole process tree retires, orphans and
exited processes included, as the processor's own counter counts them. A busy
machine makes a run slower and costs it more CPU time, but leaves its
instruction count nearly as it is, so an instruction budget catches a slowdown
and a runaway loop under load. Budgets live in a table next to the code they
hold, one row per platform: what each run retired when `runbudget measure`
measured it, to which a run's limit adds a margin.

Every run is either counted and held to its budget, or it fails, saying why:

- a platform without its row in the table, or a row without the run's entry,
  fails the run before it starts and names the command that measures it;
- where instructions cannot be counted, the run fails before it starts: a
  container or kernel that refuses `perf_event_open`, a virtual machine without
  the processor's counter, a Mac that counts nothing, Windows without the
  helper, a processor whose cores come in two kinds (Intel's performance and
  efficient cores under Linux or Windows; Apple's are counted);
- a count that missed part of the run fails it, unless what it did count
  reached the budget anyway: a counter shared with other perf users, a
  processor's counter that went down (sleep, another program resetting it);
- a count that may hold work that was not the run's fails it whatever it
  says, even when a reading during the run seemed past the budget: events
  Windows' trace lost, a profiler sampling the processors, events the helper
  could not read.

On top of the budget, a run whose processes together use less than 1% of one
core for 120 s has stalled (`STALL_SHARE`, `STALL_SECONDS`): a busy machine
slows a run down but still gives it CPU, while a hung one waits for what never
comes. A CPU quota or a machine so crowded that the run gets less than 1% of a
core can make it look stalled too. The wall budget is the last resort, for a
run that neither stalls nor runs out of instructions; set it at about 10 times
the run's wall time on a quiet machine. Past its budget, stalled or past its
wall budget, the run is killed with all of its processes, a stop signal first
(SIGTERM; CTRL_BREAK to the command's own process group on Windows) and the
kill 2 s later (`GRACE`), and so is whatever it leaves running when it exits.
How far a run gets past its instruction budget before it is stopped depends on
how often its count is read and how soon its processes stop, so a budget is no
exact ceiling.

## Use

An entry script holds itself first thing, before heavy imports:

```python
from runbudget import hold

hold(wall_seconds=600)
```

`hold()` starts the script again under a supervisor, which reports the
instructions, CPU and wall time the run used on standard error and exits with
the script's exit code, 124 (`BROKE`) past a budget or stalled, or 125
(`UNCHECKED`) when the run could not be checked. The budget is the entry named
after the script and its arguments (`dev.py check`) in `budgets.toml` next to
the script; `table=` and `entry=` choose others. The restarted script takes a
one-time marker its supervisor leaves it in `RUNBUDGET_HELD`; one that is not
its own supervisor's, as an environment carried on to another process, fails
it with 125 before its body runs.

A launcher holds one command with `run(command, wall_seconds=..., table=...,
entry=..., cwd=..., env=...)`, which returns its exit code and raises
`BudgetExceeded` or `Unchecked`. It supervises from the main thread, and on
Linux from a process that has no other children and starts none meanwhile, as
it adopts every process orphaned below it; runs side by side go through
separate processes. Any other program runs under the command line:

```sh
runbudget --entry build --wall-seconds 600 -- make all
```

A held command's standard input is the null device. A held run below another
one, at any depth, is held to its own budget too, and the outer count takes in
the inner run once.

## Budgets

```toml
[linux-x86_64]
"wing_nut.py" = 12_660_000_000

[windows-x86_64]
"wing_nut.py" = 12_900_000_000
"dev.py check" = { measured = 1_300_000_000_000, percent = 7, extra = 2_000_000_000 }
```

A row is the operating system and the architecture Python runs as, as
`runbudget platform` prints it: `linux-x86_64`, `linux-arm64`, `macos-arm64`,
`macos-x86_64` (not tried), `windows-x86_64`, `windows-arm64`. WSL2 is Linux.
An entry is what the run retired when it was measured, in whole instructions:
alone, or as `measured` in a table that sets the entry's margin, `percent` of
what was measured and `extra` instructions, either or both. A run's limit is
what was measured plus its margin, 3% and 2 G (10^9) for whatever the entry
does not set, rounded up; a run that retires as many breaks it, and the breach
names what was measured, the margin and the limit. A run reads the whole table
and fails on any row or entry that is not a budget, its own or not.

```sh
runbudget measure --runs 3 -- python3 dev.py check
runbudget measure -- runbudget --entry build --wall-seconds 600 -- make all
```

runs the command three times, each of which must exit 0 and hold the same
runs, and prints for every table the TOML lines of every run the command held,
nested ones included: the most a run retired. An entry that sets its own
margin in the table keeps it in the line printed for it. Each run's counts and
its limit go to standard error, and so does the command's own standard output,
so standard output holds the lines alone. It writes nothing; the lines go into
the table by hand. A run under a measure holds no instruction budget, but still
its wall budget and the stall check. A run that failed, stopped, was not
counted whole or never finished leaves the measure without a number, and so
does a failed run that the command went past.

A count stays put across load and across machines of a platform only as far as
the command's work does. Libraries that size thread pools by the number of
CPUs break this in two ways. Some spin while they wait for work: OpenBLAS's
worker threads busy-loop for about 0.1 s after every task, and the
instructions they burn grow with the CPUs they get and shrink under load.
Others split work into more pieces on more CPUs and do more of it: OCCT's
thread pool, used by FreeCAD and build123d, makes the same check up to 10% more
expensive on 32 CPUs than on 4. Pin them: `OPENBLAS_NUM_THREADS=1` in the
environment, and a fixed pool size of at most twice the smallest machine's CPU
count. Pinned, the same FreeCAD and build123d runs agree within 0.4% on 4, 8
and 32 CPUs of different models. Measure in the state the gate runs in: the
first run after an environment is made compiles bytecode. Within one machine,
Python itself moves a count between runs through address-space and hash
randomisation, by up to a few percent in a loop that allocates and frees an
object per step, so measure with several runs.

What a platform counts differs, so rows are measured natively and never
compared. Linux counts user space alone. macOS and Windows count the kernel's
work on the run's behalf as well, and Windows the interrupts that land on the
run's threads, so work that mostly reads and writes files moves with the state
of the machine: by up to 3% on a Mac and 6% on Windows between a quiet machine
and a busy one, where computing work stays within 0.7%. Give such an entry a
margin of its own, as `percent = 7` above; computing work keeps the default.

## How it counts

**Linux.** Right before it starts the command, the supervisor opens a
hardware counter of user-space instructions on its own thread: inherited by
every process and thread started below it and enabled by the command's exec.
It needs `kernel.perf_event_paranoid` at 2 or lower, or `CAP_PERFMON`
(`CAP_SYS_ADMIN` where Debian's kernel sets it to 3), and a processor or
virtual machine that exposes its counter; a container under Docker's default
seccomp profile needs one of those capabilities. The supervisor is the run's
child subreaper and finds its processes through `/proc`.

**macOS.** The command runs as a one-shot launchd job in the user's domain,
which gets a resource coalition of its own; the coalition's usage sums the
instructions and CPU time of every process in it, those that have exited
included, and a user may read it. A held run below another one registers its
own coalition with every supervisor above it, through `RUNBUDGET_OUTER`.

**Windows.** No process may read the processor's counter without
administrator rights, so a helper does, installed once by an administrator as
a scheduled task that runs as SYSTEM, for one account's runs. While runs are
on, it keeps a kernel event trace with the processor's `InstructionRetired`
counter on every context switch and sums the threads of each run's process
tree. It runs from a Python and a runbudget only administrators may change,
which `install` checks before it copies runbudget under
`%ProgramFiles%\runbudget`; after upgrading runbudget, install it again. From
an administrator's PowerShell:

```powershell
$env:UV_PYTHON_INSTALL_DIR = "C:\Program Files\uv-python"
$env:UV_TOOL_DIR = "C:\Program Files\uv-tools"
$env:UV_TOOL_BIN_DIR = "C:\Program Files\uv-tools\bin"
$env:UV_LINK_MODE = "copy"
uv tool install --managed-python runbudget
& "C:\Program Files\uv-tools\bin\runbudget.exe" windows install --user USER
```

`runbudget windows uninstall` removes the task, the trace and the files. The
supervisor talks to the helper over `\\.\pipe\runbudget`, which only SYSTEM
may serve: it checks the pipe's owner and access list before it trusts it. The
helper serves only the account it was installed for, and counts only processes
that account's supervisor started. A run is not checked when the trace lost
events, a processor's counter went down, another trace sampled the processors
(a profiler such as `wpr -start CPU` adds its work to the run's), or the trace
and the job object disagree on the run's processes.

## Limits

A process started on a run's behalf by something outside its tree, such as a
system service or launchd on another's request, escapes the run, and so does
the whole run if its supervisor itself is killed outright. On macOS, a command
that clears `RUNBUDGET_OUTER` from its environment hides the runs below it from
the runs above. On Windows, only the run's own console process group gets
CTRL_BREAK, and a supervisor without a console sends none: a process that
started a group of its own works on through the grace, and Python runs a
CTRL_BREAK handler only between bytecodes, so a script waiting on a child or in
a long sleep stops when the grace ends. The helper looks at the other kernel
traces when a run starts and ends and every quarter of a second in between, so
a profiler that comes and goes within one look is missed.

Hosted CI: GitHub's Ubuntu Arm runners count once `kernel.perf_event_paranoid`
is 2, its x64 runners do on some hosts and not on others, its Windows Arm
runners count through the helper, its x64 Windows runners and its Macs do not.

## Development

```sh
python3 dev.py hook    # pre-commit runs `dev.py check`
python3 dev.py check   # ruff, tackbox, the tests
```

The tests hold real processes to real counts and fail where this machine
cannot count; `RUNBUDGET_TEST_UNCOUNTED` set to the reason a run fails here
turns them into tests of that failure, which CI does on runners without a
counter. Every push to `main` runs the tests on Linux, macOS and Windows; once
they pass, the next `v0.1.N` is built, tagged and published to PyPI, each step
after the approval the `pypi` environment asks for.
