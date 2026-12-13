"""The problem pack tool, run with small local programs instead of the sandbox."""

import json
from pathlib import Path
import subprocess
import sys

import pytest

from app.models import RunResponse
from app.problem_models import AdminProblem, AdminProblemSummary

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import problem_pack  # noqa: E402
from problem_pack import PackError, check_pack, import_pack, publish_pack  # noqa: E402


@pytest.fixture(autouse=True)
def few_small_tests(monkeypatch):
    # Every run starts a new interpreter; a handful is enough to exercise the flow.
    monkeypatch.setattr(problem_pack, "SMALL_TESTS", 5)


class LocalCompiler:
    """Runs every program with this interpreter; the test "C++" file is Python too."""

    def run_many(self, code, stdins, language="cpp", **limits):
        results = []
        for stdin in stdins:
            done = subprocess.run([sys.executable, "-c", code], input=stdin, capture_output=True, text=True)
            results.append(RunResponse(
                status="accepted" if done.returncode == 0 else "runtime_error",
                stdout=done.stdout, stderr=done.stderr, exit_code=done.returncode, duration_ms=5,
            ))
        return results


def text(value: str) -> dict[str, str]:
    return {"zh": value, "en": value}


PROBLEM = {
    "title": text("兩數相加"),
    "summary": text("摘要"),
    "description": [text("說明")],
    "input_format": text("兩個整數"),
    "output_format": text("和"),
    "constraints": [text("0 <= a, b <= 1000")],
    "difficulty": "easy",
    "apcs_level": 1,
    "time_limit_ms": 1000,
    "memory_limit_mb": 256,
    "tags": [{"slug": "math", "label_zh": "數學", "label_en": "Math"}],
    "samples": [{"input": "1 2\n", "output": "3\n"}],
    "groups": [
        {"name": text("小"), "condition": text("a, b <= 10"), "score_percent": 40,
         "cases": [{"strategy": "basic", "count": 2}]},
        {"name": text("大"), "condition": text("無"), "score_percent": 60,
         "cases": [{"strategy": "large_random", "count": 3}]},
    ],
    "source": {"name": "Example Set", "title": "Sum", "url": "https://example.org/1", "license": "CC BY 4.0"},
}

FILES = {
    "solution.cpp": "print(sum(map(int, input().split())))",
    "brute.py": "a, b = map(int, input().split())\nfor _ in range(b): a += 1\nprint(a)",
    "gen.py": (
        "import random\nseed, strategy, group = input(), input(), int(input())\n"
        "r = random.Random(seed)\nlimit = 10 if group < 2 else 1000\n"
        "print(r.randint(0, limit), r.randint(0, limit))"
    ),
    "validate.py": "a, b = map(int, input().split())\nraise SystemExit(0 if 0 <= a <= 1000 and 0 <= b <= 1000 else 1)",
    "validate_group.py": (
        "g = int(input())\na, b = map(int, input().split())\n"
        "raise SystemExit(0 if g != 1 or max(a, b) <= 10 else 1)"
    ),
}


def make_pack(tmp_path: Path, problem: dict | None = None, **files: str) -> Path:
    directory = tmp_path / "sum"
    directory.mkdir(exist_ok=True)
    (directory / "problem.json").write_text(json.dumps(problem or PROBLEM, ensure_ascii=False), encoding="utf-8")
    for name, source in FILES.items():
        (directory / name).write_text(files.get(name.split(".")[0], source), encoding="utf-8")
    return directory


class FakeStore:
    def __init__(self) -> None:
        self.problems: dict[str, AdminProblem] = {}
        self.versions: dict[str, list] = {}

    def list_problems(self):
        return [
            AdminProblemSummary(id=p.id, title=p.title, difficulty=p.difficulty, published=p.published, updated_at="")
            for p in self.problems.values()
        ]

    def tag_labels(self):
        return {"math": ("數學", "Mathematics")}

    def create_problem(self, content):
        problem = AdminProblem(id=f"a00{len(self.problems) + 1}", **content.model_dump())
        self.problems[problem.id] = problem
        return problem

    def save_problem(self, problem):
        self.problems[problem.id] = problem
        return problem

    def get_problem(self, problem_id):
        return self.problems[problem_id]

    def set_published(self, problem_id):
        self.problems[problem_id].published = True

    def list_generation_versions(self, problem_id):
        return self.versions.get(problem_id, [])

    def save_generation_version(self, problem_id, payload, created_by):
        self.versions.setdefault(problem_id, []).append(payload)


def test_a_good_pack_passes_with_split_scores_and_attribution(tmp_path) -> None:
    content, notes = check_pack(make_pack(tmp_path), LocalCompiler())

    assert content.published is False
    assert [case.score_points for case in content.test_groups[0].cases] == [20, 20]
    assert [case.score_points for case in content.test_groups[1].cases] == [20, 20, 20]
    assert "改自 Example Set「Sum」" in content.description[-1].zh
    assert "CC BY 4.0" in content.description[-1].en
    assert len(notes) == 2


@pytest.mark.parametrize(
    ("files", "message"),
    [
        ({"brute": "a, b = map(int, input().split())\nprint(a + b + (a != 1))"}, "兩份解答不一致"),
        ({"validate_group": "raise SystemExit(1)"}, "超出宣告的範圍"),
        ({"validate": "raise SystemExit(1)"}, "validate.py"),
    ],
)
def test_a_wrong_pack_is_rejected(tmp_path, files, message) -> None:
    with pytest.raises(PackError, match=message):
        check_pack(make_pack(tmp_path, **files), LocalCompiler())


def test_a_wrong_sample_is_rejected(tmp_path) -> None:
    problem = {**PROBLEM, "samples": [{"input": "1 2\n", "output": "4\n"}]}

    with pytest.raises(PackError, match="範例的輸出不對"):
        check_pack(make_pack(tmp_path, problem), LocalCompiler())


def test_importing_twice_updates_one_draft_and_never_a_published_problem(tmp_path) -> None:
    directory = make_pack(tmp_path)
    content, _ = check_pack(directory, LocalCompiler())
    store = FakeStore()

    assert import_pack(directory, content, store) == "新增草稿：a001"
    assert import_pack(directory, content, store) == "更新草稿：a001"
    assert list(store.problems) == ["a001"]
    assert store.problems["a001"].published is False
    assert store.problems["a001"].tags[0].label_en == "Mathematics"
    assert len(store.versions["a001"]) == 1

    assert publish_pack(directory, store) == "已發布：a001"
    assert "略過" in import_pack(directory, content, store)
    assert store.problems["a001"].published is True


def test_a_title_already_in_use_is_rejected(tmp_path) -> None:
    directory = make_pack(tmp_path)
    content, _ = check_pack(directory, LocalCompiler())
    store = FakeStore()
    store.create_problem(content)

    with pytest.raises(PackError, match="重複"):
        import_pack(directory, content, store)
