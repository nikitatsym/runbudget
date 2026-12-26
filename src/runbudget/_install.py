"""`runbudget windows install --user USER` and `runbudget windows uninstall`, as an administrator.

The helper runs as SYSTEM, so neither it, nor the Python that runs it, nor the runbudget it is copied from may be
anything a user can change: install refuses any of them that a user other than SYSTEM, the Administrators and
TrustedInstaller may write, whose parent directories let one replace it, or that holds a link (a reparse point)
or an access entry it does not read. It packs runbudget into one file, %ProgramFiles%\\runbudget\\helper.pyz, checks
it the same way, and only then replaces the helper that runs. The scheduled task "runbudget" starts the helper at
boot and every minute it is not running, with no time limit. Whatever else that directory holds is left alone.
"""

import ctypes
import os
import stat
import subprocess
import sys
import time
import zipfile
from ctypes import wintypes as wt
from pathlib import Path
from xml.sax.saxutils import escape

import runbudget
from runbudget import _helper, _windows
from runbudget import _win32 as w
from runbudget._common import log, read_json

TASK = "runbudget"
HOME = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "runbudget"
# The files install puts in HOME: the helper, the next one until it replaces it, and the task's definition for as
# long as schtasks reads it.
_APP = "helper.pyz"
_STAGED = "helper.pyz.new"
_DEFINITION = "task.xml"
_TRUSTED = {
    "S-1-5-18",  # SYSTEM
    "S-1-5-32-544",  # Administrators
    "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464",  # TrustedInstaller
    "S-1-3-0",  # CREATOR OWNER: a placeholder, which grants nothing on the object itself
}
# Rights that let a user change a file or directory, or what a directory holds.
_WRITE = 0x2 | 0x4 | 0x10 | 0x40 | 0x100 | 0x10000 | 0x40000 | 0x80000 | 0x10000000 | 0x40000000
# Rights on a parent directory that let a user replace what it holds: delete a child, or take the directory.
_REPLACE = 0x40 | 0x10000 | 0x40000 | 0x80000 | 0x10000000 | 0x40000000
_READY_PATIENCE = 30.0
_END_PATIENCE = 30.0
_TRUSTED_INSTALL = (
    "From an administrator's PowerShell, with uv: "
    '$env:UV_PYTHON_INSTALL_DIR = "C:\\Program Files\\uv-python"; '
    '$env:UV_TOOL_DIR = "C:\\Program Files\\uv-tools"; '
    '$env:UV_TOOL_BIN_DIR = "C:\\Program Files\\uv-tools\\bin"; '
    '$env:UV_LINK_MODE = "copy"; '
    "uv tool install --managed-python runbudget; "
    '& "C:\\Program Files\\uv-tools\\bin\\runbudget.exe" windows install --user USER'
)

_LAUNCHER = """from runbudget import _helper

_helper.main()
"""

_TASK = """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>Counts instructions for the runbudget runs of {user}</Description></RegistrationInfo>
  <Triggers>
    <BootTrigger><Enabled>true</Enabled></BootTrigger>
    <TimeTrigger>
      <StartBoundary>2000-01-01T00:00:00</StartBoundary>
      <Repetition><Interval>PT1M</Interval><StopAtDurationEnd>false</StopAtDurationEnd></Repetition>
      <Enabled>true</Enabled>
    </TimeTrigger>
  </Triggers>
  <Principals><Principal id="System"><UserId>S-1-5-18</UserId><RunLevel>HighestAvailable</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>4</Priority>
    <IdleSettings><StopOnIdleEnd>false</StopOnIdleEnd><RestartOnIdle>false</RestartOnIdle></IdleSettings>
  </Settings>
  <Actions Context="System">
    <Exec><Command>{python}</Command><Arguments>{arguments}</Arguments><WorkingDirectory>{home}</WorkingDirectory></Exec>
  </Actions>
</Task>
"""


