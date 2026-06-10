import httpx
import pytest
import respx

from toss_rebalancer.client import (
    Throttle,
    TokenManager,
    TossAuthError,
    TossClient,
    TossError,
    TossRateLimitError,
    TossValidationError,
)

from .conftest import BASE_URL, error_envelope, make_settings, no_sleep, result, token_body


def make_client(http: httpx.AsyncClient, **settings_overrides) -> TossClient:
    settings = make_settings(**settings_overrides)
    throttle = Throttle(sleep=no_sleep)
    return TossClient(settings, http, throttle=throttle, sleep=no_sleep)


async def test_token_fetched_once_and_cached():
    async with httpx.AsyncClient() as http:
        with respx.mock(base_url=BASE_URL) as mock:
            token_route = mock.post("/oauth2/token").respond(200, json=token_body())
            mock.get("/api/v1/prices").respond(200, json=result([]))

            client = make_client(http)
            await client.get("/api/v1/prices")
            await client.get("/api/v1/prices")

            assert token_route.call_count == 1


async def test_token_refreshed_after_expiry():
    clock = [0.0]
    async with httpx.AsyncClient() as http:
        with respx.mock(base_url=BASE_URL) as mock:
            token_route = mock.post("/oauth2/token").respond(200, json=token_body(expires_in=100))
            tm = TokenManager(make_settings(), http, time_func=lambda: clock[0])

            assert await tm.authorization_header() == "Bearer t1"
            clock[0] = 50.0  # within (100 - 30s skew)
            await tm.authorization_header()
            assert token_route.call_count == 1

            clock[0] = 75.0  # past the 70s skewed expiry
            await tm.authorization_header()
            assert token_route.call_count == 2


async def test_expired_token_401_refreshes_and_retries_once():
    async with httpx.AsyncClient() as http:
        with respx.mock(base_url=BASE_URL) as mock:
            mock.post("/oauth2/token").respond(200, json=token_body())
            route = mock.get("/api/v1/holdings")
            route.side_effect = [
                httpx.Response(401, json=error_envelope("expired-token")),
                httpx.Response(200, json=result([{"symbol": "NVDA"}])),
            ]
            mock.get("/api/v1/accounts").respond(
                200, json=result([{"accountSeq": "11"}])
            )

            client = make_client(http)
            body = await client.get("/api/v1/holdings", account=True, group="asset")

            assert body == [{"symbol": "NVDA"}]
            assert route.call_count == 2


async def test_second_expired_token_401_raises():
    async with httpx.AsyncClient() as http:
        with respx.mock(base_url=BASE_URL) as mock:
            mock.post("/oauth2/token").respond(200, json=token_body())
            mock.get("/api/v1/prices").respond(401, json=error_envelope("expired-token"))

            client = make_client(http)
            with pytest.raises(TossAuthError):
                await client.get("/api/v1/prices")


async def test_result_envelope_unwrapped():
    async with httpx.AsyncClient() as http:
        with respx.mock(base_url=BASE_URL) as mock:
            mock.post("/oauth2/token").respond(200, json=token_body())
            mock.get("/api/v1/prices").respond(
                200, json=result([{"symbol": "NVDA", "lastPrice": "100.5"}])
            )

            client = make_client(http)
            body = await client.get("/api/v1/prices")
            assert body == [{"symbol": "NVDA", "lastPrice": "100.5"}]


async def test_error_envelope_mapped_to_validation_error():
    async with httpx.AsyncClient() as http:
        with respx.mock(base_url=BASE_URL) as mock:
            mock.post("/oauth2/token").respond(200, json=token_body())
            mock.get("/api/v1/prices").respond(
                400, json=error_envelope("invalid-param", "bad symbol")
            )

            client = make_client(http)
            with pytest.raises(TossValidationError) as exc:
                await client.get("/api/v1/prices")
            assert exc.value.code == "invalid-param"
            assert exc.value.request_id == "req-1"


async def test_429_sleeps_retry_after_and_retries_once():
    async with httpx.AsyncClient() as http:
        with respx.mock(base_url=BASE_URL) as mock:
            mock.post("/oauth2/token").respond(200, json=token_body())
            route = mock.get("/api/v1/prices")
            route.side_effect = [
                httpx.Response(
                    429, json=error_envelope("rate-limited"), headers={"Retry-After": "2"}
                ),
                httpx.Response(200, json=result([])),
            ]

            slept: list[float] = []

            async def record_sleep(s: float) -> None:
                slept.append(s)

            settings = make_settings()
            client = TossClient(
                settings, http, throttle=Throttle(sleep=no_sleep), sleep=record_sleep
            )
            body = await client.get("/api/v1/prices")
            assert body == []
            assert 2.0 in slept


async def test_persistent_429_raises():
    async with httpx.AsyncClient() as http:
        with respx.mock(base_url=BASE_URL) as mock:
            mock.post("/oauth2/token").respond(200, json=token_body())
            mock.get("/api/v1/prices").respond(429, json=error_envelope("rate-limited"))

            client = make_client(http)
            with pytest.raises(TossRateLimitError):
                await client.get("/api/v1/prices")


async def test_account_header_attached_and_discovered_once():
    async with httpx.AsyncClient() as http:
        with respx.mock(base_url=BASE_URL) as mock:
            mock.post("/oauth2/token").respond(200, json=token_body())
            accounts_route = mock.get("/api/v1/accounts").respond(
                200, json=result([{"accountSeq": "42"}])
            )
            holdings_route = mock.get("/api/v1/holdings").respond(200, json=result([]))

            client = make_client(http)
            await client.get("/api/v1/holdings", account=True, group="asset")
            await client.get("/api/v1/holdings", account=True, group="asset")

            assert accounts_route.call_count == 1
            for call in holdings_route.calls:
                assert call.request.headers["X-Tossinvest-Account"] == "42"


async def test_pinned_account_seq_skips_discovery():
    async with httpx.AsyncClient() as http:
        with respx.mock(base_url=BASE_URL) as mock:
            mock.post("/oauth2/token").respond(200, json=token_body())
            holdings_route = mock.get("/api/v1/holdings").respond(200, json=result([]))

            client = make_client(http, toss_account_seq="77")
            await client.get("/api/v1/holdings", account=True, group="asset")
            assert holdings_route.calls[0].request.headers["X-Tossinvest-Account"] == "77"


async def test_multiple_accounts_without_pin_fails_closed():
    async with httpx.AsyncClient() as http:
        with respx.mock(base_url=BASE_URL) as mock:
            mock.post("/oauth2/token").respond(200, json=token_body())
            mock.get("/api/v1/accounts").respond(
                200, json=result([{"accountSeq": "1"}, {"accountSeq": "2"}])
            )

            client = make_client(http)
            with pytest.raises(TossError, match="TOSS_ACCOUNT_SEQ"):
                await client.get("/api/v1/holdings", account=True, group="asset")


async def test_throttle_spaces_calls():
    clock = [0.0]
    slept: list[float] = []

    async def fake_sleep(s: float) -> None:
        slept.append(s)
        clock[0] += s

    throttle = Throttle(sleep=fake_sleep, time_func=lambda: clock[0])
    await throttle.acquire("order")
    await throttle.acquire("order")
    assert slept == [pytest.approx(0.4)]
