"""Replies paid for by the site's own free-tier keys, within a daily quota."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
import logging

from .ai_connections import AiProviderAccessDenied, AiProviderUnavailable, InvalidProviderKey
from .ai_quota import AiQuotaUnavailable, QuotaRemaining, SupabaseAiQuotaStore
from .ai_tutor import (
    AiPlatformBusy,
    AiProviderRateLimited,
    AiQuotaExhausted,
    AiRequestTooLarge,
    TutorProvider,
)

logger = logging.getLogger(__name__)

PROVIDER_FAILURES = (
    AiProviderAccessDenied,
    AiProviderRateLimited,
    AiProviderUnavailable,
    AiRequestTooLarge,
    InvalidProviderKey,
)


@dataclass(frozen=True)
class PlatformProvider:
    name: str
    provider: TutorProvider
    api_key: str = field(repr=False)


@dataclass(frozen=True)
class PlatformAttempt:
    """Either a reply stream, or the reason the platform could not provide one."""

    remaining: int
    stream: Iterator[str] | None = None
    failure: Exception | None = None


class _ResumedStream:
    """A provider stream whose first chunk has already been read."""

    def __init__(self, first: str, rest: Iterator[str]) -> None:
        self._first: list[str] = [first]
        self._rest = rest

    def __iter__(self) -> "_ResumedStream":
        return self

    def __next__(self) -> str:
        if self._first:
            return self._first.pop()
        return next(self._rest)

    def close(self) -> None:
        self._first.clear()
        close = getattr(self._rest, "close", None)
        if callable(close):
            close()


def _wait_for_first_chunk(stream: Iterator[str]) -> Iterator[str]:
    # A provider can accept a request and still send nothing. Only real text
    # counts as a reply, so such a request is retried or refunded.
    try:
        first = next(stream)
    except StopIteration as error:
        raise AiProviderUnavailable("The AI provider sent an empty reply.") from error
    except Exception as error:
        raise AiProviderUnavailable("The AI provider reply broke off before it started.") from error
    return _ResumedStream(first, stream)


class PlatformAi:
    def __init__(self, quota: SupabaseAiQuotaStore, providers: list[PlatformProvider]) -> None:
        self.quota = quota
        self.providers = providers

    def attempt(
        self,
        user_id: str,
        messages: list[dict[str, str]],
        max_completion_tokens: int,
    ) -> PlatformAttempt | None:
        """Returns None when the quota cannot be used, so only the user's own key applies."""
        try:
            decision = self.quota.consume(user_id)
        except AiQuotaUnavailable as error:
            logger.warning("Platform AI quota is unavailable: %s", error)
            return None

        remaining = min(decision.user_remaining, decision.global_remaining)
        if not decision.allowed:
            site_wide = decision.user_remaining > 0
            return PlatformAttempt(remaining=0, failure=AiQuotaExhausted(site_wide))

        try:
            stream, failures = self._first_working_stream(messages, max_completion_tokens)
        except BaseException:
            self._refund(user_id, decision.usage_date)
            raise
        if stream is not None:
            return PlatformAttempt(remaining=remaining, stream=stream)

        self._refund(user_id, decision.usage_date)
        return PlatformAttempt(remaining=remaining + 1, failure=_combined_failure(failures))

    def remaining(self, user_id: str) -> QuotaRemaining | None:
        try:
            return self.quota.remaining(user_id)
        except AiQuotaUnavailable as error:
            logger.warning("Platform AI quota is unavailable: %s", error)
            return None

    def _first_working_stream(
        self, messages: list[dict[str, str]], max_completion_tokens: int
    ) -> tuple[Iterator[str] | None, list[Exception]]:
        failures: list[Exception] = []
        for candidate in self.providers:
            try:
                stream = candidate.provider.start_stream(
                    candidate.api_key, messages, max_completion_tokens=max_completion_tokens
                )
                return _wait_for_first_chunk(stream), failures
            except PROVIDER_FAILURES as error:
                logger.warning("Platform AI provider %s failed: %s", candidate.name, type(error).__name__)
                failures.append(error)
        return None, failures

    def _refund(self, user_id: str, usage_date: str) -> None:
        try:
            self.quota.refund(user_id, usage_date)
        except AiQuotaUnavailable as error:
            logger.warning("Could not refund a platform AI request: %s", error)


def _combined_failure(failures: list[Exception]) -> Exception:
    if failures and all(isinstance(failure, AiRequestTooLarge) for failure in failures):
        return failures[-1]
    waits = [
        failure.retry_after_seconds
        for failure in failures
        if isinstance(failure, AiProviderRateLimited) and failure.retry_after_seconds is not None
    ]
    return AiPlatformBusy(min(waits) if waits else None)