def install(user):
    """Install the helper for `user`'s runs and return the exit code."""
    if not w.IsUserAnAdmin():
        log("ERROR", "runbudget windows install: run it as an administrator")
        return runbudget.UNCHECKED
    sid = _sid(user)
    python = Path(sys.base_prefix).resolve() / "python.exe"
    source = Path(runbudget.__file__).resolve().parent
    unsafe = _writable(python.parent) + _writable(source) + _replaceable(HOME)
    if HOME.exists():
        unsafe += _untrusted(HOME, _WRITE)
    if unsafe:
        log(
            "ERROR",
            f"runbudget windows install: the helper runs as SYSTEM, so neither the Python that runs it, {python}, "
            f"nor the runbudget it is copied from, {source}, may be anything a user can change. {_TRUSTED_INSTALL}. "
            "Here other users may change, or install cannot vouch for:\n" + "\n".join(unsafe),
        )
        return runbudget.UNCHECKED
    HOME.mkdir(exist_ok=True)
    app, staged = HOME / _APP, HOME / _STAGED
    try:
        with zipfile.ZipFile(staged, "w") as archive:
            archive.writestr("__main__.py", _LAUNCHER)
            for path in source.glob("*.py"):
                archive.writestr(f"runbudget/{path.name}", path.read_bytes())
        unsafe = _replaceable(staged) + _untrusted(staged, _WRITE)
        if unsafe:
            log(
                "ERROR",
                "runbudget windows install: other users may change the helper's files:\n" + "\n".join(unsafe),
            )
            return runbudget.UNCHECKED
        _stop_helper()
        staged.replace(app)
    finally:
        staged.unlink(missing_ok=True)
    arguments = f'-I -B "{app}" --user {sid} --home "{HOME}"'
    task = _TASK.format(
        user=escape(user),
        python=escape(str(python)),
        arguments=escape(arguments, {'"': "&quot;"}),
        home=escape(str(HOME)),
    )
    definition = HOME / _DEFINITION
    definition.write_bytes(task.encode("utf-16"))
    try:
        _schtasks("/Create", "/TN", TASK, "/XML", str(definition), "/F")
    finally:
        definition.unlink()
    _schtasks("/Run", "/TN", TASK)
    deadline = time.monotonic() + _READY_PATIENCE
    while not _serving():
        if time.monotonic() > deadline:
            log(
                "ERROR",
                f"runbudget windows install: the helper did not serve in {_READY_PATIENCE:g} s; see "
                f"{HOME / _helper.LOG}",
            )
            return runbudget.UNCHECKED
        time.sleep(0.2)
    log("INFO", f"runbudget windows install: the helper counts the runs of {user} ({sid}), with {python}")
    return 0


def uninstall():
    """Remove the helper, its task, its trace and its files, and HOME unless it holds anything else, and return the
    exit code."""
    if not w.IsUserAnAdmin():
        log("ERROR", "runbudget windows uninstall: run it as an administrator")
        return runbudget.UNCHECKED
    _stop_helper()
    for name in (_APP, _STAGED, _DEFINITION, _helper.LOG):
        (HOME / name).unlink(missing_ok=True)
    kept = ""
    if HOME.exists():
        if any(HOME.iterdir()):
            kept = f"; {HOME} stays, for it holds other files"
        else:
            HOME.rmdir()
    log("INFO", f"runbudget windows uninstall: the helper, its task and its files are gone{kept}")
    return 0


def _stop_helper():
    """Remove the helper's task, wait until the helper it started has ended, and stop the helper's trace. A task
    of that name that is not the helper's is left alone, and raises."""
    if any(
        line.split(",")[0].strip('"') == f"\\{TASK}"
        for line in _schtasks("/Query", "/FO", "CSV", "/NH").splitlines()
    ):
        definition = _schtasks("/Query", "/TN", TASK, "/XML")
        if escape(str(HOME)) not in definition:
            raise RuntimeError(
                f"the scheduled task {TASK!r} does not run runbudget's helper from {HOME}; remove it first"
            )
        _schtasks("/End", "/TN", TASK)
        _schtasks("/Delete", "/TN", TASK, "/F")
    serving = HOME / _helper.SERVING
    if serving.exists():
        deadline = time.monotonic() + _END_PATIENCE
        while _serving():
            if time.monotonic() > deadline:
                raise RuntimeError(f"the runbudget helper outlived its task by {_END_PATIENCE:g} s")
            time.sleep(0.2)
        serving.unlink()
    _helper.stop_trace()


