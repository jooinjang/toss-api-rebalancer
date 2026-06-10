"""Minimal Toss OpenAPI HTTP client: OAuth token cache, error mapping, throttle.

Wire contract (verified against the Toss OpenAPI):
- POST /oauth2/token, form-encoded client_credentials -> {access_token,
  token_type, expires_in}; the token body is NOT wrapped in "result".
- Every other response wraps success in {"result": ...} and failure in
  {"error": {requestId, code, message, data}}.
- Account-scoped calls need the X-Tossinvest-Account: <accountSeq> header.
- A 401 with code "expired-token" means refresh and retry exactly once.
"""

import asyncio
import time
from typing import Any

import httpx

from toss_rebalancer.settings import Settings

TOKEN_PATH = "/oauth2/token"
EXPIRED_TOKEN_CODE = "expired-token"
HIGH_VALUE_CONFIRM_CODE = "confirm-high-value-required"


class TossError(Exception):
    """Base error carrying the Toss error envelope fields."""

    def __init__(
        self,
        *,
        message: str,
        code: str | None = None,
        request_id: str | None = None,
        status: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        self.message = message
        self.code = code
        self.request_id = request_id
        self.status = status
        self.retry_after = retry_after
        detail = f"[{status}] " if status is not None else ""
        detail += f"{code}: " if code else ""
        detail += message
        if request_id:
            detail += f" (requestId={request_id})"
        super().__init__(detail)


class TossAuthError(TossError):
    """401 Unauthorized."""


class TossValidationError(TossError):
    """400/422 — bad request (e.g. insufficient funds, bad order params)."""


class HighValueConfirmRequired(TossValidationError):
    """Order needs to be re-sent with confirmHighValueOrder=true."""


class TossRateLimitError(TossError):
    """429 Too Many Requests."""


class TossServerError(TossError):
    """5xx server-side failure."""


def raise_for_envelope(status: int, body: Any, retry_after: float | None = None) -> None:
    """Raise the matching TossError for a >=400 response. No-op below 400."""
    if status < 400:
        return
    err = body.get("error") if isinstance(body, dict) else None
    if isinstance(err, str):
        # OAuth-style envelope: {"error": "access_denied", "error_description": ...}
        err = {"code": err, "message": body.get("error_description")}
    err = err if isinstance(err, dict) else {}
    common: dict[str, Any] = {
        "message": err.get("message") or f"HTTP {status}",
        "code": err.get("code"),
        "request_id": err.get("requestId"),
        "status": status,
        "retry_after": retry_after,
    }
    if common["code"] == HIGH_VALUE_CONFIRM_CODE:
        raise HighValueConfirmRequired(**common)
    if status == 401:
        raise TossAuthError(**common)
    if status in (400, 422):
        raise TossValidationError(**common)
    if status == 429:
        raise TossRateLimitError(**common)
    if status >= 500:
        raise TossServerError(**common)
    raise TossError(**common)


class TokenManager:
    """Cached OAuth2 client-credentials token with single-flight refresh."""

    def __init__(
        self,
        settings: Settings,
        http: httpx.AsyncClient,
        *,
        expiry_skew_seconds: float = 30.0,
        time_func=time.monotonic,
    ) -> None:
        self._settings = settings
        self._http = http
        self._skew = expiry_skew_seconds
        self._time = time_func
        self._token: str | None = None
        self._expires_at = 0.0
        self._lock = asyncio.Lock()

    async def authorization_header(self) -> str:
        if self._token is None or self._time() >= self._expires_at:
            await self._refresh()
        return f"Bearer {self._token}"

    async def invalidate(self) -> None:
        async with self._lock:
            self._token = None
            self._expires_at = 0.0

    async def _refresh(self) -> None:
        async with self._lock:
            if self._token is not None and self._time() < self._expires_at:
                return
            response = await self._http.post(
                f"{self._settings.toss_base_url.rstrip('/')}{TOKEN_PATH}",
                data={
                    "grant_type": "client_credentials",
                    "client_id": self._settings.toss_client_id,
                    "client_secret": self._settings.toss_client_secret,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            if response.status_code >= 400:
                raise_for_envelope(response.status_code, _safe_json(response))
            body = response.json()
            token = body.get("access_token") if isinstance(body, dict) else None
            expires_in = body.get("expires_in") if isinstance(body, dict) else None
            if not token or not isinstance(expires_in, int):
                raise TossAuthError(
                    message="Token endpoint returned a malformed body.",
                    status=response.status_code,
                )
            self._token = token
            self._expires_at = self._time() + expires_in - self._skew


class Throttle:
    """Per-group minimum interval between calls. Deliberately simple: this
    tool makes a handful of reads and a short burst of order POSTs, so a
    spacing delay (not a token bucket) keeps us under every documented limit,
    including the 3 req/s order window at the 09:00-09:10 KST market open."""

    INTERVALS = {
        "account": 1.0,
        "asset": 0.25,
        "market": 0.12,
        "order": 0.4,
    }

    def __init__(self, *, sleep=asyncio.sleep, time_func=time.monotonic) -> None:
        self._sleep = sleep
        self._time = time_func
        self._last: dict[str, float] = {}

    async def acquire(self, group: str) -> None:
        interval = self.INTERVALS.get(group, 0.0)
        last = self._last.get(group)
        if last is not None:
            wait = interval - (self._time() - last)
            if wait > 0:
                await self._sleep(wait)
        self._last[group] = self._time()


class TossClient:
    """HTTP client owning auth, account header, throttling and error mapping."""

    def __init__(
        self,
        settings: Settings,
        http: httpx.AsyncClient,
        *,
        token_manager: TokenManager | None = None,
        throttle: Throttle | None = None,
        sleep=asyncio.sleep,
    ) -> None:
        self._settings = settings
        self._http = http
        self._base_url = settings.toss_base_url.rstrip("/")
        self._tokens = token_manager or TokenManager(settings, http)
        self._throttle = throttle or Throttle(sleep=sleep)
        self._sleep = sleep
        self._account_seq: str | None = settings.toss_account_seq
        self._account_lock = asyncio.Lock()

    async def get(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        account: bool = False,
        group: str = "market",
    ) -> Any:
        return await self.request("GET", path, params=params, account=account, group=group)

    async def post(
        self,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        account: bool = False,
        group: str = "order",
    ) -> Any:
        return await self.request("POST", path, json=json, account=account, group=group)

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
        account: bool = False,
        group: str = "market",
    ) -> Any:
        headers: dict[str, str] = {}
        if account:
            headers["X-Tossinvest-Account"] = await self._resolve_account_seq()

        retried_auth = False
        retried_rate = False
        while True:
            await self._throttle.acquire(group)
            headers["Authorization"] = await self._tokens.authorization_header()
            response = await self._http.request(
                method, f"{self._base_url}{path}", params=params, json=json, headers=headers
            )
            if response.status_code < 400:
                body = response.json() if response.content else None
                return body.get("result") if isinstance(body, dict) else body

            body = _safe_json(response)
            try:
                raise_for_envelope(
                    response.status_code, body, _parse_retry_after(response)
                )
            except TossAuthError as exc:
                if exc.code == EXPIRED_TOKEN_CODE and not retried_auth:
                    retried_auth = True
                    await self._tokens.invalidate()
                    continue
                raise
            except TossRateLimitError as exc:
                if not retried_rate:
                    retried_rate = True
                    await self._sleep(exc.retry_after or 1.0)
                    continue
                raise

    async def _resolve_account_seq(self) -> str:
        """Return the pinned accountSeq, discovering it once if unset.

        Fail-closed: with multiple accounts and no TOSS_ACCOUNT_SEQ pin we
        refuse to guess which one to trade.
        """
        if self._account_seq is not None:
            return self._account_seq
        async with self._account_lock:
            if self._account_seq is not None:
                return self._account_seq
            accounts = await self.get("/api/v1/accounts", group="account")
            accounts = accounts if isinstance(accounts, list) else []
            seqs = [a.get("accountSeq") for a in accounts if isinstance(a, dict)]
            seqs = [s for s in seqs if s]
            if not seqs:
                raise TossError(message="No accounts returned by /api/v1/accounts.")
            if len(seqs) > 1:
                raise TossError(
                    message=(
                        f"{len(seqs)} accounts found; set TOSS_ACCOUNT_SEQ to pick "
                        f"one of: {', '.join(str(s) for s in seqs)}"
                    )
                )
            self._account_seq = str(seqs[0])
            return self._account_seq


def _safe_json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def _parse_retry_after(response: httpx.Response) -> float | None:
    raw = response.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        return float(raw)
    except ValueError:
        return None
