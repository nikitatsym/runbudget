# runbudget

Did your tests do more work, or was the machine busy? runbudget counts CPU
instructions across a command and the processes it starts. Waiting for a CPU
can add seconds with little change in the count. Running the compiler twice
counts both times.

If the run exceeds its allowance, runbudget fails the check and tries to stop
any remaining processes.
Keep a separate timeout for hangs: a test blocked on a network read can wait
forever without using up its budget. Work on a GPU does not count.

## Measure a check

Install with Python 3.13 or later:

```sh
pip install runbudget
```

For the CLI alone, `uv tool install runbudget` also works. In a uv project,
use `uv add --dev runbudget` and prefix the commands below with `uv run`.

You need access to the processor's instruction counter. Some VMs and containers
hide it. On Linux and Windows, runbudget cannot count on Intel processors with
both performance and efficiency cores.

- [Linux](https://github.com/nikitatsym/runbudget/blob/main/docs/platforms.md#linux):
  check perf permissions and keep `sudo` out of the command you measure.
- [macOS](https://github.com/nikitatsym/runbudget/blob/main/docs/platforms.md#macos):
  use a native Python. No setup needed.
- [Windows](https://github.com/nikitatsym/runbudget/blob/main/docs/platforms.md#windows):
  an administrator must install a helper for your account.
- [GitHub Actions](https://github.com/nikitatsym/runbudget/blob/main/docs/platforms.md#github-actions):
  choose a runner that exposes the counter.

Put your command after `--`. It gets empty standard input, so `python -` can
exit successfully without running your script or hang on Windows. Use files
for scripts and data. For example, in a project with tests in `tests/`:

```console
$ runbudget measure -- python -m unittest discover -s tests
... INFO python -m unittest discover -s tests: 31_200_000_000 instructions on linux-x86_64; 14.2 s CPU, 9.8 s wall
```

## Set the budget

Copy the platform and instruction count from the report:

```sh
runbudget --budget linux-x86_64=31_200_000_000 -- python -m unittest discover -s tests
```

**The budget is what you measured.** By default runbudget allows another 20%
plus 2 billion instructions. Here 38 billion is within the 39.44 billion
threshold; 42 billion is over it. Use `--limit` instead of `--budget` for a
threshold with no margin. A run can overshoot before runbudget stops it.

Measure separately on each platform. Repeat `--budget` before `--` for each
one. Without a number for this platform, runbudget won't start the command.

## When a check fails

Read the report on standard error: the command itself can return 124 or 125.
If it fails within budget and the count is valid, runbudget passes on its
exit code.

- **Over budget (124).** Find what did more work. If the extra work is worth
  keeping, repeat `measure` and update the budget yourself. Don't copy the
  count from a stopped run: it may have had work left to do. `measure` turns
  off even nested budgets and limits. It still reports command failures.
- **Unchecked (125).** runbudget couldn't check or stop the run. Follow the
  reason in the report rather than raising the budget.

[Choose what to budget and how much margin to allow](https://github.com/nikitatsym/runbudget/blob/main/docs/budgets.md),
[set a budget in Python](https://github.com/nikitatsym/runbudget/blob/main/docs/budgets.md#python)
or [look up an exit code](https://github.com/nikitatsym/runbudget/blob/main/docs/budgets.md#exit-codes).

## Development

With `uv` installed:

```sh
python3 dev.py hook    # run dev.py check before each commit
python3 dev.py check   # ruff, tackbox and the tests
```

On a machine without a working counter, set `RUNBUDGET_TEST_UNCOUNTED` to the
reason runbudget gives. The tests then check for that failure. On Linux, use
`failed with ENOENT` rather than `ENOENT`: the list of possible causes always
mentions `ENOENT`.
