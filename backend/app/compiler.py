from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from typing import Protocol, Sequence
from uuid import uuid4

from .config import Settings
from .models import ProjectSourceFile, RunResponse


COMPILE_ERROR_MARKER = "__CODE_TUTOR_COMPILE_ERROR__"
TIMEOUT_MARKER = "__CODE_TUTOR_TIMEOUT__"
TRUNCATED_MARKER = "__CODE_TUTOR_TRUNCATED__"
MEMORY_LIMIT_MARKER = "__CODE_TUTOR_MEMORY_LIMIT__"
PEAK_MEMORY_MARKER = "__CODE_TUTOR_PEAK_MEMORY_KB__="
SUPERVISOR_PATH = Path(__file__).with_name("sandbox_supervisor.py")
SUPERVISOR_MEMORY_MB = 64


class CompilerUnavailable(RuntimeError):
    """Raised when the isolated compiler service cannot be used."""


class CompilerService(Protocol):
    def is_available(self) -> bool: ...

    def run(
        self,
        code: str,
        stdin: str,
        files: Sequence[ProjectSourceFile] | None = None,
        language: str = "cpp",
        *,
        time_limit_ms: int | None = None,
        memory_limit_mb: int | None = None,
    ) -> RunResponse: ...

    def run_many(
        self,
        code: str,
        stdins: Sequence[str],
        language: str = "cpp",
        files: Sequence[ProjectSourceFile] | None = None,
        *,
        time_limit_ms: int | None = None,
        memory_limit_mb: int | None = None,
    ) -> list[RunResponse]: ...


