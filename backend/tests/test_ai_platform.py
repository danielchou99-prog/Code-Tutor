"""The free platform quota: one test per row of plan/ai-platform-quota.md."""

from dataclasses import replace
from datetime import datetime, timezone
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app import container
from app.ai_connections import AiProviderUnavailable, InvalidProviderKey
from app.ai_platform import PlatformAi, PlatformProvider
from app.ai_quota import (
    AiQuotaUnavailable,
    QuotaDecision,
    QuotaRemaining,
    SupabaseAiQuotaStore,
    next_reset,
)
from app.ai_tutor import (
    AiConnectionRequired,
    AiPlatformBusy,
    AiProviderRateLimited,
    AiQuotaExhausted,
    AiRequestTooLarge,
    AiTutorService,
    CloudflareTutorProvider,
    GroqTutorProvider,
    TutorPrompt,
)
from app.auth import AuthenticatedUser
from app.main import app, get_ai_tutor_service

USER = AuthenticatedUser(user_id="user-123", access_token="token")
PROMPT = TutorPrompt(action="ask", code="", error_output="", question="hi", language="en")


class FakeQuota:
    user_limit = 5

    def __init__(self, user_used: int = 0, global_used: int = 0, broken: bool = False) -> None:
        self.user_used = user_used
        self.global_used = global_used
        self.broken = broken
        self.refunds: list[str] = []

    def consume(self, user_id: str) -> QuotaDecision:
        if self.broken:
            raise AiQuotaUnavailable("no migration")
        allowed = self.user_used < 5 and self.global_used < 90
        if allowed:
            self.user_used += 1
            self.global_used += 1
        return QuotaDecision(allowed, "2026-12-13", 5 - self.user_used, 90 - self.global_used)

    def refund(self, user_id: str, usage_date: str) -> None:
        self.refunds.append(usage_date)
        self.user_used -= 1
        self.global_used -= 1

    def remaining(self, user_id: str) -> QuotaRemaining:
        if self.broken:
            raise AiQuotaUnavailable("no migration")
        return QuotaRemaining(5 - self.user_used, 90 - self.global_used)


class ScriptedProvider:
    """Replies with chunks, or raises; an Exception inside chunks breaks the stream there."""

    def __init__(self, *chunks: object, error: Exception | None = None) -> None:
        self.chunks = chunks
        self.error = error
        self.keys: list[str] = []

    def start_stream(self, api_key, messages, max_completion_tokens=None):
        self.keys.append(api_key)
        if self.error is not None:
            raise self.error

        def stream():
            for chunk in self.chunks:
                if isinstance(chunk, Exception):
                    raise chunk
                yield chunk

        return stream()


class Keys:
    def __init__(self, own_key: bool) -> None:
        self.own_key = own_key

    def get_encrypted_key(self, user):
        return "encrypted" if self.own_key else None

    def decrypt(self, value):
        return "own-key"


def build(quota=None, groq=None, cloudflare=None, own_key=False, platform=True):
    quota = quota or FakeQuota()
    groq = groq or ScriptedProvider("from groq")
    cloudflare = cloudflare or ScriptedProvider("from cloudflare")
    own = ScriptedProvider("from own key")
    keys = Keys(own_key)
    service = AiTutorService(
        keys,
        keys,
        own,
        platform=PlatformAi(
            quota,
            [
                PlatformProvider("Groq", groq, "platform-groq"),
                PlatformProvider("Cloudflare", cloudflare, "platform-cloudflare"),
            ],
        )
        if platform
        else None,
    )
    return service, quota, groq, cloudflare, own


def test_quota_left_uses_groq_and_counts_one() -> None:
    service, quota, groq, cloudflare, own = build(own_key=True)

    reply = service.start(USER, PROMPT)

    assert (reply.key_source, reply.quota_remaining) == ("platform", 4)
    assert list(reply) == ["from groq"]
    assert groq.keys == ["platform-groq"]
    assert cloudflare.keys == [] and own.keys == []
    assert (quota.user_used, quota.refunds) == (1, [])