def _serving():
    """Whether the helper that HOME's serving file names runs."""
    path = HOME / _helper.SERVING
    if not path.exists():
        return False
    helper = read_json(path)
    return _windows.started(helper["pid"]) == helper["started"]


def _schtasks(*arguments):
    """What `schtasks arguments` prints, from the system's own schtasks."""
    done = subprocess.run(
        [str(Path(w.system_directory(), "schtasks.exe")), *arguments],
        capture_output=True,
        text=True,
        errors="replace",
    )
    if done.returncode:
        raise OSError(
            f"schtasks {' '.join(arguments)} failed with {done.returncode}: {(done.stderr or done.stdout).strip()}"
        )
    return done.stdout


def _sid(user):
    """The SID of the account `user`, as text."""
    sid = ctypes.create_string_buffer(256)
    size = wt.DWORD(len(sid))
    domain = ctypes.create_unicode_buffer(256)
    domain_size = wt.DWORD(len(domain))
    use = ctypes.c_int()
    w.check(
        w.LookupAccountNameW(
            None, user, sid, ctypes.byref(size), domain, ctypes.byref(domain_size), ctypes.byref(use)
        ),
        f"LookupAccountNameW({user})",
    )
    return w.sid_text(sid)


def _writable(root):
    """What under `root`, or in the directories above it, a user other than the trusted ones may change, or
    install cannot vouch for, one line each."""
    found = _replaceable(root) + _untrusted(root, _WRITE)

    def failed(error):
        raise error

    for directory, directories, files in os.walk(root, onerror=failed):
        for name in directories + files:
            path = Path(directory, name)
            if os.lstat(path).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                found.append(f"{path}: a link, whose target install does not check")
            found += _untrusted(path, _WRITE)
    return found


def _replaceable(path):
    """What in the directories above `path` lets a user other than the trusted ones replace it, one line each."""
    found = []
    for directory in path.parents:
        found += _untrusted(directory, _REPLACE)
    return found


def _untrusted(path, rights):
    """Who other than the trusted may take `rights` on `path`, or own it, and the access entries install does not
    read, one line each."""
    owner, acl, descriptor = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    failed = w.GetNamedSecurityInfoW(
        str(path),
        w.SE_FILE_OBJECT,
        w.OWNER_SECURITY_INFORMATION | w.DACL_SECURITY_INFORMATION,
        ctypes.byref(owner),
        None,
        ctypes.byref(acl),
        None,
        ctypes.byref(descriptor),
    )
    if failed:
        raise OSError(
            None, f"GetNamedSecurityInfoW({path}): {ctypes.FormatError(failed).strip()}", None, failed
        )
    try:
        found = []
        if w.sid_text(owner) not in _TRUSTED:
            found.append(f"{path}: owned by {w.sid_text(owner)}")
        if not acl:
            return found + [f"{path}: no access list, so everyone may change it"]
        for kind, flags, mask, grantee in w.aces(acl):
            if kind == w.ACCESS_DENIED_ACE_TYPE or flags & w.INHERIT_ONLY_ACE:
                continue
            if kind != w.ACCESS_ALLOWED_ACE_TYPE:
                found.append(f"{path}: an access entry of type {kind}, which install does not read")
            elif mask & rights and grantee not in _TRUSTED:
                found.append(f"{path}: {grantee} may change it (rights {mask:#x})")
        return found
    finally:
        w.LocalFree(descriptor)
