"""Calls to the Mollusk Geocoder bulk endpoints.

Only POST /v1/geocode/bulk and POST /v1/reverse/bulk are used. Every message built here is safe to store in the
enrichment error log: it holds an HTTP status, the API's stable error code and its request id, never an address,
a coordinate, a key or the API's free-text message (which may echo input).
"""

from __future__ import annotations

import asyncio
import math
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional

import httpx

DEFAULT_BASE_URL = "https://geocoder.mollusk.io"
GEOCODE_BULK_PATH = "/v1/geocode/bulk"
REVERSE_BULK_PATH = "/v1/reverse/bulk"
MAX_BULK_ITEMS = 1000

# 429: wait for Retry-After at most this many times, and never longer than MAX_RETRY_AFTER seconds in one go.
MAX_RATE_LIMIT_RETRIES = 3
MAX_RETRY_AFTER = 60.0
DEFAULT_RETRY_AFTER = 2.0
# 5xx and connection failures that happened before anything was answered: one retry, as the API docs say.
TRANSIENT_RETRY_WAIT = 2.0
TIMEOUT = httpx.Timeout(30.0, connect=10.0)

_CODE_RE = re.compile(r"^[a-z_]{1,64}$")
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

Sleep = Callable[[float], Awaitable[Any]]


class MolluskAPIError(Exception):
    """A failure of the whole call. str() is safe to log."""

    def __init__(self, status: Optional[int], code: str, request_id: Optional[str] = None, detail: str = ""):
        self.status = status
        self.code = code
        self.request_id = request_id
        self.detail = detail
        super().__init__(self.safe_message())

    def safe_message(self) -> str:
        bits = ["Mollusk API"]
        if self.status is not None:
            bits.append(f"HTTP {self.status}")
        bits.append(self.code)
        msg = " ".join(bits)
        if self.detail:
            msg += f": {self.detail}"
        if self.request_id:
            msg += f" (request_id {self.request_id})"
        return msg


class AuthError(MolluskAPIError):
    """401 or 403: the key is missing, wrong, expired, revoked or not allowed from here."""


class QuotaError(MolluskAPIError):
    """402: the month's records are used up, or a payment failed."""


class RateLimitError(MolluskAPIError):
    """429 that did not clear within the bounded retries."""

    def __init__(self, *args: Any, retry_after: Optional[float] = None, **kwargs: Any):
        self.retry_after = retry_after
        super().__init__(*args, **kwargs)


class TransientError(MolluskAPIError):
    """5xx, timeout or connection failure after the bounded retry."""


class RequestRefused(MolluskAPIError):
    """400, 413 or another 4xx: the whole call was refused and nothing was counted."""


@dataclass
class BulkResult:
    """Results keyed by the id we sent. ``unexpected`` counts results whose id we did not send or that came twice."""

    by_id: Dict[str, Dict[str, Any]]
    unexpected: int
    request_id: Optional[str]


def _safe_code(value: Any, fallback: str) -> str:
    return value if isinstance(value, str) and _CODE_RE.match(value) else fallback


def _safe_request_id(response: httpx.Response, body: Any) -> Optional[str]:
    rid = None
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            rid = err.get("request_id")
        rid = rid or body.get("request_id")
    rid = rid or response.headers.get("x-request-id")
    return rid if isinstance(rid, str) and _REQUEST_ID_RE.match(rid) else None


def _retry_after_seconds(response: httpx.Response) -> Optional[float]:
    value = response.headers.get("retry-after")
    if value is None:
        return None
    try:
        seconds = float(value.strip())
    except ValueError:
        return None  # An HTTP date: treat as unknown.
    if math.isnan(seconds) or seconds < 0:
        return None
    return seconds


