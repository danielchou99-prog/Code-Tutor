"""Batch runner that executes INSIDE the compiler container, never on the host.

It starts as root (with only SETUID and SETGID), reads every input from its own
stdin and keeps them in memory, which the submitted program cannot inspect. The
compiler and the program run as nobody and only ever see the current input.

The host passes this file to `python3 -I -c`, so it must stay self-contained and
use the standard library only.
"""

import json
import os
import resource
import shutil
import subprocess
import sys
import time

SANDBOX_ID = 65534
JUDGE_DIR = "/tmp/judge"  # owned by root: the program cannot add, replace or remove files
BUILD_DIR = "/tmp/build"
WORK_DIR = "/tmp/work"
SHARED_WRITABLE_DIRS = ("/tmp", "/dev/shm", "/dev/mqueue")
CHILD_ENVIRONMENT = {
    "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "HOME": WORK_DIR,
}


def as_sandbox_user(action):
    """Run `action` in a forked child that has permanently given up root."""
    child = os.fork()
    if child == 0:
        status = 1
        try:
            os.setgroups([])
            os.setgid(SANDBOX_ID)
            os.setuid(SANDBOX_ID)
            action()
            status = 0
        finally:
            os._exit(status)
    if os.waitpid(child, 0)[1] != 0:
        raise RuntimeError("The sandbox housekeeping step failed.")


def kill_sandbox_processes():
    def kill():
        try:
            os.kill(-1, 9)  # every process this user may signal, i.e. only its own
        except ProcessLookupError:
            pass

    as_sandbox_user(kill)


def make_sandbox_directory(path):
    # Created by the sandbox user itself: root has no right to hand files over.
    as_sandbox_user(lambda: os.mkdir(path))


def remove_owned_entries(directory):
    try:
        entries = list(os.scandir(directory))
    except FileNotFoundError:
        return
    for entry in entries:
        if entry.stat(follow_symlinks=False).st_uid != SANDBOX_ID:
            continue
        # chmod and rm cope with trees of any depth and directories without permissions.
        if entry.is_dir(follow_symlinks=False):
            subprocess.run(["chmod", "-R", "u+rwX", "--", entry.path], check=True, capture_output=True)
        subprocess.run(["rm", "-rf", "--", entry.path], check=True, capture_output=True)


def reset_sandbox():
    """Leave nothing behind that the next run could read."""
    kill_sandbox_processes()

    def clean():
        for directory in SHARED_WRITABLE_DIRS:
            remove_owned_entries(directory)
        subprocess.run(["ipcrm", "--all"], check=True, capture_output=True)

    as_sandbox_user(clean)
    make_sandbox_directory(WORK_DIR)


def create_file(name, mode, content=b""):
    path = os.path.join(JUDGE_DIR, name)
    if os.path.lexists(path):
        os.unlink(path)
    with open(path, "xb") as handle:
        handle.write(content)
    os.chmod(path, mode)
    return path


def run_as_sandbox_user(command, *, timeout, stdin, stdout, stderr, file_size_limit=None):
    """Return the exit code, or None when the wall-clock limit was reached."""

    def limit_file_size():
        resource.setrlimit(resource.RLIMIT_FSIZE, (file_size_limit, file_size_limit))

    process = subprocess.Popen(
        command,
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        cwd=WORK_DIR,
        env=CHILD_ENVIRONMENT,
        user=SANDBOX_ID,
        group=SANDBOX_ID,
        extra_groups=[],
        preexec_fn=limit_file_size if file_size_limit else None,
    )
    try:
        return process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_sandbox_processes()
        process.wait()
        return None


def read_limited(path, limit):
    with open(path, "rb") as handle:
        return handle.read(limit).decode("utf-8", errors="replace")


def compile_program(language, timeout, output_limit):
    """Return the run command, or the compiler's complaint."""
    make_sandbox_directory(BUILD_DIR)
    log = create_file("compile.log", 0o600)
    if language == "python":
        command = f"PYTHONPYCACHEPREFIX={BUILD_DIR}/pycache python3 -m py_compile /source/*.py"
    else:
        command = f"g++ /source/*.cpp -std=c++20 -O2 -pipe -Wall -Wextra -o {BUILD_DIR}/program"
    with open(log, "wb") as errors:
        exit_code = run_as_sandbox_user(
            ["bash", "-c", command],
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=errors,
        )
    if exit_code != 0:
        message = read_limited(log, output_limit)
        if exit_code is None:
            message = f"Compilation exceeded the time limit.\n{message}"
        return None, (exit_code if exit_code is not None else 124, message)
    if language == "python":
        return ["python3", "-B", "/source/main.py"], None

    program = os.path.join(JUDGE_DIR, "program")
    source = os.open(os.path.join(BUILD_DIR, "program"), os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(source, "rb") as built, open(program, "xb") as copy:
        shutil.copyfileobj(built, copy)
    os.chmod(program, 0o755)
    return [program], None


def run_case(command, stdin_text, *, timeout, output_limit, memory_limit_kb):
    reset_sandbox()
    stdin_path = create_file("stdin", 0o444, stdin_text.encode("utf-8"))
    stdout_path = create_file("stdout", 0o666)
    stderr_path = create_file("stderr", 0o666)
    memory_path = os.path.join(WORK_DIR, ".memory")

    with open(stdin_path, "rb") as stdin, open(stdout_path, "wb") as stdout, open(stderr_path, "wb") as stderr:
        started = time.perf_counter()
        exit_code = run_as_sandbox_user(
            ["/usr/bin/time", "-f", "%M", "-o", memory_path, *command],
            timeout=timeout,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            file_size_limit=output_limit * 16,
        )
        duration_ms = round((time.perf_counter() - started) * 1000)
    # The program's children may still be writing; stop them before reading anything.
    kill_sandbox_processes()

    try:
        descriptor = os.open(memory_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as handle:
            last_line = handle.read(4096).decode("ascii", errors="ignore").strip().splitlines()[-1]
        peak_memory_kb = int(last_line)
    except (OSError, ValueError, IndexError, TypeError):
        peak_memory_kb = 0

    truncated = max(os.path.getsize(stdout_path), os.path.getsize(stderr_path)) > output_limit
    if exit_code is None:
        status = "timeout"
    elif exit_code == 137 or peak_memory_kb > memory_limit_kb:
        status = "memory_limit"
    elif truncated:
        status = "output_limit"
    elif exit_code == 0:
        status = "accepted"
    else:
        status = "runtime_error"
    return {
        "status": status,
        "exit_code": exit_code,
        "truncated": truncated,
        "peak_memory_kb": peak_memory_kb,
        "duration_ms": duration_ms,
        "stdout": read_limited(stdout_path, output_limit),
        "stderr": read_limited(stderr_path, output_limit),
    }


def main():
    job = json.loads(sys.stdin.buffer.read())
    os.umask(0o022)
    os.mkdir(JUDGE_DIR)
    make_sandbox_directory(WORK_DIR)

    command, failure = compile_program(job["language"], job["compile_timeout"], job["output_limit"])
    if failure:
        report = {"compile_error": {"exit_code": failure[0], "stderr": failure[1]}, "results": []}
    else:
        report = {
            "compile_error": None,
            "results": [
                run_case(
                    command,
                    stdin_text,
                    timeout=job["run_timeout"],
                    output_limit=job["output_limit"],
                    memory_limit_kb=job["memory_limit_kb"],
                )
                for stdin_text in job["inputs"]
            ],
        }
    json.dump(report, sys.stdout)


if __name__ == "__main__":
    main()
