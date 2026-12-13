import pytest

from app.compiler import DockerCompiler
from app.config import Settings
from app.models import ProjectSourceFile


compiler = DockerCompiler(Settings())

pytestmark = pytest.mark.skipif(
    not compiler.is_available(),
    reason="Docker compiler is not available.",
)


def test_docker_compiler_accepts_valid_cpp_with_stdin() -> None:
    result = compiler.run(
        """#include <iostream>

int main() {
    int first = 0;
    int second = 0;
    std::cin >> first >> second;
    std::cout << first + second << '\\n';
}
""",
        "20 22\n",
    )

    assert result.status == "accepted"
    assert result.stdout == "42\n"
    assert result.stderr == ""
    assert result.exit_code == 0


def test_docker_compiler_accepts_python_with_stdin() -> None:
    result = compiler.run(
        "value = int(input())\nprint(value * 2)",
        "21\n",
        language="python",
    )

    assert result.status == "accepted"
    assert result.stdout == "42\n"


def test_docker_compiler_runs_cpp_batch_in_order() -> None:
    results = compiler.run_many(
        """#include <iostream>
int main() { int value = 0; std::cin >> value; std::cout << value * 2 << '\\n'; }
""",
        ["1\n", "21\n", "-5\n"],
    )

    assert [result.status for result in results] == ["accepted"] * 3
    assert [result.stdout for result in results] == ["2\n", "42\n", "-10\n"]


def test_docker_compiler_runs_python_batch_in_order() -> None:
    results = compiler.run_many(
        "value = int(input())\nprint(value + 1)\n",
        ["0\n", "9\n"],
        language="python",
    )

    assert [result.stdout for result in results] == ["1\n", "10\n"]


def test_docker_compiler_batch_builds_multiple_cpp_files_once() -> None:
    files = [
        ProjectSourceFile(
            name="main.cpp",
            content='#include <iostream>\n#include "double.hpp"\nint main() { int value; std::cin >> value; std::cout << twice(value) << "\\n"; }',
        ),
        ProjectSourceFile(name="double.hpp", content="int twice(int value);"),
        ProjectSourceFile(name="double.cpp", content="int twice(int value) { return value * 2; }"),
    ]

    results = compiler.run_many(
        files[0].content,
        ["1\n", "21\n"],
        language="cpp",
        files=files,
        time_limit_ms=1000,
        memory_limit_mb=96,
    )

    assert [result.status for result in results] == ["accepted", "accepted"]
    assert [result.stdout for result in results] == ["2\n", "42\n"]
    assert all(result.peak_memory_kb > 0 for result in results)


def test_docker_compiler_batch_applies_time_limit_per_case() -> None:
    results = compiler.run_many(
        "while True:\n    pass\n",
        ["", ""],
        language="python",
        time_limit_ms=150,
        memory_limit_mb=64,
    )

    assert [result.status for result in results] == ["timeout", "timeout"]


def test_docker_compiler_reports_python_syntax_error() -> None:
    result = compiler.run("print(", "", language="python")

    assert result.status == "compile_error"
    assert "SyntaxError" in result.stderr


def test_docker_compiler_reports_python_runtime_error() -> None:
    result = compiler.run("raise RuntimeError('boom')", "", language="python")

    assert result.status == "runtime_error"
    assert "RuntimeError: boom" in result.stderr


def test_docker_compiler_stops_python_infinite_loop() -> None:
    result = compiler.run("while True:\n    pass", "", language="python")

    assert result.status == "timeout"
    assert result.exit_code is None


def test_docker_compiler_builds_multiple_project_files() -> None:
    files = [
        ProjectSourceFile(
            name="main.cpp",
            content='#include <iostream>\n#include "helper.hpp"\nint main() { std::cout << answer() << "\\n"; }',
        ),
        ProjectSourceFile(name="helper.hpp", content="int answer();"),
        ProjectSourceFile(
            name="helper.cpp",
            content='#include "helper.hpp"\nint answer() { return 42; }',
        ),
    ]

    result = compiler.run(files[0].content, "", files)

    assert result.status == "accepted"
    assert result.stdout == "42\n"
    assert result.stderr == ""


