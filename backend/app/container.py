"""Builds the long-lived services once and attaches them to `app.state`."""

from __future__ import annotations

import logging

from fastapi import FastAPI

from .ai_connections import (
    AiConnectionService,
    FernetKeyCipher,
    GroqKeyValidator,
    SupabaseAiConnectionStore,
)
from .ai_platform import PlatformAi, PlatformProvider
from .ai_quota import SupabaseAiQuotaStore
from .ai_tutor import AiTutorService, CloudflareTutorProvider, GroqTutorProvider
from .auth import SupabaseTokenVerifier
from .config import settings
from .judge import SupabaseJudgeStore
from .problem_admin import SupabaseProblemAdminStore
from .problem_translation import GroqProblemTranslationProvider, ProblemTranslationService
from .tutor_problem import SupabasePublicProblemStore


logger = logging.getLogger(__name__)


def create_ai_platform() -> PlatformAi | None:
    if not settings.ai_platform_enabled:
        return None
    # Two providers may be tried in turn, and the browser gives up after 90 seconds.
    timeout_seconds = min(settings.ai_tutor_timeout_seconds, 30)
    providers: list[PlatformProvider] = []
    if settings.ai_platform_groq_api_key:
        providers.append(
            PlatformProvider(
                "Groq",
                GroqTutorProvider(model=settings.ai_model, timeout_seconds=timeout_seconds),
                settings.ai_platform_groq_api_key,
            )
        )
    if settings.cloudflare_account_id and settings.cloudflare_api_token:
        providers.append(
            PlatformProvider(
                "Cloudflare",
                CloudflareTutorProvider(settings.cloudflare_account_id, timeout_seconds=timeout_seconds),
                settings.cloudflare_api_token,
            )
        )
    if not (providers and settings.supabase_url and settings.supabase_server_key):
        logger.warning(
            "CODE_TUTOR_AI_PLATFORM_ENABLED is true but a provider key or the Supabase server key is missing."
        )
        return None
    quota = SupabaseAiQuotaStore(
        settings.supabase_url,
        settings.supabase_server_key,
        settings.ai_request_timeout_seconds,
        user_limit=settings.ai_daily_user_limit,
        global_limit=settings.ai_daily_global_limit,
    )
    return PlatformAi(quota, providers)


def _ai_parts() -> tuple[SupabaseAiConnectionStore, FernetKeyCipher] | None:
    if not (
        settings.supabase_url
        and settings.supabase_publishable_key
        and settings.ai_encryption_key
    ):
        return None
    try:
        cipher = FernetKeyCipher(settings.ai_encryption_key)
    except ValueError:
        return None
    store = SupabaseAiConnectionStore(
        settings.supabase_url,
        settings.supabase_publishable_key,
        settings.ai_request_timeout_seconds,
    )
    return store, cipher


def create_ai_connection_service() -> AiConnectionService | None:
    parts = _ai_parts()
    if parts is None:
        return None
    store, cipher = parts
    return AiConnectionService(
        store=store,
        cipher=cipher,
        validator=GroqKeyValidator(settings.ai_request_timeout_seconds),
    )


def create_ai_tutor_service() -> AiTutorService | None:
    parts = _ai_parts()
    if parts is None:
        return None
    store, cipher = parts
    return AiTutorService(
        store=store,
        cipher=cipher,
        provider=GroqTutorProvider(
            model=settings.ai_model,
            timeout_seconds=settings.ai_tutor_timeout_seconds,
            max_completion_tokens=settings.ai_max_completion_tokens,
        ),
        problems=SupabasePublicProblemStore(
            settings.supabase_url,
            settings.supabase_publishable_key,
            settings.ai_request_timeout_seconds,
        ),
        max_completion_tokens=settings.ai_max_completion_tokens,
        platform=create_ai_platform(),
    )


def create_problem_translation_service() -> ProblemTranslationService | None:
    parts = _ai_parts()
    if parts is None:
        return None
    store, cipher = parts
    return ProblemTranslationService(
        store=store,
        cipher=cipher,
        provider=GroqProblemTranslationProvider(
            model=settings.ai_model,
            timeout_seconds=settings.ai_tutor_timeout_seconds,
        ),
    )


def configure_app_state(app: FastAPI) -> None:
    has_server_key = bool(settings.supabase_url and settings.supabase_server_key)
    app.state.token_verifier = (
        SupabaseTokenVerifier(settings.supabase_url) if settings.supabase_url else None
    )
    app.state.judge_store = (
        SupabaseJudgeStore(
            settings.supabase_url,
            settings.supabase_server_key,
            settings.ai_request_timeout_seconds,
        )
        if has_server_key
        else None
    )
    app.state.problem_admin_store = (
        SupabaseProblemAdminStore(
            settings.supabase_url,
            settings.supabase_server_key,
            settings.ai_request_timeout_seconds,
        )
        if has_server_key
        else None
    )
    app.state.ai_connection_service = create_ai_connection_service()
    app.state.ai_tutor_service = create_ai_tutor_service()
    app.state.problem_translation_service = create_problem_translation_service()
