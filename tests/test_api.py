"""Unit tests of the bulk call: retries, error mapping, id mapping. Mocked HTTP only."""

import httpx
import pytest
from mock_mollusk import FAKE_KEY, MockMollusk, error_response, rate_limited

from datasette_enrichments_mollusk import _api


async def call(mock, items, sleeps=None, path=_api.GEOCODE_BULK_PATH, key=FAKE_KEY):
    sleeps = [] if sleeps is None else sleeps

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    payload = {"addresses": items} if path == _api.GEOCODE_BULK_PATH else {"points": items}
    async with httpx.AsyncClient(transport=mock.transport) as client:
        return await _api.post_bulk(client, key, path, payload, [i["id"] for i in items], sleep=fake_sleep)


ITEMS = [{"id": "0", "address": "1 A St"}, {"id": "1", "address": "2 B St"}, {"id": "2", "address": "NOMATCH"}]


@pytest.mark.asyncio
async def test_maps_by_id_not_order():
    mock = MockMollusk()
    mock.mangle = lambda results: list(reversed(results))
    result = await call(mock, ITEMS)
    assert result.unexpected == 0
    assert result.by_id["2"]["code"] == "NO_MATCH"
    assert result.by_id["0"]["code"] == "OK"
    assert result.by_id["0"]["address"]["formatted"].startswith("1 A ST")


@pytest.mark.asyncio
async def test_unknown_missing_and_duplicate_ids():
    mock = MockMollusk()

    def mangle(results):
        results[0]["id"] = "999"  # never sent
        results.append(dict(results[1]))  # "1" twice
        return results

    mock.mangle = mangle
    result = await call(mock, ITEMS)
    assert set(result.by_id) == {"2"}  # 0 came back as 999, 1 came twice: neither is trusted
    assert result.unexpected == 2


@pytest.mark.asyncio
async def test_numeric_ids_come_back_as_strings():
    mock = MockMollusk()

    def mangle(results):
        for r in results:
            r["id"] = int(r["id"])
        return results

    mock.mangle = mangle
    result = await call(mock, ITEMS)
    assert set(result.by_id) == {"0", "1", "2"}


@pytest.mark.asyncio
async def test_sends_key_only_in_authorization_header():
    mock = MockMollusk()
    await call(mock, ITEMS)
    sent = mock.calls[0]
    assert sent["headers"]["authorization"] == f"Bearer {FAKE_KEY}"
    assert sent["path"] == "/v1/geocode/bulk"
    assert FAKE_KEY not in str(sent["json"])


@pytest.mark.asyncio
async def test_429_waits_retry_after_then_succeeds():
    mock = MockMollusk()
    mock.queue = [rate_limited("3"), rate_limited("1")]
    sleeps = []
    result = await call(mock, ITEMS, sleeps)
    assert sleeps == [3.0, 1.0]
    assert len(result.by_id) == 3


@pytest.mark.asyncio
async def test_429_retries_are_bounded():
    mock = MockMollusk()
    mock.queue = [rate_limited("1")] * 10
    sleeps = []
    with pytest.raises(_api.RateLimitError) as info:
        await call(mock, ITEMS, sleeps)
    assert len(sleeps) == _api.MAX_RATE_LIMIT_RETRIES
    assert len(mock.calls) == _api.MAX_RATE_LIMIT_RETRIES + 1
    assert "rate_limited" in str(info.value)


@pytest.mark.asyncio
async def test_429_with_long_retry_after_does_not_wait():
    mock = MockMollusk()
    mock.queue = [rate_limited("3600")]
    sleeps = []
    with pytest.raises(_api.RateLimitError) as info:
        await call(mock, ITEMS, sleeps)
    assert sleeps == []
    assert info.value.retry_after == 3600


@pytest.mark.asyncio
async def test_5xx_retried_once():
    mock = MockMollusk()
    mock.queue = [error_response(500, "internal")]
    sleeps = []
    result = await call(mock, ITEMS, sleeps)
    assert len(result.by_id) == 3
    assert sleeps == [_api.TRANSIENT_RETRY_WAIT]

    mock = MockMollusk()
    mock.queue = [error_response(500, "internal"), httpx.Response(502, text="<html>bad gateway</html>")]
    with pytest.raises(_api.TransientError) as info:
        await call(mock, ITEMS)
    assert len(mock.calls) == 2
    assert "HTTP 502" in str(info.value)


@pytest.mark.asyncio
async def test_connect_error_retried_once_read_timeout_never():
    mock = MockMollusk()
    mock.queue = [httpx.ConnectError("refused")]
    result = await call(mock, ITEMS)
    assert len(result.by_id) == 3

    mock = MockMollusk()
    mock.queue = [httpx.ReadTimeout("slow")]
    with pytest.raises(_api.TransientError) as info:
        await call(mock, ITEMS)
    assert len(mock.calls) == 1  # The call may have been answered and counted: do not send it again.
    assert "timeout" in str(info.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,code,exc",
    [
        (401, "invalid_key", _api.AuthError),
        (401, "expired_key", _api.AuthError),
        (403, "key_revoked", _api.AuthError),
        (403, "ip_not_allowed", _api.AuthError),
        (402, "quota_exceeded", _api.QuotaError),
        (402, "free_network_exhausted", _api.QuotaError),
        (400, "bad_request", _api.RequestRefused),
        (413, "request_too_large", _api.RequestRefused),
    ],
)
async def test_errors_map_to_exceptions_without_retry(status, code, exc):
    mock = MockMollusk()
    mock.queue = [error_response(status, code)]
    with pytest.raises(exc) as info:
        await call(mock, ITEMS)
    assert len(mock.calls) == 1
    assert code in str(info.value)
    assert f"HTTP {status}" in str(info.value)


@pytest.mark.asyncio
async def test_error_messages_are_safe():
    mock = MockMollusk()
    body = {"error": {"code": "<script>x", "message": "Address 1 A St is wrong", "request_id": "id with spaces"}}
    mock.queue = [httpx.Response(400, json=body)]
    with pytest.raises(_api.RequestRefused) as info:
        await call(mock, ITEMS, key="mgk_live_SHOULD_NOT_APPEAR")
    message = str(info.value)
    assert "1 A St" not in message
    assert "<script>" not in message
    assert "spaces" not in message
    assert "SHOULD_NOT_APPEAR" not in message
    assert message == "Mollusk API HTTP 400 refused"


@pytest.mark.asyncio
async def test_malformed_200():
    mock = MockMollusk()
    mock.queue = [httpx.Response(200, text="not json")]
    with pytest.raises(_api.TransientError) as info:
        await call(mock, ITEMS)
    assert "malformed_response" in str(info.value)


@pytest.mark.asyncio
async def test_wrong_key_is_401():
    mock = MockMollusk()
    with pytest.raises(_api.AuthError):
        await call(mock, ITEMS, key="mgk_test_other")


@pytest.mark.asyncio
async def test_reverse_endpoint():
    mock = MockMollusk()
    result = await call(
        mock,
        [{"id": "0", "lat": 40.0, "lon": -83.0}, {"id": "1", "lat": 40.0, "lon": -170.0}],
        path=_api.REVERSE_BULK_PATH,
    )
    assert mock.calls[0]["path"] == "/v1/reverse/bulk"
    assert result.by_id["0"]["code"] == "OK"
    assert result.by_id["1"]["code"] == "NO_MATCH"
