# Where runbudget can count

[Measure your command](../README.md#measure-a-check) on the machine that will
run the check. If a VM or container hides the hardware counter, runbudget
fails with [exit code 125](budgets.md#exit-codes) rather than switching to a
time limit. Intel processors with both performance and efficiency cores are
unsupported on Linux and Windows.

## Linux

Set `kernel.perf_event_paranoid` to 2 or lower, or use `CAP_PERFMON`
(`CAP_SYS_ADMIN` where Debian's kernel sets it to 3). With Docker's default
profile, you need the capability even at 2 or lower: `docker run --cap-add PERFMON`.
WSL2 counts as Linux.

Each run needs a file descriptor and at least 36 KB of locked memory per
available CPU. The more CPUs runbudget monitors, the longer it takes to start
each process or thread. This adds up in runs that start thousands of them.

### If the count is incomplete

- **`process records may be missing`**. Starting hundreds of programs at once
  can overflow a perf buffer. Try starting fewer at once.
- **Changes of privilege.** If a process gains privileges on starting a
  program or runs a file it cannot read, Linux stops counting it and everything
  it starts from then on. Even `ping` or `newuidmap` in rootless Podman can
  trigger this. If runbudget detects the loss, it tries to stop the whole run.
- **Changes to the CPU set.** At the end, runbudget checks whether the run
  used a CPU that was unavailable at the start. On that CPU it cannot tell
  whether Linux stopped counting. Keep a container's CPU set fixed for the run.

An incomplete count means exit 125 unless it proves a budget breach and
runbudget can stop the run (124).

If the work needs root, start runbudget as root instead of using `sudo` inside
the run. The whole command then runs as root, so do this only if you trust all
of it.

## macOS

Use a native Python, not one running under Rosetta. No helper is needed.

Keep `RUNBUDGET_OUTER` in the environment of nested runs. By default `sudo`
clears it, hiding the work in `sudo runbudget ...` from the outer run. If
`sudo` preserves the variable but switches users, the inner run fails with
125 before its command starts. The outer run needs permission to stop it.

## Windows

Use a native Python. In an active virtual environment, use `python` rather
than `python3`, which can find a different interpreter or none at all.

Only administrators can read the counter. Keep your usual runbudget install
for running checks. An administrator installs a separate helper for one
account. It runs as a scheduled task under SYSTEM, so ordinary users must
not be able to change its Python or the runbudget package it comes from.

From an administrator's PowerShell with `uv` installed, replace `USER` with
the account that will run the checks:

```powershell
$env:UV_PYTHON_INSTALL_DIR = "C:\Program Files\uv-python"
$env:UV_TOOL_DIR = "C:\Program Files\uv-tools"
$env:UV_TOOL_BIN_DIR = "C:\Program Files\uv-tools\bin"
$env:UV_LINK_MODE = "copy"
uv tool install --managed-python runbudget
& "C:\Program Files\uv-tools\bin\runbudget.exe" windows install --user USER
```

After upgrading runbudget, update the administrator's copy too and reinstall
the helper. To remove it, run this in an administrator's PowerShell:

```powershell
& "C:\Program Files\uv-tools\bin\runbudget.exe" windows uninstall
```

A run fails as unchecked while a profiler samples the processors. For `.cmd`
and `.bat` files, invoke `cmd` explicitly: `runbudget measure -- cmd /c npm test`.
runbudget won't start batch files directly because `cmd` parses their arguments
by its own rules.

## GitHub Actions

On a hosted Ubuntu Arm runner, the `sysctl` step lets the runner's user count
its own processes. For the first run, replace the last step's command with
`runbudget measure -- python -m unittest discover -s tests`. Then put the
budget check back with the count you measured.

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
      - run: runbudget --budget linux-arm64=33_100_000_000 -- python -m unittest discover -s tests
```

Counter availability on GitHub-hosted runners tested in December 2026:

| Runner | Counts instructions? |
|---|---|
| `ubuntu-26.04-arm`, `ubuntu-24.04-arm`, `ubuntu-22.04-arm` | Yes, after the `sysctl` step |
| `windows-11-arm`, `windows-11-vs2026-arm` | Yes, with the [helper](#windows) |
| `ubuntu-26.04`, `ubuntu-latest` | Only on some hosts |
| `ubuntu-24.04`, `ubuntu-22.04`, `ubuntu-slim`, x64 Windows, every Mac | No |
