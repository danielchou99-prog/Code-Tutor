import json
import subprocess
import os
from pathlib import Path

import pytest

from app.compiler import (
    COMPILE_ERROR_MARKER,
    SUPERVISOR_PATH,
    TIMEOUT_MARKER,
    TRUNCATED_MARKER,
    CompilerUnavailable,
    DockerCompiler,
)
from app.config import Settings
from app.models import ProjectSourceFile


def compiler() -> DockerCompiler:
    return DockerCompiler(Settings())


def batch_report(*rows: dict[str, object]) -> subprocess.CompletedProcess[str]:
    results = [
        {"status": "accepted", "stdout": "", "stderr": "", "exit_code": 0, "truncated": False, "peak_memory_kb": 0, "duration_ms": 1, **row}
        for row in rows
    ]
    return subprocess.CompletedProcess([], 0, stdout=json.dumps({"compile_error": None, "results": results}), stderr="")


def test_batch_response_parser_preserves_order_and_status() -> None:
    completed = batch_report(
        {"stdout": "first\n", "peak_memory_kb": 1200, "duration_ms": 7},
        {"status": "runtime_error", "exit_code": 1, "stderr": "bad input\n", "peak_memory_kb": 2400},
    )

    results = compiler()._to_batch_responses(completed, 2, 100)

    assert [result.status for result in results] == ["accepted", "runtime_error"]
    assert results[0].stdout == "first\n"
    assert results[0].duration_ms == 7
    assert results[1].stderr == "bad input"
    assert [result.peak_memory_kb for result in results] == [1200, 2400]


def test_batch_response_parser_repeats_compile_error_for_every_case() -> None:
    report = {"compile_error": {"exit_code": 1, "stderr": "main.cpp: error\n"}, "results": []}
    completed = subprocess.CompletedProcess([], 0, stdout=json.dumps(report), stderr="")

    results = compiler()._to_batch_responses(completed, 2, 100)

    assert [result.status for result in results] == ["compile_error"] * 2
    assert results[0].stderr == "main.cpp: error"


@pytest.mark.parametrize(
    "completed",
    [
        subprocess.CompletedProcess([], 137, stdout="", stderr=""),
        subprocess.CompletedProcess([], 0, stdout="not json", stderr=""),
        subprocess.CompletedProcess([], 0, stdout='{"compile_error": null, "results": []}', stderr=""),
    ],
)
def test_batch_response_parser_rejects_incomplete_reports(completed) -> None:
    with pytest.raises(CompilerUnavailable):
        compiler()._to_batch_responses(completed, 1, 100)


def test_maps_successful_process_to_accepted() -> None:
    completed = subprocess.CompletedProcess([], 0, stdout="42\n", stderr="")

    result = compiler()._to_response(completed, 50)

    assert result.status == "accepted"
    assert result.stdout == "42\n"
    assert result.exit_code == 0


def test_maps_compile_error_and_removes_internal_marker() -> None:
    completed = subprocess.CompletedProcess(
        [], 1, stdout="", stderr=f"{COMPILE_ERROR_MARKER}\nmain.cpp:1: error"
    )

    result = compiler()._to_response(completed, 60)

    assert result.status == "compile_error"
    assert result.stderr == "main.cpp:1: error"
    assert COMPILE_ERROR_MARKER not in result.stderr


def test_maps_timeout_and_output_truncation() -> None:
    completed = subprocess.CompletedProcess(
        [],
        1,
        stdout="partial",
        stderr=f"{TRUNCATED_MARKER}\n{TIMEOUT_MARKER}",
    )

    result = compiler()._to_response(completed, 3_000)

    assert result.status == "timeout"
    assert result.truncated is True
    assert result.exit_code is None


def test_docker_command_contains_sandbox_limits() -> None:
    command = compiler()._docker_command(Path("C:/temporary/source"))
    combined = " ".join(command)

    assert "--network none" in combined
    assert "-i" in command
    assert "--read-only" in command
    assert "--cap-drop ALL" in combined
    assert "no-new-privileges" in combined
    assert "--pids-limit 64" in combined
    assert "--memory 512m" in combined
    assert "timeout --signal=KILL 15s g++" in combined
    assert "code-tutor-compiler:local" in command
    assert "g++ /source/*.cpp" in combined


def test_python_docker_command_uses_python_with_same_sandbox() -> None:
    command = compiler()._docker_command(Path("C:/temporary/source"), "python")
    combined = " ".join(command)

    assert "python3 -m py_compile /source/*.py" in combined
    assert "python3 -B /source/main.py" in combined
    assert "--network none" in combined
    assert "--read-only" in command
    assert "--memory 512m" in combined
    assert "timeout --signal=KILL 15s env" in combined


def test_batch_command_runs_supervisor_with_problem_limits() -> None:
    command = compiler()._docker_batch_command(
        Path("C:/temporary/source"),
        container_name="code-tutor-batch-test",
        memory_limit_mb=96,
    )
    combined = " ".join(command[:-1])

    assert "--name code-tutor-batch-test" in combined
    assert "--init" in command
    assert "-i" in command
    assert "--network none" in combined
    assert "--read-only" in command
    assert "--cap-drop ALL --cap-add SETUID --cap-add SETGID --security-opt" in combined
    assert "--memory 160m" in combined
    assert "code-tutor-compiler:local python3 -I -c" in combined
    assert command[-1] == SUPERVISOR_PATH.read_text(encoding="utf-8")
    # Windows caps a whole command line at 32767 characters.
    assert sum(len(part) + 3 for part in command) < 30_000


def test_batch_run_never_writes_hidden_inputs_to_the_mounted_directory(monkeypatch) -> None:
    seen: dict[str, object] = {}

    def fake_run(command, **kwargs):
        source = next(part for part in command if part.startswith("type=bind,source="))
        directory = Path(source.removeprefix("type=bind,source=").split(",target=")[0])
        seen["files"] = sorted(path.name for path in directory.rglob("*"))
        seen["job"] = json.loads(kwargs["input"])
        return batch_report({})

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(DockerCompiler, "is_available", lambda self: True)

    compiler().run_many("int main() {}", ["hidden input"], time_limit_ms=1500, memory_limit_mb=64)

    assert seen["files"] == ["main.cpp"]
    assert seen["job"]["inputs"] == ["hidden input"]
    assert seen["job"]["run_timeout"] == 1.5
    assert seen["job"]["memory_limit_kb"] == 65536


def test_force_remove_container_uses_exact_name(monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)

    compiler()._force_remove_container("code-tutor-batch-exact")

    assert calls == [["docker", "rm", "-f", "code-tutor-batch-exact"]]


def test_writes_all_project_sources(tmp_path: Path) -> None:
    sources = [
        ProjectSourceFile(name="main.cpp", content='#include "helper.hpp"\nint main() {}'),
        ProjectSourceFile(name="helper.hpp", content="int helper();"),
        ProjectSourceFile(name="helper.cpp", content="int helper() { return 1; }"),
    ]

    DockerCompiler._write_source_files(tmp_path, sources)

    assert [(tmp_path / source.name).read_text(encoding="utf-8") for source in sources] == [
        '#include "helper.hpp"\nint main() {}',
        "int helper();",
        "int helper() { return 1; }",
    ]
    if os.name != "nt":
        assert tmp_path.stat().st_mode & 0o777 == 0o755
        assert all((tmp_path / source.name).stat().st_mode & 0o777 == 0o644 for source in sources)
