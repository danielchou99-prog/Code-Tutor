"""Public problem text for the AI Tutor.

Reads with the publishable key only, so row level security decides what is
visible: published statements and samples, never hidden tests.
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import quote

import httpx

from .ai_connections import secure_http_request

logger = logging.getLogger(__name__)

# Long statements would crowd the learner's code out of the model's token budget.
MAX_STATEMENT_CHARS = 3_500
MAX_SAMPLES = 2


class SupabasePublicProblemStore:
    def __init__(self, supabase_url: str, publishable_key: str, timeout_seconds: float = 10) -> None:
        self.rest_url = f"{supabase_url.rstrip('/')}/rest/v1"
        self.publishable_key = publishable_key
        self.timeout_seconds = timeout_seconds

    def get_statement(self, problem_id: str, language: str) -> str:
        """Returns the statement as plain text, or "" when it cannot be read.

        The tutor still works without it, so failures are logged and swallowed.
        """
        encoded_id = quote(problem_id, safe="")
        try:
            problems = self._rows(
                f"problems?id=eq.{encoded_id}&published=eq.true"
                "&select=title,description,input_format,output_format,constraints_text&limit=1"
            )
            if not problems:
                return ""
            samples = self._rows(
                f"problem_samples?problem_id=eq.{encoded_id}"
                f"&select=input,output&order=sample_order&limit={MAX_SAMPLES}"
            )
        except (httpx.HTTPError, ValueError):
            logger.warning("Could not read problem %s for the AI Tutor.", problem_id, exc_info=True)
            return ""
        return format_statement(problems[0], samples, language)

    def _rows(self, path: str) -> list[dict[str, Any]]:
        headers = {"apikey": self.publishable_key}
        # Legacy anon keys are JWTs; new-style publishable keys must not be sent as a Bearer token.
        if not self.publishable_key.startswith("sb_publishable_"):
            headers["Authorization"] = f"Bearer {self.publishable_key}"
        response = secure_http_request(
            "GET",
            f"{self.rest_url}/{path}",
            headers=headers,
            timeout=self.timeout_seconds,
        )
        response.raise_for_status()
        rows = response.json()
        if not isinstance(rows, list):
            raise ValueError("Unexpected Supabase response.")
        return [row for row in rows if isinstance(row, dict)]


def format_statement(
    problem: dict[str, Any],
    samples: list[dict[str, Any]],
    language: str,
) -> str:
    key = "zh" if language == "zh-Hant" else "en"

    def text(value: object) -> str:
        if isinstance(value, list):
            return "\n".join(part for part in (text(item) for item in value) if part)
        if isinstance(value, dict):
            return str(value.get(key) or value.get("zh") or value.get("en") or "").strip()
        return ""

    sections = [
        ("Title", text(problem.get("title"))),
        ("Description", text(problem.get("description"))),
        ("Input format", text(problem.get("input_format"))),
        ("Output format", text(problem.get("output_format"))),
        ("Constraints", text(problem.get("constraints_text"))),
    ]
    for number, sample in enumerate(samples[:MAX_SAMPLES], start=1):
        sections.append((f"Sample {number} input", str(sample.get("input") or "").strip()))
        sections.append((f"Sample {number} output", str(sample.get("output") or "").strip()))
    statement = "\n\n".join(f"{label}:\n{body}" for label, body in sections if body)
    return statement[:MAX_STATEMENT_CHARS]
