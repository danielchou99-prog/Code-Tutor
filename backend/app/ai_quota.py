"""Daily quota for the site's own AI keys, counted in Supabase."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone

from .supabase_rest import SupabaseRestClient

# Quota days follow Taiwan time, matching the database functions. No daylight saving.
TAIPEI = timezone(timedelta(hours=8))


class AiQuotaUnavailable(Exception):
    """The quota cannot be read or changed, for example before the migration has run."""


@dataclass(frozen=True)
class QuotaDecision:
    allowed: bool
    usage_date: str
    user_remaining: int
    global_remaining: int


@dataclass(frozen=True)
class QuotaRemaining:
    user_remaining: int
    global_remaining: int


def next_reset(now: datetime | None = None) -> datetime:
    today = (now or datetime.now(TAIPEI)).astimezone(TAIPEI).date()
    return datetime.combine(today + timedelta(days=1), time(), TAIPEI)


class SupabaseAiQuotaStore:
    def __init__(
        self,
        supabase_url: str,
        server_key: str,
        timeout_seconds: float = 10,
        *,
        user_limit: int = 5,
        global_limit: int = 90,
    ) -> None:
        self.user_limit = user_limit
        self.global_limit = global_limit
        self._client = SupabaseRestClient(
            supabase_url,
            server_key,
            timeout_seconds,
            error_type=AiQuotaUnavailable,
            unavailable_message="AI quota storage is unreachable.",
            rejected_message="AI quota storage rejected the request. Has the migration been run?",
        )

    def consume(self, user_id: str) -> QuotaDecision:
        data = self._call("consume_ai_quota", self._limits(user_id))
        try:
            return QuotaDecision(
                allowed=data["allowed"] is True,
                usage_date=str(data["usage_date"]),
                user_remaining=int(data["user_remaining"]),
                global_remaining=int(data["global_remaining"]),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise AiQuotaUnavailable("AI quota storage returned an unexpected result.") from error

    def refund(self, user_id: str, usage_date: str) -> None:
        self._client.request(
            "POST",
            "rpc/refund_ai_quota",
            json={"p_user_id": user_id, "p_usage_date": usage_date},
        )

    def remaining(self, user_id: str) -> QuotaRemaining:
        data = self._call("get_ai_quota", self._limits(user_id))
        try:
            return QuotaRemaining(int(data["user_remaining"]), int(data["global_remaining"]))
        except (KeyError, TypeError, ValueError) as error:
            raise AiQuotaUnavailable("AI quota storage returned an unexpected result.") from error

    def _limits(self, user_id: str) -> dict[str, object]:
        return {
            "p_user_id": user_id,
            "p_user_limit": self.user_limit,
            "p_global_limit": self.global_limit,
        }

    def _call(self, function: str, payload: dict[str, object]) -> dict:
        response = self._client.request("POST", f"rpc/{function}", json=payload)
        try:
            data = response.json()
        except ValueError as error:
            raise AiQuotaUnavailable("AI quota storage returned an unexpected result.") from error
        if not isinstance(data, dict):
            raise AiQuotaUnavailable("AI quota storage returned an unexpected result.")
        return data