@dataclass
class DockerCompiler:
    settings: Settings

    def is_available(self) -> bool:
        if shutil.which(self.settings.docker_binary) is None:
            return False

        try:
            completed = subprocess.run(
                [self.settings.docker_binary, "info", "--format", "{{.ServerVersion}}"],
                capture_output=True,
                check=False,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return completed.returncode == 0

    def run(
        self,
        code: str,
        stdin: str,
        files: Sequence[ProjectSourceFile] | None = None,
        language: str = "cpp",
        *,
        time_limit_ms: int | None = None,
        memory_limit_mb: int | None = None,
    ) -> RunResponse:
        if not self.is_available():
            raise CompilerUnavailable(
                "Docker Engine is unavailable. Check the Docker service and service-account permissions."
            )

        started_at = time.perf_counter()
        container_name = self._new_container_name("run")
        run_timeout = max(
            0.1,
            (time_limit_ms / 1000)
            if time_limit_ms is not None
            else self.settings.run_timeout_seconds,
        )
        with tempfile.TemporaryDirectory(prefix="code-tutor-") as temp_directory:
            source_directory = Path(temp_directory)
            source_files = (
                list(files)
                if files
                else [
                    ProjectSourceFile(
                        name="main.py" if language == "python" else "main.cpp",
                        content=code,
                    )
                ]
            )
            self._write_source_files(source_directory, source_files)

            command = self._docker_command(
                source_directory,
                language,
                container_name=container_name,
                time_limit_ms=time_limit_ms,
                memory_limit_mb=memory_limit_mb,
            )
            try:
                completed = subprocess.run(
                    command,
                    input=stdin,
                    capture_output=True,
                    check=False,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=(
                        self.settings.compile_timeout_seconds
                        + run_timeout
                        + 7
                    ),
                )
            except subprocess.TimeoutExpired as error:
                self._force_remove_container(container_name)
                raise CompilerUnavailable(
                    "The Docker compiler did not respond within the service timeout."
                ) from error
            except OSError as error:
                self._force_remove_container(container_name)
                raise CompilerUnavailable("Unable to start Docker.") from error

        duration_ms = round((time.perf_counter() - started_at) * 1000)
        return self._to_response(completed, duration_ms)

    def run_many(
        self,
        code: str,
        stdins: Sequence[str],
        language: str = "cpp",
        files: Sequence[ProjectSourceFile] | None = None,
        *,
        time_limit_ms: int | None = None,
        memory_limit_mb: int | None = None,
    ) -> list[RunResponse]:
        """Compile once, then execute one isolated process for every stdin value."""
        if not stdins:
            return []
        if len(stdins) > 200:
            raise ValueError("A compiler batch cannot exceed 200 candidate runs.")
        if not self.is_available():
            raise CompilerUnavailable(
                "Docker Engine is unavailable. Check the Docker service and service-account permissions."
            )

        run_timeout = max(
            0.1,
            (time_limit_ms / 1000)
            if time_limit_ms is not None
            else self.settings.run_timeout_seconds,
        )
        memory_limit = max(16, memory_limit_mb or 512)
        # Hidden inputs travel over stdin so they never exist as files the program can open.
        job = json.dumps(
            {
                "language": language,
                "inputs": list(stdins),
                "compile_timeout": self.settings.compile_timeout_seconds,
                "run_timeout": run_timeout,
                "output_limit": self.settings.max_output_bytes,
                "memory_limit_kb": memory_limit * 1024,
            }
        )

        started_at = time.perf_counter()
        container_name = self._new_container_name("batch")
        with tempfile.TemporaryDirectory(prefix="code-tutor-batch-") as temp_directory:
            source_directory = Path(temp_directory)
            source_files = (
                list(files)
                if files
                else [ProjectSourceFile(name="main.py" if language == "python" else "main.cpp", content=code)]
            )
            self._write_source_files(
                source_directory,
                source_files,
            )

            command = self._docker_batch_command(
                source_directory,
                container_name=container_name,
                memory_limit_mb=memory_limit,
            )
            try:
                completed = subprocess.run(
                    command,
                    input=job,
                    capture_output=True,
                    check=False,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=(
                        self.settings.compile_timeout_seconds
                        + (run_timeout + 0.5) * len(stdins)
                        + 10
                    ),
                )
            except subprocess.TimeoutExpired as error:
                self._force_remove_container(container_name)
                raise CompilerUnavailable(
                    "The Docker batch compiler did not respond within the service timeout."
                ) from error
            except OSError as error:
                self._force_remove_container(container_name)
                raise CompilerUnavailable("Unable to start Docker.") from error

        duration_ms = round((time.perf_counter() - started_at) * 1000)
        return self._to_batch_responses(completed, len(stdins), duration_ms)

    def _docker_command(
        self,
        source_directory: Path,
        language: str = "cpp",
        *,
        container_name: str | None = None,
        time_limit_ms: int | None = None,
        memory_limit_mb: int | None = None,
    ) -> list[str]:
        output_limit = self.settings.max_output_bytes
        run_timeout = max(
            0.1,
            (time_limit_ms / 1000)
            if time_limit_ms is not None
            else self.settings.run_timeout_seconds,
        )
        memory_limit = max(16, memory_limit_mb or 512)
        prepare_and_run = (
            """timeout --signal=KILL {compile_timeout}s env PYTHONPYCACHEPREFIX=/tmp/pycache python3 -m py_compile /source/*.py 2>/tmp/compile.err
compile_status=$?
if [ "$compile_status" -ne 0 ]; then
  echo {compile_error_marker} >&2
  if [ "$compile_status" -eq 124 ] || [ "$compile_status" -eq 137 ]; then
    echo "Compilation exceeded the time limit." >&2
  fi
  head -c {output_limit} /tmp/compile.err >&2
  exit 1
fi

timeout --signal=TERM --kill-after=1s {run_timeout}s /usr/bin/time -f %M -o /tmp/memory_kb python3 -B /source/main.py > /tmp/stdout 2>/tmp/stderr"""
            if language == "python"
            else """timeout --signal=KILL {compile_timeout}s g++ /source/*.cpp -std=c++20 -O2 -pipe -Wall -Wextra -o /tmp/program 2>/tmp/compile.err
compile_status=$?
if [ "$compile_status" -ne 0 ]; then
  echo {compile_error_marker} >&2
  if [ "$compile_status" -eq 124 ] || [ "$compile_status" -eq 137 ]; then
    echo "Compilation exceeded the time limit." >&2
  fi
  head -c {output_limit} /tmp/compile.err >&2
  exit 1
fi

timeout --signal=TERM --kill-after=1s {run_timeout}s /usr/bin/time -f %M -o /tmp/memory_kb /tmp/program > /tmp/stdout 2>/tmp/stderr"""
        ).format(
            compile_error_marker=COMPILE_ERROR_MARKER,
            compile_timeout=self.settings.compile_timeout_seconds,
            output_limit=output_limit,
            run_timeout=run_timeout,
        )
        script = f"""
set -u
{prepare_and_run}
run_status=$?

stdout_size=$(wc -c < /tmp/stdout)
stderr_size=$(wc -c < /tmp/stderr)
if [ "$stdout_size" -gt {output_limit} ] || [ "$stderr_size" -gt {output_limit} ]; then
  echo {TRUNCATED_MARKER} >&2
fi

head -c {output_limit} /tmp/stdout
head -c {output_limit} /tmp/stderr >&2

peak_memory_kb=$(tail -n 1 /tmp/memory_kb 2>/dev/null | tr -cd '0-9')
if [ -z "$peak_memory_kb" ]; then peak_memory_kb=0; fi
printf '\n{PEAK_MEMORY_MARKER}%s\n' "$peak_memory_kb" >&2
if [ "$run_status" -eq 124 ] || [ "$run_status" -eq 137 ]; then
  if [ "$run_status" -eq 124 ]; then
    echo {TIMEOUT_MARKER} >&2
  else
    echo {MEMORY_LIMIT_MARKER} >&2
  fi
  exit 1
fi
exit "$run_status"
""".strip()

        command = [
            self.settings.docker_binary,
            "run",
            "--rm",
            "--init",
            "-i",
            "--network",
            "none",
            "--memory",
            f"{memory_limit}m",
            "--memory-swap",
            f"{memory_limit}m",
            "--cpus",
            "0.5",
            "--pids-limit",
            "64",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--user",
            "65534:65534",
            "--tmpfs",
            "/tmp:rw,exec,nosuid,size=64m",
            "--mount",
            f"type=bind,source={source_directory.resolve()},target=/source,readonly",
            self.settings.compiler_image,
            "bash",
            "-lc",
            script,
        ]
        if container_name:
            command[3:3] = ["--name", container_name]
        return command

    def _docker_batch_command(
        self,
        source_directory: Path,
        *,
        container_name: str | None = None,
        memory_limit_mb: int | None = None,
    ) -> list[str]:
        # The supervisor holds every input in memory, so the container gets some head
        # room; the problem's own limit is enforced on each run's measured peak.
        memory_limit = max(16, memory_limit_mb or 512) + SUPERVISOR_MEMORY_MB
        command = [
            self.settings.docker_binary,
            "run",
            "--rm",
            "--init",
            "-i",
            "--network",
            "none",
            "--memory",
            f"{memory_limit}m",
            "--memory-swap",
            f"{memory_limit}m",
            "--cpus",
            "0.5",
            "--pids-limit",
            "64",
            "--read-only",
            "--cap-drop",
            "ALL",
            # Only what the supervisor needs to hand each run over to nobody.
            "--cap-add",
            "SETUID",
            "--cap-add",
            "SETGID",
            "--security-opt",
            "no-new-privileges",
            "--user",
            "0:0",
            "--tmpfs",
            "/tmp:rw,exec,nosuid,size=64m",
            "--mount",
            f"type=bind,source={source_directory.resolve()},target=/source,readonly",
            self.settings.compiler_image,
            "python3",
            "-I",
            "-c",
            SUPERVISOR_PATH.read_text(encoding="utf-8"),
        ]
        if container_name:
            command[3:3] = ["--name", container_name]
        return command

    @staticmethod
    def _new_container_name(kind: str) -> str:
        return f"code-tutor-{kind}-{uuid4().hex}"

    def _force_remove_container(self, container_name: str) -> None:
        try:
            subprocess.run(
                [self.settings.docker_binary, "rm", "-f", container_name],
                capture_output=True,
                check=False,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            pass

    @staticmethod
    def _write_source_files(
        directory: Path, source_files: Sequence[ProjectSourceFile]
    ) -> None:
        for source in source_files:
            (directory / source.name).write_text(
                source.content, encoding="utf-8", newline="\n"
            )
        if os.name != "nt":
            directory.chmod(0o755)
            for source in source_files:
                (directory / source.name).chmod(0o644)

    @staticmethod
    def _to_response(
        completed: subprocess.CompletedProcess[str], duration_ms: int
    ) -> RunResponse:
        stderr = completed.stderr
        peak_memory_kb = 0
        cleaned_lines: list[str] = []
        for line in stderr.splitlines():
            if line.startswith(PEAK_MEMORY_MARKER):
                try:
                    peak_memory_kb = max(0, int(line.removeprefix(PEAK_MEMORY_MARKER)))
                except ValueError:
                    peak_memory_kb = 0
            else:
                cleaned_lines.append(line)
        stderr = "\n".join(cleaned_lines)
        truncated = TRUNCATED_MARKER in stderr
        stderr = stderr.replace(TRUNCATED_MARKER, "").strip()

        if COMPILE_ERROR_MARKER in stderr:
            return RunResponse(
                status="compile_error",
                stderr=stderr.replace(COMPILE_ERROR_MARKER, "").strip(),
                exit_code=completed.returncode,
                duration_ms=duration_ms,
                truncated=truncated,
                peak_memory_kb=peak_memory_kb,
            )

        if TIMEOUT_MARKER in stderr:
            return RunResponse(
                status="timeout",
                stdout=completed.stdout,
                stderr=stderr.replace(TIMEOUT_MARKER, "").strip(),
                exit_code=None,
                duration_ms=duration_ms,
                truncated=truncated,
                peak_memory_kb=peak_memory_kb,
            )

        if MEMORY_LIMIT_MARKER in stderr:
            return RunResponse(
                status="memory_limit",
                stdout=completed.stdout,
                stderr=stderr.replace(MEMORY_LIMIT_MARKER, "").strip(),
                exit_code=completed.returncode,
                duration_ms=duration_ms,
                truncated=truncated,
                peak_memory_kb=peak_memory_kb,
            )

        if completed.returncode == 125:
            raise CompilerUnavailable(stderr or "Docker could not start the compiler container.")

        if truncated:
            return RunResponse(
                status="output_limit",
                stdout=completed.stdout,
                stderr=stderr,
                exit_code=completed.returncode,
                duration_ms=duration_ms,
                truncated=True,
                peak_memory_kb=peak_memory_kb,
            )

        status = "accepted" if completed.returncode == 0 else "runtime_error"
        return RunResponse(
            status=status,
            stdout=completed.stdout,
            stderr=stderr,
            exit_code=completed.returncode,
            duration_ms=duration_ms,
            truncated=truncated,
            peak_memory_kb=peak_memory_kb,
        )

    @staticmethod
    def _to_batch_responses(
        completed: subprocess.CompletedProcess[str],
        expected_count: int,
        duration_ms: int,
    ) -> list[RunResponse]:
        if completed.returncode == 125:
            raise CompilerUnavailable(completed.stderr.strip() or "Docker could not start the compiler container.")
        if completed.returncode != 0:
            raise CompilerUnavailable("The Docker batch compiler returned an incomplete result.")
        try:
            report = json.loads(completed.stdout)
            compile_error = report["compile_error"]
            if compile_error is not None:
                return [
                    RunResponse(
                        status="compile_error",
                        stderr=str(compile_error["stderr"]).strip(),
                        exit_code=compile_error["exit_code"],
                        duration_ms=max(0, round(duration_ms / expected_count)),
                    )
                    for _ in range(expected_count)
                ]
            responses = [
                RunResponse(
                    status=row["status"],
                    stdout=row["stdout"],
                    stderr=row["stderr"].strip(),
                    exit_code=row["exit_code"],
                    duration_ms=row["duration_ms"],
                    truncated=row["truncated"],
                    peak_memory_kb=row["peak_memory_kb"],
                )
                for row in report["results"]
            ]
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise CompilerUnavailable("The Docker batch compiler returned invalid data.") from error
        if len(responses) != expected_count:
            raise CompilerUnavailable("The Docker batch compiler returned an incomplete result.")
        return responses
