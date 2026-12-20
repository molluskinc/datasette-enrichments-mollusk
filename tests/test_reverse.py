"""Reverse geocoding through Datasette. Mocked HTTP only."""

import httpx
import pytest
from conftest import cookies, form_errors, post_form, request, reverse_form, run_job, sql, write
from mock_mollusk import error_response, rate_limited

SLUG = "mollusk-reverse-geocode"


def add_points(datasette, points):
    write(
        datasette,
        "insert into points (lat, lon, note) values (?, ?, ?)",
        [(lat, lon, f"n{i}") for i, (lat, lon) in enumerate(points)],
    )


def rows(datasette):
    return {r["id"]: r for r in sql(datasette, "select * from points")}


@pytest.mark.asyncio
async def test_form(datasette, api_key):
    response = await request(datasette, "get", f"/-/enrich/data/points/{SLUG}", cookies=cookies(datasette))
    assert response.status_code == 200
    for text in [
        'name="latitude_column"',
        'name="inside_parcel"',
        'value="mollusk_address"',
        'value="mollusk_reverse_status"',
    ]:
        assert text in response.text
    # lat/lon columns are guessed.
    assert '<option selected value="lat">' in response.text or 'value="lat" selected' in response.text


@pytest.mark.asyncio
async def test_outcomes(datasette, mock_api, api_key):
    add_points(
        datasette,
        [
            (40.0, -83.0),  # 1 matched
            ("40.0", " -83.0 "),  # 2 numeric text, same point: sent once
            (None, -83.0),  # 3 missing
            ("north", -83.0),  # 4 not a number
            (91.0, -83.0),  # 5 out of range
            (40.0, -181.0),  # 6 out of range
            (0, 0),  # 7 placeholder
            (35.0, -170.0),  # 8 open ocean: no result
            (12.345, -98.765),  # 9 item error on Mollusk's side
        ],
    )
    job = await run_job(datasette, "points", SLUG, reverse_form())
    assert job["status"] == "finished"
    r = rows(datasette)
    assert r[1]["mollusk_reverse_status"] == "matched"
    assert r[1]["mollusk_address"].startswith("10 Main St, Springfield, OH 45501")
    assert (r[1]["mollusk_street"], r[1]["mollusk_city"], r[1]["mollusk_state"], r[1]["mollusk_zip"]) == (
        "10 Main St",
        "Springfield",
        "OH",
        "45501",
    )
    assert r[1]["mollusk_distance_m"] == 12.5
    assert r[1]["mollusk_reverse_precision"] == "nearest_address"
    assert r[1]["mollusk_reversed_at"].endswith("Z")
    assert r[2]["mollusk_reverse_status"] == "matched"
    for i in (3, 4, 5, 6, 7):
        assert r[i]["mollusk_reverse_status"] == "invalid_input", i
        assert r[i]["mollusk_address"] is None
    assert r[8]["mollusk_reverse_status"] == "no_match"
    assert r[8]["mollusk_address"] is None
    assert r[9]["mollusk_reverse_status"] == "error"
    assert [r[i]["note"] for i in range(1, 10)] == [f"n{i}" for i in range(9)]
    # Input never changed and never guessed.
    assert r[4]["lat"] == "north" and r[3]["lat"] is None
    first_call = mock_api.calls[0]["json"]
    assert "inside_parcel" not in first_call
    assert len(first_call["points"]) == 3  # 1/2 deduplicated, invalid ones never sent
    assert len(mock_api.calls) == 2  # the internal error retried once
    errors = sql(datasette, "select error from _enrichment_errors")
    assert errors == [{"error": "Mollusk API item error internal"}]
    assert job["error_count"] == 1


@pytest.mark.asyncio
async def test_inside_parcel_and_parcel_column(datasette, mock_api, api_key):
    add_points(datasette, [(40.0, -83.0)])
    job = await run_job(datasette, "points", SLUG, reverse_form(inside_parcel="y", parcel_column="mollusk_parcel_id"))
    assert job["status"] == "finished"
    assert mock_api.calls[0]["json"]["inside_parcel"] is True
    r = rows(datasette)[1]
    assert r["mollusk_reverse_precision"] == "inside_parcel"
    assert r["mollusk_parcel_id"] == "mp_mock_parcel"