@pytest.mark.parametrize(
    "groq",
    [
        ScriptedProvider(error=AiProviderRateLimited(7)),
        ScriptedProvider(error=AiProviderUnavailable("down")),
        ScriptedProvider(error=InvalidProviderKey("bad")),
        ScriptedProvider(error=AiRequestTooLarge("big")),
        ScriptedProvider(),
        ScriptedProvider(httpx.ReadTimeout("slow")),
    ],
    ids=["busy", "down", "bad-key", "too-large", "empty-reply", "breaks-before-text"],
)
def test_cloudflare_takes_over_and_the_request_counts_once(groq) -> None:
    service, quota, _, cloudflare, _ = build(groq=groq)

    reply = service.start(USER, PROMPT)

    assert list(reply) == ["from cloudflare"]
    assert cloudflare.keys == ["platform-cloudflare"]
    assert (quota.user_used, quota.refunds) == (1, [])


def test_both_providers_failing_refunds_and_reports_busy() -> None:
    service, quota, *_ = build(
        groq=ScriptedProvider(error=AiProviderRateLimited(30)),
        cloudflare=ScriptedProvider(error=AiProviderRateLimited(12)),
    )

    with pytest.raises(AiPlatformBusy) as caught:
        service.start(USER, PROMPT)

    assert caught.value.retry_after_seconds == 12
    assert (quota.user_used, quota.global_used) == (0, 0)
    assert quota.refunds == ["2026-12-13"]
    # The lock was released, so the next try is not reported as still in progress.
    with pytest.raises(AiPlatformBusy):
        service.start(USER, PROMPT)


def test_both_providers_failing_falls_back_to_the_own_key() -> None:
    down = ScriptedProvider(error=AiProviderUnavailable("down"))
    service, quota, *_ = build(groq=down, cloudflare=down, own_key=True)

    reply = service.start(USER, PROMPT)

    assert (reply.key_source, reply.quota_remaining) == ("user", 5)
    assert list(reply) == ["from own key"]
    assert quota.user_used == 0


def test_request_too_large_for_both_keeps_that_reason() -> None:
    large = ScriptedProvider(error=AiRequestTooLarge("big"))
    service, *_ = build(groq=large, cloudflare=large)

    with pytest.raises(AiRequestTooLarge):
        service.start(USER, PROMPT)


@pytest.mark.parametrize("used, site_wide", [((5, 5), False), ((0, 90), True)])
def test_used_up_quota_without_own_key_is_reported(used, site_wide) -> None:
    service, _, groq, *_ = build(quota=FakeQuota(*used))

    with pytest.raises(AiQuotaExhausted) as caught:
        service.start(USER, PROMPT)

    assert caught.value.site_wide is site_wide
    assert groq.keys == []


def test_used_up_quota_continues_on_the_own_key() -> None:
    service, _, groq, _, own = build(quota=FakeQuota(5, 5), own_key=True)

    reply = service.start(USER, PROMPT)

    assert (reply.key_source, reply.quota_remaining) == ("user", 0)
    assert list(reply) == ["from own key"]
    assert own.keys == ["own-key"] and groq.keys == []


@pytest.mark.parametrize(
    "setup",
    [{"platform": False}, {"quota": FakeQuota(broken=True)}],
    ids=["platform-off", "migration-missing"],
)
def test_without_a_usable_platform_only_the_own_key_works(setup) -> None:
    service, _, groq, *_ = build(own_key=True, **setup)
    reply = service.start(USER, PROMPT)
    assert reply.key_source is None
    assert list(reply) == ["from own key"]
    assert groq.keys == []

    without_key, *_ = build(**setup)
    with pytest.raises(AiConnectionRequired):
        without_key.start(USER, PROMPT)


@pytest.mark.parametrize(
    "user, prompt",
    [
        (replace(USER, is_anonymous=True), PROMPT),
        (USER, replace(PROMPT, action="test_strategy")),
    ],
    ids=["anonymous-account", "admin-tool"],
)
def test_anonymous_accounts_and_admin_tools_never_spend_the_quota(user, prompt) -> None:
    service, quota, groq, *_ = build()

    with pytest.raises(AiConnectionRequired):
        service.start(user, prompt)

    assert quota.user_used == 0 and groq.keys == []