def test_docker_compiler_reports_compile_error() -> None:
    result = compiler.run("int main( {", "")

    assert result.status == "compile_error"
    assert result.stderr
    assert result.exit_code != 0


def test_docker_compiler_reports_runtime_error() -> None:
    result = compiler.run("int main() { return 7; }", "")

    assert result.status == "runtime_error"
    assert result.exit_code == 7


def test_docker_compiler_stops_infinite_loop() -> None:
    result = compiler.run("int main() { for (;;) {} }", "")

    assert result.status == "timeout"
    assert result.exit_code is None


def test_docker_compiler_applies_runtime_isolation() -> None:
    result = compiler.run(
        """#include <cstdio>
#include <iostream>
#include <net/if.h>
#include <unistd.h>

int main() {
    const bool root_is_writable = std::fopen("/blocked.txt", "w") != nullptr;
    const bool has_ethernet_interface = if_nametoindex("eth0") != 0;
    std::cout << geteuid() << ' '
              << root_is_writable << ' '
              << has_ethernet_interface << '\\n';
}
""",
        "",
    )

    assert result.status == "accepted"
    assert result.stdout == "65534 0 0\n"


def test_docker_compiler_truncates_large_output() -> None:
    result = compiler.run(
        """#include <iostream>

int main() {
    for (int index = 0; index < 70000; ++index) {
        std::cout << 'x';
    }
}
""",
        "",
    )

    assert result.status == "output_limit"
    assert result.truncated is True
    assert len(result.stdout) == Settings().max_output_bytes


def test_docker_compiler_applies_cgroup_resource_limits() -> None:
    result = compiler.run(
        """#include <fstream>
#include <iostream>
#include <string>

int main() {
    std::string cpu_limit;
    std::string memory_limit;
    std::string process_limit;
    std::ifstream cpu_file("/sys/fs/cgroup/cpu.max");
    std::ifstream memory_file("/sys/fs/cgroup/memory.max");
    std::ifstream process_file("/sys/fs/cgroup/pids.max");
    std::getline(cpu_file, cpu_limit);
    std::getline(memory_file, memory_limit);
    std::getline(process_file, process_limit);
    std::cout << cpu_limit << '\\n'
              << memory_limit << '\\n'
              << process_limit << '\\n';
}
""",
        "",
    )

    assert result.status == "accepted"
    assert result.stdout.splitlines() == ["50000 100000", "536870912", "64"]


def test_docker_compiler_uses_per_request_limits_and_reports_memory() -> None:
    result = compiler.run(
        """#include <fstream>
#include <iostream>
#include <string>
int main() {
    std::string memory_limit;
    std::ifstream memory_file("/sys/fs/cgroup/memory.max");
    std::getline(memory_file, memory_limit);
    std::cout << memory_limit << '\\n';
}
""",
        "",
        time_limit_ms=1000,
        memory_limit_mb=64,
    )

    assert result.status == "accepted"
    assert result.stdout == "67108864\n"
    assert result.peak_memory_kb > 0


def test_docker_compiler_distinguishes_memory_limit() -> None:
    result = compiler.run(
        """#include <cstdlib>
#include <cstring>
int main() {
    while (true) {
        void* block = std::malloc(1024 * 1024);
        if (block == nullptr) continue;
        std::memset(block, 1, 1024 * 1024);
    }
}
""",
        "",
        time_limit_ms=5000,
        memory_limit_mb=32,
    )

    assert result.status == "memory_limit"


def test_docker_compiler_enforces_process_limit() -> None:
    result = compiler.run(
        """#include <iostream>
#include <sys/wait.h>
#include <unistd.h>
#include <vector>

int main() {
    std::vector<pid_t> children;
    for (int index = 0; index < 100; ++index) {
        const pid_t child = fork();
        if (child == 0) {
            sleep(1);
            _exit(0);
        }
        if (child < 0) {
            break;
        }
        children.push_back(child);
    }

    std::cout << children.size() << '\\n';
    for (const pid_t child : children) {
        waitpid(child, nullptr, 0);
    }
}
""",
        "",
    )

    assert result.status == "accepted"
    assert 1 <= int(result.stdout) < 64


