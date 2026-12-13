"""Check, import and publish problem packs kept in problem-packs/<name>/.

    python scripts/problem_pack.py check  <name> ... | --all
    python scripts/problem_pack.py import <name> ... | --all
    python scripts/problem_pack.py publish <name> ...

A pack holds problem.json, solution.cpp (reference), brute.py (a second, slow
solution), gen.py, validate.py and validate_group.py. Packs hold solutions, so
they are kept out of Git. Importing always creates drafts.

gen.py reads three lines, "seed", "strategy" and "group", and prints one input.
Besides the admin page's strategies it gets "small" (group 0) for the tests that
compare the two solutions. validate.py reads an input and exits 1 to reject it.
validate_group.py reads a group number line followed by an input.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.compiler import CompilerService, DockerCompiler  # noqa: E402
from app.config import settings  # noqa: E402
from app.problem_admin import SupabaseProblemAdminStore  # noqa: E402
from app.problem_models import AdminProblem, AdminProblemContent, AdminProblemCreate  # noqa: E402
from app.scoring import outputs_match  # noqa: E402
from app.test_generation import (  # noqa: E402
    GenerateCasesRequest,
    GenerationVersionMetadata,
    GenerationVersionUpload,
    HiddenTestGenerationService,
    StoredGenerationVersion,
    TestGenerationError,
)

PACKS_DIRECTORY = Path(__file__).resolve().parents[2] / "problem-packs"
FILES = ("problem.json", "solution.cpp", "brute.py", "gen.py", "validate.py", "validate_group.py")
SMALL_TESTS = 200
STARTER_CODE = {
    "cpp": '#include <iostream>\nusing namespace std;\n\nint main() {\n    cout << "Hello, World!" << endl;\n    return 0;\n}\n',
    "python": 'print("Hello, World!")\n',
}


class PackError(RuntimeError):
    """A pack failed a check, so it must not reach the database."""


def read_pack(directory: Path) -> dict[str, str]:
    missing = [name for name in FILES if not (directory / name).is_file()]
    if missing:
        raise PackError(f"缺少檔案：{', '.join(missing)}")
    return {name: (directory / name).read_text(encoding="utf-8") for name in FILES}


def _outputs(compiler: CompilerService, source: str, inputs: list[str], language: str, label: str, **limits: int):
    """Runs one program over every input and requires every run to succeed."""
    results = []
    # The sandbox accepts at most 200 runs per batch.
    for start in range(0, len(inputs), 200):
        results.extend(compiler.run_many(source, inputs[start:start + 200], language, **limits))
    for index, result in enumerate(results):
        if result.status != "accepted" or result.truncated:
            detail = result.stderr[:300].strip() or result.status
            raise PackError(f"{label} 執行失敗（第 {index + 1} 筆）：{detail}\n輸入：{inputs[index][:300]!r}")
    return results


def _validate(compiler: CompilerService, files: dict[str, str], inputs: list[str], label: str) -> None:
    _outputs(compiler, files["validate.py"], inputs, "python", f"{label}：validate.py")


def _compare(compiler: CompilerService, files: dict[str, str], inputs: list[str], expected: list[str] | None, label: str) -> None:
    """Both solutions must agree with each other, and with `expected` when given."""
    reference = [r.stdout for r in _outputs(compiler, files["solution.cpp"], inputs, "cpp", f"{label}：solution.cpp")]
    brute = [r.stdout for r in _outputs(compiler, files["brute.py"], inputs, "python", f"{label}：brute.py")]
    for index, stdin in enumerate(inputs):
        if not outputs_match(reference[index], brute[index]):
            raise PackError(
                f"{label}：兩份解答不一致。\n輸入：{stdin[:300]!r}\n"
                f"solution.cpp：{reference[index][:200]!r}\nbrute.py：{brute[index][:200]!r}"
            )
        if expected is not None and not outputs_match(reference[index], expected[index]):
            raise PackError(
                f"{label}：第 {index + 1} 個範例的輸出不對。\n題目寫：{expected[index][:200]!r}\n"
                f"實際：{reference[index][:200]!r}"
            )


class _PackVersionStore:
    """Feeds the pack's programs to the same generation service the admin page uses."""

    def __init__(self, files: dict[str, str], version: str) -> None:
        self.stored = StoredGenerationVersion(
            metadata=GenerationVersionMetadata(
                version=version, generator_language="python", reference_language="cpp",
                has_validator=True, created_at="",
            ),
            generator_source=files["gen.py"],
            reference_source=files["solution.cpp"],
            validator_language="python",
            validator_source=files["validate.py"],
        )
        self.hashes: set[str] = set()

    def get_generation_version(self, problem_id: str, version: str) -> StoredGenerationVersion:
        return self.stored

    def existing_input_hashes(self, problem_id: str) -> set[str]:
        return self.hashes


