from collections.abc import Iterator
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from ..ai_connections import (
    AiConnectionService,
    AiProviderAccessDenied,
    AiProviderUnavailable,
    AiStorageUnavailable,
    InvalidProviderKey,
)
from ..ai_quota import TAIPEI, next_reset
from ..ai_tutor import (
    AiConnectionRequired,
    AiPlatformBusy,
    AiProviderRateLimited,
    AiQuotaExhausted,
    AiRequestTooLarge,
    AiTutorBusy,
    AiTutorService,
    TutorPrompt,
)
from ..auth import AuthenticatedUser, get_current_user
from ..dependencies import get_ai_connection_service, get_ai_tutor_service
from ..models import (
    AiConnectionRequest,
    AiConnectionStatusResponse,
    AiQuotaResponse,
    AiTutorRequest,
)

router = APIRouter()


class TutorStreamingResponse(StreamingResponse):
    """Closes the reply stream however the response ends, including a client that left early."""

    def __init__(self, stream: Iterator[str], **kwargs: Any) -> None:
        super().__init__(stream, **kwargs)
        self.reply_stream = stream

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            close = getattr(self.reply_stream, "close", None)
            if callable(close):
                close()


def ai_connection_response(connection: object) -> AiConnectionStatusResponse:
    return AiConnectionStatusResponse(
        connected=bool(getattr(connection, "connected")),
        provider="groq",
        key_last_four=getattr(connection, "key_last_four"),
        updated_at=getattr(connection, "updated_at"),
    )


@router.get("/api/ai/connection", response_model=AiConnectionStatusResponse)
async def get_ai_connection(
    user: AuthenticatedUser = Depends(get_current_user),
    service: AiConnectionService = Depends(get_ai_connection_service),
) -> AiConnectionStatusResponse:
    try:
        connection = await run_in_threadpool(service.status, user)
    except AiStorageUnavailable as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="AI connection storage is temporarily unavailable.",
        ) from error
    return ai_connection_response(connection)


@router.put("/api/ai/connection", response_model=AiConnectionStatusResponse)
async def connect_ai(
    payload: AiConnectionRequest,
    user: AuthenticatedUser = Depends(get_current_user),
    service: AiConnectionService = Depends(get_ai_connection_service),
) -> AiConnectionStatusResponse:
    try:
        connection = await run_in_threadpool(service.connect, user, payload.api_key)
    except InvalidProviderKey as error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Groq rejected this API key. Check the key and try again.",
        ) from error
    except AiProviderAccessDenied as error:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Groq denied access from this network or account. Check your network and Groq permissions.",
        ) from error
    except AiProviderUnavailable as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Groq is temporarily unavailable. Try again later.",
        ) from error
    except AiStorageUnavailable as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="AI connection storage is temporarily unavailable.",
        ) from error
    return ai_connection_response(connection)


@router.delete("/api/ai/connection", response_model=AiConnectionStatusResponse)
async def remove_ai_connection(
    user: AuthenticatedUser = Depends(get_current_user),
    service: AiConnectionService = Depends(get_ai_connection_service),
) -> AiConnectionStatusResponse:
    try:
        await run_in_threadpool(service.remove, user)
    except AiStorageUnavailable as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="AI connection storage is temporarily unavailable.",
        ) from error
    return AiConnectionStatusResponse(connected=False)


@router.get("/api/ai/quota", response_model=AiQuotaResponse)
async def get_ai_quota(
    user: AuthenticatedUser = Depends(get_current_user),
    service: AiTutorService = Depends(get_ai_tutor_service),
) -> AiQuotaResponse:
    quota = await run_in_threadpool(service.quota_remaining, user)
    if quota is None or service.platform is None:
        return AiQuotaResponse(platform_available=False)
    return AiQuotaResponse(
        platform_available=True,
        remaining=min(quota.user_remaining, quota.global_remaining),
        daily_limit=service.platform.quota.user_limit,
        site_exhausted=quota.global_remaining == 0 and quota.user_remaining > 0,
        reset_at=next_reset().isoformat(),
    )


@router.post("/api/ai/tutor")
async def start_ai_tutor(
    payload: AiTutorRequest,
    user: AuthenticatedUser = Depends(get_current_user),
    service: AiTutorService = Depends(get_ai_tutor_service),
) -> StreamingResponse:
    if payload.action == "ask" and not payload.question.strip():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Enter a question before sending it to AI Tutor.",
        )
    prompt = TutorPrompt(
        action=payload.action,
        code=payload.code,
        error_output=payload.error_output,
        question=payload.question.strip(),
        language=payload.language,
        programming_language=payload.programming_language,
        judge_summary=payload.judge_summary.model_dump() if payload.judge_summary else None,
        mode=payload.mode,
        history=tuple((message.role, message.content) for message in payload.history),
        problem_id=payload.problem_id,
    )
    try:
        stream = await run_in_threadpool(service.start, user, prompt)
    except AiConnectionRequired as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Connect Groq in Settings before using AI Tutor.",
        ) from error
    except AiTutorBusy as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Another AI Tutor response is already in progress.",
        ) from error
    except InvalidProviderKey as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The saved Groq API key is no longer valid. Reconnect it in Settings.",
        ) from error
    except AiProviderAccessDenied as error:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Groq denied access from this network or account.",
        ) from error
    except AiQuotaExhausted as error:
        seconds_left = max(int((next_reset() - datetime.now(TAIPEI)).total_seconds()), 1)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=(
                "The site's free AI requests for today are used up."
                if error.site_wide
                else "You have used today's free AI requests."
            )
            + " They reset at 00:00 Taiwan time, or connect your own Groq key in Settings.",
            headers={
                "Retry-After": str(seconds_left),
                "X-AI-Error": "site_quota_exhausted" if error.site_wide else "quota_exhausted",
                "X-AI-Quota-Remaining": "0",
            },
        ) from error
    except AiPlatformBusy as error:
        headers = {"X-AI-Error": "platform_busy"}
        if error.retry_after_seconds is not None:
            headers["Retry-After"] = str(error.retry_after_seconds)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The free AI service is busy. This request was not counted; try again shortly.",
            headers=headers,
        ) from error
    except AiRequestTooLarge as error:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail="The request is too long for the AI. Clear the chat or shorten the code and try again.",
        ) from error
    except AiProviderRateLimited as error:
        headers = (
            {"Retry-After": str(error.retry_after_seconds)}
            if error.retry_after_seconds is not None
            else None
        )
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Your Groq free-plan limit has been reached. Try again later.",
            headers=headers,
        ) from error
    except (AiProviderUnavailable, AiStorageUnavailable) as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="AI Tutor is temporarily unavailable. Try again later.",
        ) from error

    headers = {
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    key_source = getattr(stream, "key_source", None)
    if key_source:
        headers["X-AI-Key-Source"] = key_source
        headers["X-AI-Quota-Remaining"] = str(getattr(stream, "quota_remaining", 0) or 0)
    return TutorStreamingResponse(stream, media_type="text/plain; charset=utf-8", headers=headers)