def test_a_reply_that_breaks_after_text_started_is_still_counted() -> None:
    service, quota, _, cloudflare, _ = build(groq=ScriptedProvider("half", httpx.ReadError("cut")))
    reply = service.start(USER, PROMPT)

    assert next(reply) == "half"
    with pytest.raises(httpx.ReadError):
        next(reply)

    assert (quota.user_used, quota.refunds) == (1, [])
    assert cloudflare.keys == []


def test_stopping_a_reply_counts_it_and_releases_the_lock() -> None:
    service, quota, *_ = build()

    service.start(USER, PROMPT).close()
    reply = service.start(USER, PROMPT)

    assert reply.quota_remaining == 3
    assert quota.refunds == []


def test_an_unexpected_error_refunds_the_request() -> None:
    service, quota, *_ = build(groq=ScriptedProvider(error=RuntimeError("bug")))

    with pytest.raises(RuntimeError):
        service.start(USER, PROMPT)

    assert quota.user_used == 0


def test_quota_store_calls_the_functions_with_the_server_key(monkeypatch) -> None:
    seen: list[tuple[str, dict, dict]] = []

    def fake_request(method, url, *, headers, json=None, timeout):
        seen.append((url.rsplit("/", 1)[1], headers, json))
        body = {"allowed": True, "usage_date": "2026-12-13", "user_remaining": 4, "global_remaining": 89}
        return httpx.Response(200, json=body, request=httpx.Request(method, url))

    monkeypatch.setattr("app.supabase_rest.secure_http_request", fake_request)
    store = SupabaseAiQuotaStore("https://example.supabase.co", "sb_secret_test", user_limit=5, global_limit=90)

    assert store.consume("user-123") == QuotaDecision(True, "2026-12-13", 4, 89)
    assert store.remaining("user-123") == QuotaRemaining(4, 89)
    store.refund("user-123", "2026-12-13")

    assert [name for name, _, _ in seen] == ["consume_ai_quota", "get_ai_quota", "refund_ai_quota"]
    assert all(headers["apikey"] == "sb_secret_test" for _, headers, _ in seen)
    assert seen[0][2] == {"p_user_id": "user-123", "p_user_limit": 5, "p_global_limit": 90}
    assert seen[2][2] == {"p_user_id": "user-123", "p_usage_date": "2026-12-13"}


def test_quota_store_reports_a_missing_migration(monkeypatch) -> None:
    monkeypatch.setattr(
        "app.supabase_rest.secure_http_request",
        lambda method, url, **kwargs: httpx.Response(
            404, json={"code": "PGRST202"}, request=httpx.Request(method, url)
        ),
    )

    with pytest.raises(AiQuotaUnavailable):
        SupabaseAiQuotaStore("https://example.supabase.co", "key").consume("user-123")


def test_quota_resets_at_midnight_in_taiwan() -> None:
    before = datetime(2026, 12, 13, 15, 59, tzinfo=timezone.utc)
    after = datetime(2026, 12, 13, 16, 1, tzinfo=timezone.utc)

    assert next_reset(before).isoformat() == "2026-12-14T00:00:00+08:00"
    assert next_reset(after).isoformat() == "2026-12-15T00:00:00+08:00"


@pytest.mark.parametrize(
    "provider, url, limit_field",
    [
        (GroqTutorProvider(), "https://api.groq.com/openai/v1/chat/completions", "max_completion_tokens"),
        (
            CloudflareTutorProvider("abc123"),
            "https://api.cloudflare.com/client/v4/accounts/abc123/ai/v1/chat/completions",
            "max_tokens",
        ),
    ],
    ids=["groq", "cloudflare"],
)
def test_each_provider_gets_its_own_request_format(monkeypatch, provider, url, limit_field) -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, content=b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n')

    monkeypatch.setattr(
        "app.ai_tutor.secure_http_client",
        lambda timeout: httpx.Client(transport=httpx.MockTransport(handler)),
    )

    assert list(provider.start_stream("secret", [], max_completion_tokens=1234)) == ["ok"]

    body = json.loads(sent[0].content)
    assert str(sent[0].url) == url
    assert body[limit_field] == 1234
    assert body["stream"] is True and body["reasoning_effort"] == "low"