def version_name(files: dict[str, str]) -> str:
    digest = hashlib.sha256("\0".join(files[n] for n in ("gen.py", "solution.cpp", "validate.py")).encode("utf-8"))
    return f"pack-{digest.hexdigest()[:8]}"


def _description(data: dict[str, Any]) -> list[dict[str, str]]:
    paragraphs = list(data["description"])
    source = data.get("source")
    if source:
        paragraphs.append({
            "zh": f"改自 {source['name']}「{source['title']}」（{source['url']}），已翻譯並修改。"
                  f"本題文字以 {source['license']} 授權。",
            "en": f"Adapted from {source['name']}, \"{source['title']}\" ({source['url']}); translated and changed. "
                  f"This problem's text is licensed under {source['license']}.",
        })
    return paragraphs


def check_pack(directory: Path, compiler: CompilerService) -> tuple[AdminProblemContent, list[str]]:
    """Runs every check and returns the unpublished problem with its generated tests."""
    files = read_pack(directory)
    data = json.loads(files["problem.json"])
    samples = data["samples"]
    groups = data["groups"]
    notes: list[str] = []

    sample_inputs = [sample["input"] for sample in samples]
    _validate(compiler, files, sample_inputs, "範例")
    _compare(compiler, files, sample_inputs, [sample["output"] for sample in samples], "範例")

    seeds = [f"{seed}\nsmall\n0\n" for seed in range(1, SMALL_TESTS + 1)]
    small = [r.stdout for r in _outputs(compiler, files["gen.py"], seeds, "python", "gen.py（小測資）")]
    _validate(compiler, files, small, "小測資")
    _compare(compiler, files, small, None, "小測資")
    notes.append(f"兩份解答在 {len(set(small))} 組不同的小測資上一致")

    store = _PackVersionStore(files, version_name(files))
    service = HiddenTestGenerationService(store=store, compiler=compiler)
    test_groups: list[dict[str, Any]] = []
    all_inputs: list[str] = []
    all_outputs: list[str] = []
    for order, group in enumerate(groups, start=1):
        request = GenerateCasesRequest(
            version=store.stored.metadata.version,
            count=sum(item["count"] for item in group["cases"]),
            first_seed=order * 1000,
            group_order=order,
            strategy_allocations=group["cases"],
        )
        try:
            generated = service.generate("pack", request)
        except TestGenerationError as error:
            raise PackError(f"第 {order} 組測資生成失敗：{error}") from error
        inputs = [case.input for case in generated.cases]
        _outputs(compiler, files["validate_group.py"], [f"{order}\n{text}" for text in inputs], "python",
                 f"第 {order} 組超出宣告的範圍：validate_group.py")
        store.hashes.update(case.input_sha256 for case in generated.cases)
        all_inputs.extend(inputs)
        all_outputs.extend(case.expected_output for case in generated.cases)
        test_groups.append({
            "name": group["name"],
            "condition": group["condition"],
            "score_percent": group["score_percent"],
            # Without explicit points the model splits the group's score evenly.
            "cases": [case.model_dump(exclude={"score_points"}) for case in generated.cases],
        })

    # The same limits the Judge uses, with room to spare for a slower server.
    time_limit = data["time_limit_ms"]
    timed = _outputs(compiler, files["solution.cpp"], all_inputs, "cpp", "正式測資：solution.cpp",
                     time_limit_ms=time_limit, memory_limit_mb=data["memory_limit_mb"])
    for index, result in enumerate(timed):
        if not outputs_match(result.stdout, all_outputs[index]):
            raise PackError(f"第 {index + 1} 筆正式測資的輸出不穩定。")
    slowest = max(result.duration_ms for result in timed)
    if slowest > time_limit / 2:
        raise PackError(f"參考解最慢 {slowest} ms，超過時限 {time_limit} ms 的一半。")
    largest = max(len(text.encode("utf-8")) for text in all_inputs)
    notes.append(f"{len(all_inputs)} 筆正式測資，最大輸入 {largest} bytes，參考解最慢 {slowest} ms")

    content = AdminProblemContent.model_validate({
        "title": data["title"],
        "summary": data["summary"],
        "description": _description(data),
        "input_format": data["input_format"],
        "output_format": data["output_format"],
        "constraints": data["constraints"],
        "starter_code": STARTER_CODE,
        "difficulty": data["difficulty"],
        "apcs_level": data["apcs_level"],
        "time_limit_ms": time_limit,
        "memory_limit_mb": data["memory_limit_mb"],
        # The model unpublishes incomplete problems, which makes this a completeness check.
        "published": True,
        "tags": data["tags"],
        "samples": samples,
        "test_groups": test_groups,
    })
    if not content.published:
        raise PackError("中英文欄位或標籤不完整。")
    content.published = False
    return content, notes


