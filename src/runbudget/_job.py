"""macOS launchd job: `python -I _job.py DIRECTORY [SERVICE]`. Standard library only.

Over DIRECTORY/socket the job sends its PID, receives stdout and stderr, then reads the command, working
directory and environment. It runs the command with empty stdin and reports its exit code or startup error.

If the supervisor disconnects, the job removes DIRECTORY. Only the outermost job gets its launchd service
name so it can remove itself. The outermost supervisor removes any registered jobs left by nested runs.
"""

import json
import os
import select
import shutil
import signal
import socket
import subprocess
import sys
from pathlib import Path

directory, service = Path(sys.argv[1]), sys.argv[2:]


def stop(number, frame):
    signal.signal(number, signal.SIG_IGN)
    # Drain any pending command data to distinguish EOF from a supervisor still connected.
    while select.select([supervisor], [], [], 0)[0]:
        if not supervisor.recv(4096):
            sys.exit(128 + number)
    # The supervisor handles cleanup. Skip the finally blocks below.
    os._exit(128 + number)


def answer(ended):
    """Report the result and wait for SIGTERM or for the supervisor to disconnect."""
    supervisor.sendall(json.dumps(ended).encode() + b"\n")
    words.readline()


try:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as supervisor:
            supervisor.connect(str(directory / "socket"))
            # Once the supervisor has our PID it may signal us.
            signal.signal(signal.SIGTERM, stop)
            supervisor.sendall(json.dumps({"pid": os.getpid()}).encode() + b"\n")
            _, (stdout, stderr), _, _ = socket.recv_fds(supervisor, 1, 2)
            words = supervisor.makefile("rb")
            word = words.readline()
            # A partial command at EOF must not run, even if it is valid JSON.
            if word.endswith(b"\n"):
                spec = json.loads(word)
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
                    answer({"error": [error.errno, error.strerror, error.filename]})
                    raise
                answer({"code": command.wait()})
    finally:
        # Do not let SIGTERM interrupt the cleanup below.
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
finally:
    try:
        shutil.rmtree(directory)
    finally:
        if service:
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
            # Removing the job ends this process as well, so its outcome has no one to read it.
            subprocess.run(["launchctl", "bootout", *service])
