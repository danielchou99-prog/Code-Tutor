from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator


RunStatus = Literal[
    "accepted",
    "compile_error",
    "runtime_error",
    "timeout",
    "memory_limit",
    "output_limit",
    "service_unavailable",
    "rate_limited",
    "server_busy",
]

JudgeStatus = Literal[
    "accepted",
    "wrong_answer",
    "compile_error",
    "runtime_error",
    "timeout",
    "memory_limit",
    "output_limit",
    "service_unavailable",
    "server_busy",
    "system_error",
]


class ProjectSourceFile(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    content: str = Field(default="", max_length=65_536)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        name = value.strip()
        base_name = name.rsplit(".", 1)[0].rstrip(" .").casefold()
        windows_reserved_names = {
            "con",
            "prn",
            "aux",
            "nul",
            *(f"com{index}" for index in range(1, 10)),
            *(f"lpt{index}" for index in range(1, 10)),
        }
        if (
            name != value
            or not base_name
            or "/" in name
            or "\\" in name
            or any(character in '<>:"|?*' or ord(character) < 32 for character in name)
            or base_name in windows_reserved_names
            or not name.lower().endswith((".cpp", ".h", ".hpp", ".py"))
        ):
            raise ValueError("Use a safe .cpp, .h, .hpp, or .py file name.")
        return name


class ProjectSourcesMixin(BaseModel):
    code: str = Field(default="", max_length=65_536)
    files: list[ProjectSourceFile] = Field(default_factory=list, max_length=50)
    language: Literal["cpp", "python"] = "cpp"

    @model_validator(mode="after")
    def validate_project_sources(self) -> "ProjectSourcesMixin":
        if not self.files:
            if not self.code:
                raise ValueError("Code cannot be empty.")
            return self

        normalized_names = [source.name.casefold() for source in self.files]
        if len(normalized_names) != len(set(normalized_names)):
            raise ValueError("Project file names must be unique.")
        allowed_extensions = (".cpp", ".h", ".hpp") if self.language == "cpp" else (".py",)
        if any(not source.name.lower().endswith(allowed_extensions) for source in self.files):
            raise ValueError(f"Project files do not match the {self.language} language.")
        entry_file = "main.cpp" if self.language == "cpp" else "main.py"
        if not any(source.name.casefold() == entry_file for source in self.files):
            raise ValueError(f"A {self.language} project must contain {entry_file}.")
        if sum(len(source.content.encode("utf-8")) for source in self.files) > 262_144:
            raise ValueError("Project source files exceed the 256 KiB limit.")
        return self


class RunRequest(ProjectSourcesMixin):
    stdin: str = Field(default="", max_length=16_384)


class InteractiveStartRequest(ProjectSourcesMixin):
    type: Literal["start"]


class InteractiveInputRequest(BaseModel):
    type: Literal["input"]
    data: str = Field(max_length=4_096)


class RunResponse(BaseModel):
    status: RunStatus
    stdout: str = ""
    stderr: str = ""
    exit_code: int | None = None
    duration_ms: int = 0
    peak_memory_kb: int = 0
    truncated: bool = False


class SubmitRequest(ProjectSourcesMixin):
    pass


class JudgeGroupResult(BaseModel):
    group_order: int
    score_percent: int
    earned_score: int
    passed_cases: int
    total_cases: int
    status: Literal["passed", "failed", "not_run"]
    # Why a failed group failed. Only the kind, never any test input or output.
    failure_kind: JudgeStatus | None = None


class SubmitResponse(BaseModel):
    submission_id: str | None = None
    problem_id: str
    status: JudgeStatus
    score: int = 0
    max_score: int = 100
    passed_cases: int = 0
    total_cases: int = 0
    duration_ms: int = 0
    peak_memory_kb: int = 0
    groups: list[JudgeGroupResult] = Field(default_factory=list)
    message: str = ""


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
    compiler_available: bool


class AuthMeResponse(BaseModel):
    user_id: str
    email: str | None = None


class AiConnectionRequest(BaseModel):
    api_key: str = Field(min_length=8, max_length=256)


class AiQuotaResponse(BaseModel):
    """Today's free AI requests. `platform_available` is false when only own keys work."""

    platform_available: bool
    remaining: int = 0
    daily_limit: int = 0
    site_exhausted: bool = False
    reset_at: str | None = None


class AiConnectionStatusResponse(BaseModel):
    connected: bool
    provider: Literal["groq"] = "groq"
    key_last_four: str | None = None
    updated_at: str | None = None


class AiTutorHistoryMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=2_000)


class AiTutorRequest(BaseModel):
    action: Literal["analyze", "explain_error", "hint", "common_errors", "test_strategy", "ask"]
    code: str = Field(default="", max_length=40_000)
    error_output: str = Field(default="", max_length=8_000)
    # Larger than the chat box: problem administration sends a whole statement here.
    question: str = Field(default="", max_length=8_000)
    language: Literal["zh-Hant", "en"] = "zh-Hant"
    programming_language: Literal["cpp", "python"] = "cpp"
    judge_summary: "JudgeAiSummary | None" = None
    mode: Literal["guided", "explain", "solution"] = "guided"
    history: list[AiTutorHistoryMessage] = Field(default_factory=list, max_length=6)
    problem_id: str | None = Field(default=None, pattern=r"^(?:[0-9]{4,12}|[a-z][0-9]{3,11})$")


class JudgeAiGroupSummary(BaseModel):
    group_order: int = Field(ge=1, le=20)
    earned_score: int = Field(ge=0, le=100)
    passed_cases: int = Field(ge=0, le=500)
    total_cases: int = Field(ge=0, le=500)
    status: Literal["passed", "failed", "not_run"]


class JudgeAiSummary(BaseModel):
    status: JudgeStatus
    score: int = Field(ge=0, le=100)
    passed_cases: int = Field(ge=0, le=10_000)
    total_cases: int = Field(ge=0, le=10_000)
    duration_ms: int = Field(ge=0)
    peak_memory_kb: int = Field(default=0, ge=0)
    groups: list[JudgeAiGroupSummary] = Field(default_factory=list, max_length=20)