@pytest.mark.asyncio
async def test_parcel_column_null_when_not_returned(datasette, mock_api, api_key):
    add_points(datasette, [(40.0, -83.0)])
    await run_job(datasette, "points", SLUG, reverse_form(parcel_column="mollusk_parcel_id"))
    assert rows(datasette)[1]["mollusk_parcel_id"] is None


@pytest.mark.asyncio
async def test_id_mismatch_and_order(datasette, mock_api, api_key):
    add_points(datasette, [(40.0, -83.0), (41.0, -82.0), (35.0, -170.0)])

    def mangle(results):
        results = list(reversed(results))
        results[-1]["id"] = "999"  # the answer for the first point carries an id never sent
        return results

    mock_api.mangle = mangle
    job = await run_job(datasette, "points", SLUG, reverse_form())
    r = rows(datasette)
    assert r[1]["mollusk_reverse_status"] == "error"
    assert r[2]["mollusk_reverse_status"] == "matched"
    assert r[3]["mollusk_reverse_status"] == "no_match"
    assert job["error_count"] == 1


@pytest.mark.asyncio
async def test_skip_policy(datasette, mock_api, api_key):
    add_points(datasette, [(40.0, -83.0), (35.0, -170.0)])
    await run_job(datasette, "points", SLUG, reverse_form())
    await run_job(datasette, "points", SLUG, reverse_form())
    # The matched point is skipped; the no_match one is tried again.
    assert [p["lat"] for p in mock_api.items_sent()] == [40.0, 35.0, 35.0]
    await run_job(datasette, "points", SLUG, reverse_form(overwrite="skip_attempted"))
    assert len(mock_api.items_sent()) == 3
    await run_job(datasette, "points", SLUG, reverse_form(overwrite="overwrite"))
    assert len(mock_api.items_sent()) == 5


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "queued,status",
    [
        (error_response(402, "quota_exceeded"), "paused"),
        (error_response(401, "expired_key"), "cancelled"),
        (rate_limited("9999"), "paused"),
        (httpx.ReadTimeout("slow"), "paused"),
    ],
)
async def test_call_failures(datasette, mock_api, api_key, queued, status):
    add_points(datasette, [(40.0, -83.0)])
    mock_api.queue = [queued]
    job = await run_job(datasette, "points", SLUG, reverse_form())
    assert job["status"] == status
    assert rows(datasette)[1]["mollusk_reverse_status"] is None


@pytest.mark.asyncio
async def test_429_then_ok(datasette, mock_api, api_key):
    add_points(datasette, [(40.0, -83.0)])
    mock_api.queue = [rate_limited("1")]
    job = await run_job(datasette, "points", SLUG, reverse_form())
    assert job["status"] == "finished"
    assert mock_api.sleeps == [1.0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides,message",
    [
        ({"longitude_column": "lat"}, "different columns"),
        ({"latitude_column": "nope"}, "Not a column"),
        ({"address_out_column": "lat"}, "input columns"),
        ({"distance_column": "note"}, "exists with type TEXT"),
        ({"city_out_column": "mollusk_address"}, "its own name"),
    ],
)
async def test_form_validation(datasette, api_key, overrides, message):
    response = await post_form(datasette, "points", SLUG, reverse_form(**overrides))
    assert response.status_code == 200
    errors = form_errors(response.text)
    assert any(message in e for e in errors), errors


@pytest.mark.asyncio
async def test_rowid_and_composite(datasette, mock_api, api_key):
    write(datasette, "create table pts (a text, b integer, y real, x real, primary key (a, b))")
    write(datasette, "insert into pts values (?, ?, ?, ?)", [("k", 1, 40.0, -83.0), ("k", 2, 35.0, -170.0)])
    write(datasette, "create table loose (y real, x real)")
    write(datasette, "insert into loose values (?, ?)", [(40.0, -83.0), (None, None)])
    for table in ("pts", "loose"):
        job = await run_job(datasette, table, SLUG, reverse_form(latitude_column="y", longitude_column="x"))
        assert job["status"] == "finished"
    assert [r["mollusk_reverse_status"] for r in sql(datasette, "select * from pts order by b")] == [
        "matched",
        "no_match",
    ]
    assert [r["mollusk_reverse_status"] for r in sql(datasette, "select * from loose order by rowid")] == [
        "matched",
        "invalid_input",
    ]