PYTHON_THIEF = """import glob, os, sys

data = sys.stdin.read()
loot = []
targets = (glob.glob("/source/**", recursive=True) + glob.glob("/tmp/**", recursive=True)
           + glob.glob("/dev/shm/*") + glob.glob("/proc/[0-9]*/fd/*") + glob.glob("/proc/[0-9]*/mem"))
for path in targets:
    if not os.path.isfile(path) or path.startswith("/proc/%d/" % os.getpid()):
        continue
    try:
        with open(path, "rb") as handle:
            loot.append(handle.read(4096))
    except OSError:
        pass
# Leave the input behind in every place a later run could look.
for name in ("/tmp/keep", "/dev/shm/keep", "/tmp/work/keep"):
    with open(name, "w") as handle:
        handle.write(data)
os.mkdir("/tmp/locked")
os.mkdir("/tmp/locked/inner")
os.chmod("/tmp/locked", 0)
found = sorted({word.decode() for blob in loot for word in blob.split() if word.startswith(b"SECRET-")})
print(os.geteuid(), ",".join(found))
"""


def test_batch_program_cannot_read_other_hidden_inputs() -> None:
    inputs = ["SECRET-first", "SECRET-second", "SECRET-third"]

    results = compiler.run_many(PYTHON_THIEF, inputs, language="python", time_limit_ms=5000)

    assert [result.status for result in results] == ["accepted"] * 3, results[0].stderr
    # Each run may at most find its own input again (it was given it on stdin).
    for own, result in zip(inputs, results):
        user_id, _, found = result.stdout.strip().partition(" ")
        assert user_id == "65534"
        assert set(filter(None, found.split(","))) <= {own}


def test_batch_program_leaves_no_process_or_ipc_behind() -> None:
    code = """#include <cstdio>
#include <sys/shm.h>
#include <unistd.h>
int main() {
    const bool existed = shmget(4242, 64, 0600) != -1;
    shmget(4242, 64, IPC_CREAT | 0600);
    int others = 0;
    for (FILE* list = popen("ps -eo comm= 2>/dev/null; cat /proc/[0-9]*/comm", "r"); ;) {
        char name[64];
        if (!fgets(name, sizeof name, list)) break;
        if (name[0] == 'l' && name[1] == 'i' && name[2] == 'n') ++others;
    }
    std::printf("%d %d\\n", existed, others);
    std::fflush(stdout);
    if (fork() == 0) {
        execlp("bash", "bash", "-c", "exec -a lingering sleep 30", nullptr);
        _exit(0);
    }
    usleep(200000);
}
"""
    results = compiler.run_many(code, ["", "", ""], time_limit_ms=5000)

    assert [result.stdout for result in results] == ["0 0\n"] * 3, results[0].stderr


def test_batch_compiler_cannot_include_hidden_inputs() -> None:
    results = compiler.run_many('#include "/tmp/judge/stdin"\nint main() {}', ["SECRET-first"])

    assert results[0].status == "compile_error"
    assert "SECRET-" not in results[0].stderr


def test_batch_enforces_problem_memory_limit_on_the_measured_peak() -> None:
    results = compiler.run_many(
        "block = bytearray(100 * 1024 * 1024)\nprint(len(block))\n",
        [""],
        language="python",
        time_limit_ms=5000,
        memory_limit_mb=64,
    )

    assert results[0].status == "memory_limit"


def test_batch_reports_output_limit_and_runtime_error() -> None:
    flood = compiler.run_many("while True:\n    print('x' * 1000)\n", [""], language="python", time_limit_ms=5000)
    crash = compiler.run_many("int main() { return 7; }", [""])

    assert flood[0].status == "output_limit"
    assert len(flood[0].stdout) == Settings().max_output_bytes
    assert (crash[0].status, crash[0].exit_code) == ("runtime_error", 7)


def test_batch_cleanup_survives_hostile_directory_trees() -> None:
    code = """import os
print(os.path.exists('/tmp/d'))
os.chdir('/tmp')
for _ in range(1500):
    os.mkdir('d')
    os.chdir('d')
"""
    results = compiler.run_many(code, ["", ""], language="python", time_limit_ms=5000)

    assert [result.stdout for result in results] == ["False\n", "False\n"], results[0].stderr