def _manifest(directory: Path) -> str | None:
    path = directory / "import.json"
    return json.loads(path.read_text(encoding="utf-8"))["problem_id"] if path.is_file() else None


def import_pack(directory: Path, content: AdminProblemContent, store: Any) -> str:
    """Creates or updates this pack's draft. Published problems are never touched."""
    existing = store.list_problems()
    problem_id = _manifest(directory)
    current = next((item for item in existing if item.id == problem_id), None)
    if current is not None and current.published:
        return f"略過：{problem_id} 已經發布，不覆蓋。"
    titles = {content.title.zh, content.title.en.lower()}
    for item in existing:
        if item.id != problem_id and {item.title.zh, item.title.en.lower()} & titles:
            raise PackError(f"題目名稱和現有的 {item.id} 重複。")

    # Tags are shared between problems, so keep the labels already in the database.
    labels = store.tag_labels()
    for tag in content.tags:
        if tag.slug in labels:
            tag.label_zh, tag.label_en = labels[tag.slug]

    if current is None:
        saved = store.create_problem(AdminProblemCreate(**content.model_dump()))
        action = "新增草稿"
    else:
        saved = store.save_problem(AdminProblem(id=problem_id, **content.model_dump()))
        action = "更新草稿"
    (directory / "import.json").write_text(json.dumps({"problem_id": saved.id}), encoding="utf-8")

    # Stored so the admin page can regenerate the tests later.
    files = read_pack(directory)
    version = version_name(files)
    if version not in {item.version for item in store.list_generation_versions(saved.id)}:
        store.save_generation_version(saved.id, GenerationVersionUpload(
            version=version,
            generator={"language": "python", "source": files["gen.py"]},
            reference_solution={"language": "cpp", "source": files["solution.cpp"]},
            validator={"language": "python", "source": files["validate.py"]},
        ), None)
    return f"{action}：{saved.id}"


def publish_pack(directory: Path, store: Any) -> str:
    problem_id = _manifest(directory)
    if problem_id is None:
        raise PackError("這一題還沒匯入。")
    problem = store.get_problem(problem_id)
    complete = AdminProblem.model_validate({**problem.model_dump(), "published": True}).published
    if not complete:
        raise PackError("中英文欄位或標籤不完整，不能發布。")
    store.set_published(problem_id)
    return f"已發布：{problem_id}"


class PackStore(SupabaseProblemAdminStore):
    def tag_labels(self) -> dict[str, tuple[str, str]]:
        rows = self._request("GET", "problem_tags?select=slug,label_zh,label_en").json()
        return {row["slug"]: (row["label_zh"], row["label_en"]) for row in rows}

    def set_published(self, problem_id: str) -> None:
        self._request("PATCH", f"problems?id=eq.{problem_id}", json={"published": True}, prefer="return=minimal")


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check, import and publish problem packs.")
    parser.add_argument("command", choices=("check", "import", "publish"))
    parser.add_argument("names", nargs="*")
    parser.add_argument("--all", action="store_true", help="every pack (not for publish)")
    options = parser.parse_args(arguments)
    if options.all and options.command == "publish":
        parser.error("publish needs the pack names, one by one")
    names = sorted(p.name for p in PACKS_DIRECTORY.iterdir() if p.is_dir()) if options.all else options.names
    if not names:
        parser.error("name at least one pack, or use --all")

    store = None
    if options.command != "check":
        if not settings.supabase_url or not settings.supabase_server_key:
            parser.error("backend/.env needs the Supabase URL and server key")
        store = PackStore(settings.supabase_url, settings.supabase_server_key)
    compiler = DockerCompiler(settings)

    failed = 0
    for name in names:
        directory = PACKS_DIRECTORY / name
        try:
            if options.command == "publish":
                print(f"{name}：{publish_pack(directory, store)}")
                continue
            content, notes = check_pack(directory, compiler)
            print(f"{name}：通過（{'；'.join(notes)}）")
            if options.command == "import":
                print(f"{name}：{import_pack(directory, content, store)}")
        except Exception as error:  # one bad pack must not stop the others
            failed += 1
            print(f"{name}：失敗。{error}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