class FakeVerifier:
    def verify(self, token: str) -> AuthenticatedUser:
        return USER


def call(service: AiTutorService, method: str = "post") -> httpx.Response:
    previous = app.state.token_verifier
    app.state.token_verifier = FakeVerifier()
    app.dependency_overrides[get_ai_tutor_service] = lambda: service
    headers = {"Authorization": "Bearer t", "Origin": "http://localhost:3000"}
    try:
        client = TestClient(app)
        if method == "get":
            return client.get("/api/ai/quota", headers=headers)
        return client.post(
            "/api/ai/tutor",
            json={"action": "ask", "question": "hi", "language": "en"},
            headers=headers,
        )
    finally:
        app.dependency_overrides.clear()
        app.state.token_verifier = previous


def test_endpoint_tells_the_browser_what_is_left() -> None:
    service, *_ = build()

    response = call(service)

    assert response.text == "from groq"
    assert response.headers["x-ai-key-source"] == "platform"
    assert response.headers["x-ai-quota-remaining"] == "4"
    exposed = response.headers["access-control-expose-headers"]
    assert "X-AI-Quota-Remaining" in exposed and "X-AI-Error" in exposed
    assert "platform-groq" not in repr(response.headers)


def test_endpoint_sends_no_quota_headers_when_the_platform_is_off() -> None:
    service, *_ = build(platform=False, own_key=True)

    response = call(service)

    assert response.status_code == 200
    assert "x-ai-key-source" not in response.headers


@pytest.mark.parametrize(
    "setup, status_code, code",
    [
        ({"quota": FakeQuota(5, 5)}, 429, "quota_exhausted"),
        ({"quota": FakeQuota(0, 90)}, 429, "site_quota_exhausted"),
        (
            {
                "groq": ScriptedProvider(error=AiProviderUnavailable("down")),
                "cloudflare": ScriptedProvider(error=AiProviderUnavailable("down")),
            },
            503,
            "platform_busy",
        ),
    ],
)
def test_endpoint_names_the_reason_there_is_no_reply(setup, status_code, code) -> None:
    service, *_ = build(**setup)

    response = call(service)

    assert response.status_code == status_code
    assert response.headers["x-ai-error"] == code
    if status_code == 429:
        assert 0 < int(response.headers["retry-after"]) <= 86_400


def test_quota_endpoint_reports_today() -> None:
    service, *_ = build(quota=FakeQuota(2, 40))

    body = call(service, "get").json()

    assert body["platform_available"] is True
    assert (body["remaining"], body["daily_limit"], body["site_exhausted"]) == (3, 5, False)
    assert body["reset_at"].endswith("T00:00:00+08:00")


@pytest.mark.parametrize("setup", [{"platform": False}, {"quota": FakeQuota(broken=True)}])
def test_quota_endpoint_when_the_platform_cannot_be_used(setup) -> None:
    service, *_ = build(**setup)

    assert call(service, "get").json()["platform_available"] is False


def test_platform_is_built_only_when_enabled_and_complete(monkeypatch) -> None:
    configured = replace(
        container.settings,
        supabase_url="https://example.supabase.co",
        supabase_server_key="sb_secret_test",
        ai_platform_enabled=True,
        ai_platform_groq_api_key="gsk_platform",
        cloudflare_account_id="abc",
        cloudflare_api_token="cf-token",
    )
    monkeypatch.setattr(container, "settings", configured)
    platform = container.create_ai_platform()
    assert platform is not None
    assert [candidate.name for candidate in platform.providers] == ["Groq", "Cloudflare"]
    assert "gsk_platform" not in repr(platform.providers) + repr(configured)

    for change in (
        {"ai_platform_enabled": False},
        {"supabase_server_key": None},
        {"ai_platform_groq_api_key": None, "cloudflare_api_token": None},
    ):
        monkeypatch.setattr(container, "settings", replace(configured, **change))
        assert container.create_ai_platform() is None
