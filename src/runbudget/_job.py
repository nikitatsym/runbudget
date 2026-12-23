"""The launchd job runbudget runs a command in on macOS: `python -I _job.py DIRECTORY LABEL`, standard library
only.

Connects to the supervisor's socket DIRECTORY/socket, says its pid, takes the supervisor's standard output and
error, and waits for its word: "go" or "stop". On "go" it runs the command DIRECTORY/spec.json describes, with
the null device as its input, and says how it ended, or why it could not start. Without "go" it runs nothing. A
job whose supervisor went away removes DIRECTORY, and itself unless a supervisor above, which counts its
coalition too and removes it, is left.
"""

import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

directory, label = Path(sys.argv[1]), sys.argv[2]
spec = json.loads((directory / "spec.json").read_text())
# Whether the supervisor heard how the command ended, or told this job to stop.
heard = False
try:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as supervisor:
        supervisor.connect(str(directory / "socket"))
        supervisor.sendall(json.dumps({"pid": os.getpid()}).encode() + b"\n")
        _, (stdout, stderr), _, _ = socket.recv_fds(supervisor, 1, 2)
        word = supervisor.makefile("rb").readline()
        if word == b"go\n":
            try:
                command = subprocess.Popen(
                    spec["command"],
                    cwd=spec["cwd"],
                    env=spec["env"],
                    stdin=subprocess.DEVNULL,
                    stdout=stdout,
                    stderr=stderr,
                )
            except OSError as error:
                supervisor.sendall(
                    json.dumps({"error": [error.errno, error.strerror, error.filename]}).encode() + b"\n"
                )
                heard = True
                raise
            supervisor.sendall(json.dumps({"code": command.wait()}).encode() + b"\n")
        heard = word in (b"go\n", b"stop\n")
finally:
    if not heard:
        try:
            shutil.rmtree(directory)
        finally:
            if spec["outer"] == [str(directory)]:
                # Removing the job ends this process as well, so its outcome has no one to read it.
                subprocess.run(["launchctl", "bootout", f"user/{os.getuid()}/{label}"])
