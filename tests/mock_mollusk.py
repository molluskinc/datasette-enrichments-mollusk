"""A fake Mollusk Geocoder bulk API for tests, as an httpx.MockTransport. It never touches the network.

Answers follow the shapes in https://geocoder.mollusk.io/openapi.yaml (BulkResponse, BulkItem, Answer). Special
words in an address pick an answer, so tests can mix outcomes in one batch:

    AMBIGUOUS   -> AMBIGUOUS with two candidates     NOMATCH    -> NO_MATCH
    BADADDR     -> BAD_ADDRESS                       UNSUPPORTED -> UNSUPPORTED
    ITEMERR     -> item error "internal" every time  FLAKY      -> "not_answered" the first time, then OK
    BADREQ      -> item error "bad_request"          ZEROPOINT  -> OK with lat 0, lon 0 (must never be written)
    WEIRDCODE   -> an answer code the plugin does not know
anything else -> OK with a made-up point (or the point in ``points`` when given).
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Callable, Dict, List, Optional

import httpx

FAKE_KEY = "mgk_test_FAKE0000000000000000000000"
ATTRIBUTION = ["Public parcel, building footprint and address data"]


def _fake_point(text: str) -> tuple:
    h = hashlib.sha256(text.encode()).digest()
    # Somewhere in Ohio.
    return round(38.5 + h[0] / 255 * 3.4, 6), round(-84.8 + h[1] / 255 * 4.3, 6)


def _error(status: int, code: str, headers: Optional[dict] = None) -> httpx.Response:
    body = {"error": {"code": code, "message": f"mock {code}", "request_id": "mockreq0001"}}
    return httpx.Response(status, json=body, headers=headers or {})


class MockMollusk:
    def __init__(self, key: str = FAKE_KEY, points: Optional[Dict[str, tuple]] = None):
        self.key = key
        self.points = points or {}
        self.calls: List[Dict[str, Any]] = []  # {"path", "json", "headers"}
        # Responses (or exceptions, or callables taking the request) to use before normal answers, in order.
        self.queue: List[Any] = []
        # Hook to change the results list before it is sent (to test id mismatches).
        self.mangle: Optional[Callable[[List[dict]], List[dict]]] = None
        self._seen_flaky: set = set()

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(lambda request: self.handler(request))

    def items_sent(self) -> List[dict]:
        out = []
        for call in self.calls:
            body = call["json"] or {}
            out.extend(body.get("addresses") or body.get("points") or [])
        return out

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"null")
        self.calls.append({"path": request.url.path, "json": body, "headers": dict(request.headers)})
        if self.queue:
            nxt = self.queue.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            if callable(nxt):
                return nxt(request)
            return nxt
        if request.headers.get("authorization") != f"Bearer {self.key}":
            return _error(401, "invalid_key")
        if request.url.path == "/v1/geocode/bulk":
            items = body.get("addresses") or []
            answer = self.geocode
        elif request.url.path == "/v1/reverse/bulk":
            items = body.get("points") or []
            answer = lambda item: self.reverse(item, body.get("inside_parcel", False))  # noqa: E731
        else:
            return _error(404, "not_found")
        if not items or len(items) > 1000:
            return _error(400, "bad_request")
        results = []
        for index, item in enumerate(items):
            result = {"index": index, "id": item.get("id")}
            result.update(answer(item))
            results.append(result)
        if self.mangle:
            results = self.mangle(results)
        return httpx.Response(
            200,
            json={
                "request_id": "mockreq0002",
                "results": results,
                "data_version": "mock",
                "code_version": "mock",
                "attribution": ATTRIBUTION,
            },
            headers={"X-RateLimit-Limit": "1000", "X-Quota-Remaining": "100000"},
        )

    def geocode(self, item: dict) -> dict:
        if "address" in item and "street" in item:
            return {"error": {"code": "bad_request", "message": "address with street"}}
        text = item.get("address") or ", ".join(item[k] for k in ("street", "city", "state", "zip") if item.get(k))
        upper = text.upper()
        if "ITEMERR" in upper:
            return {"error": {"code": "internal", "message": "mock"}}
        if "BADREQ" in upper:
            return {"error": {"code": "bad_request", "message": "mock"}}
        if "FLAKY" in upper and text not in self._seen_flaky:
            self._seen_flaky.add(text)
            return {"error": {"code": "not_answered", "message": "mock"}}
        if "AMBIGUOUS" in upper:
            return {
                "code": "AMBIGUOUS",
                "confidence": 0,
                "notes": ["statewide_search"],
                "candidates": [
                    {
                        "candidate_id": "c1.ZZ.99001.main_20st.10.00001",
                        "county_fips": "99001",
                        "accuracy": "parcel",
                        "address": {"formatted": "10 Main St, Springfield, ZZ 00001"},
                    },
                    {
                        "candidate_id": "c1.ZZ.99003.main_20st.10.00003",
                        "county_fips": "99003",
                        "accuracy": "address_point",
                        "address": {"formatted": "10 Main St, Fairview, ZZ 00003"},
                    },
                ],
            }
        if "NOMATCH" in upper:
            return {"code": "NO_MATCH", "confidence": 0, "notes": ["street_not_found"]}
        if "BADADDR" in upper:
            return {"code": "BAD_ADDRESS", "confidence": 0, "notes": ["no_house_number"]}
        if "UNSUPPORTED" in upper:
            return {"code": "UNSUPPORTED", "confidence": 0, "notes": ["intersection"]}
        if "WEIRDCODE" in upper:
            return {"code": "SOMETHING_NEW", "confidence": 0}
        if "ZEROPOINT" in upper:
            return {"code": "OK", "accuracy": "rooftop", "lat": 0, "lon": 0, "confidence": 0.9}
        lat, lon = self.points.get(text) or _fake_point(text)
        return {
            "code": "OK",
            "accuracy": "rooftop",
            "lat": lat,
            "lon": lon,
            "confidence": 0.95,
            "county_fips": "39049",
            "parcel_id": "39049.010-000001",
            "mollusk_parcel_id": "mp_mock_" + hashlib.sha256(text.encode()).hexdigest()[:8],
            "h3": _fake_h3(text),
            "address": {"formatted": text.upper() + " (MOCK)"},
            "corrections": [],
        }

    def reverse(self, item: dict, inside_parcel: bool) -> dict:
        lat, lon = item.get("lat"), item.get("lon")
        if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)) or abs(lat) > 90 or abs(lon) > 180:
            return {"error": {"code": "bad_request", "message": "mock"}}
        if lon < -150 or lon > -60:  # Open ocean in these tests: nothing near.
            return {"code": "NO_MATCH", "confidence": 0, "notes": ["nothing_near"]}
        if lat == 12.345 and lon == -98.765:  # A point that always fails on the mock's side.
            return {"error": {"code": "internal", "message": "mock"}}
        answer = {
            "code": "OK",
            "accuracy": "inside_parcel" if inside_parcel else "nearest_address",
            "lat": lat,
            "lon": lon,
            "confidence": 0.8,
            "distance_m": 12.5,
            "h3": _fake_h3(f"{lat},{lon}"),
            "county_fips": "39049",
            "address": {
                "house_number": "10",
                "street": "Main St",
                "city": "Springfield",
                "state": "OH",
                "zip": "45501",
                "formatted": "10 Main St, Springfield, OH 45501 (MOCK)",
            },
            "corrections": [],
        }
        if inside_parcel:
            answer["parcel_id"] = "39023.mock"
            answer["mollusk_parcel_id"] = "mp_mock_parcel"
        return answer


def _fake_h3(text: str) -> str:
    """A stand-in H3 cell: 15 lower-case hex digits, as the API gives (not the real cell of the point)."""
    return "8f" + hashlib.sha256(text.encode()).hexdigest()[:13]


def rate_limited(retry_after: str = "1") -> httpx.Response:
    return _error(429, "rate_limited", {"Retry-After": retry_after})


def error_response(status: int, code: str) -> httpx.Response:
    return _error(status, code)