def _json_or_none(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def _error_for(response: httpx.Response) -> MolluskAPIError:
    body = _json_or_none(response)
    code = None
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        code = body["error"].get("code")
    status = response.status_code
    rid = _safe_request_id(response, body)
    if status in (401, 403):
        return AuthError(status, _safe_code(code, "unauthorized" if status == 401 else "forbidden"), rid)
    if status == 402:
        return QuotaError(status, _safe_code(code, "payment_required"), rid)
    if status == 429:
        return RateLimitError(status, _safe_code(code, "rate_limited"), rid, retry_after=_retry_after_seconds(response))
    if status >= 500:
        return TransientError(status, _safe_code(code, "server_error"), rid)
    return RequestRefused(status, _safe_code(code, "refused"), rid)


async def post_bulk(
    client: httpx.AsyncClient,
    api_key: str,
    path: str,
    payload: Dict[str, Any],
    sent_ids: List[str],
    *,
    base_url: str = DEFAULT_BASE_URL,
    sleep: Sleep = asyncio.sleep,
) -> BulkResult:
    """POST one bulk call with bounded, safe retries and return its results keyed by id.

    Retries: 429 waits for Retry-After (at most MAX_RATE_LIMIT_RETRIES times, each wait at most MAX_RETRY_AFTER);
    a 5xx answer or a failure to connect is retried once, since nothing was counted. A read timeout is not
    retried: the call may have been answered and counted.
    """
    url = base_url.rstrip("/") + path
    headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    rate_limit_retries = 0
    transient_retried = False
    while True:
        try:
            response = await client.post(url, json=payload, headers=headers, timeout=TIMEOUT)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as ex:
            if transient_retried:
                raise TransientError(None, "connection_failed", detail=type(ex).__name__) from None
            transient_retried = True
            await sleep(TRANSIENT_RETRY_WAIT)
            continue
        except httpx.TimeoutException as ex:
            raise TransientError(None, "timeout", detail=type(ex).__name__) from None
        except httpx.HTTPError as ex:
            raise TransientError(None, "network_error", detail=type(ex).__name__) from None

        if response.status_code == 200:
            return _parse_results(response, sent_ids)

        error = _error_for(response)
        if isinstance(error, RateLimitError):
            wait = error.retry_after if error.retry_after is not None else DEFAULT_RETRY_AFTER
            if rate_limit_retries >= MAX_RATE_LIMIT_RETRIES or wait > MAX_RETRY_AFTER:
                raise error
            rate_limit_retries += 1
            await sleep(wait)
            continue
        if isinstance(error, TransientError):
            wait = _retry_after_seconds(response)
            wait = TRANSIENT_RETRY_WAIT if wait is None else wait
            if transient_retried or wait > MAX_RETRY_AFTER:
                raise error
            transient_retried = True
            await sleep(wait)
            continue
        raise error


def _parse_results(response: httpx.Response, sent_ids: List[str]) -> BulkResult:
    body = _json_or_none(response)
    rid = _safe_request_id(response, body)
    if not isinstance(body, dict) or not isinstance(body.get("results"), list):
        raise TransientError(200, "malformed_response", rid)
    wanted = set(sent_ids)
    by_id: Dict[str, Dict[str, Any]] = {}
    duplicated = set()
    unexpected = 0
    for item in body["results"]:
        if not isinstance(item, dict) or "id" not in item:
            unexpected += 1
            continue
        raw_id = item["id"]
        if isinstance(raw_id, bool) or not isinstance(raw_id, (str, int, float)):
            unexpected += 1
            continue
        key = (
            str(raw_id) if not isinstance(raw_id, float) else (str(int(raw_id)) if raw_id.is_integer() else str(raw_id))
        )
        if key not in wanted:
            unexpected += 1
            continue
        if key in by_id:
            duplicated.add(key)
            unexpected += 1
            continue
        by_id[key] = item
    # An id that came back twice has two different answers: trust neither.
    for key in duplicated:
        by_id.pop(key, None)
    return BulkResult(by_id=by_id, unexpected=unexpected, request_id=rid)
