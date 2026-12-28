"""Forward geocoding through Datasette: the config form, a real job and the rows it writes. Mocked HTTP only."""

import os
import re
import sqlite3

import httpx
import pytest
from conftest import (
    cookies,
    form_errors,
    forward_form,
    make_datasette,
    post_action,
    post_form,
    request,
    run_job,
    sql,
    wait,
    write,
)
from mock_mollusk import FAKE_KEY, error_response, rate_limited

from datasette_enrichments_mollusk import _MolluskEnrichment

SLUG = "mollusk-geocode"


def add_places(datasette, addresses):
    write(
        datasette,
        "insert into places (name, address, other) values (?, ?, ?)",
        [(f"n{i}", a, f"keep{i}") for i, a in enumerate(addresses)],
    )


def by_id(datasette, table="places"):
    return {r["id"]: r for r in sql(datasette, f"select * from [{table}]")}


@pytest.mark.asyncio
async def test_registered_and_form(datasette, api_key):
    response = await request(datasette, "get", "/-/enrich/data/places", cookies=cookies(datasette))
    assert "Mollusk geocoding" in response.text
    assert "Mollusk reverse geocoding" in response.text
    form = await request(datasette, "get", f"/-/enrich/data/places/{SLUG}", cookies=cookies(datasette))
    assert form.status_code == 200
    for text in [
        'name="address_column"',
        'name="street_column"',
        'value="latitude"',
        'value="mollusk_status"',
        "geocoder.mollusk.io",
        'name="max_rows"',
    ]:
        assert text in form.text
    # The key is set in the environment, so the form does not ask for it.
    assert 'name="enrichment_secret"' not in form.text


@pytest.mark.asyncio
async def test_table_action_link(datasette, api_key):
    # The UI path in the README starts from the table's actions menu.
    page = await request(datasette, "get", "/data/places", cookies=cookies(datasette))
    assert "Enrich selected data" in page.text
    assert "/-/enrich/data/places" in page.text


@pytest.mark.asyncio
async def test_permission_required(datasette, api_key):
    response = await request(datasette, "get", f"/-/enrich/data/places/{SLUG}")
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_single_address_outcomes(datasette, mock_api, api_key):
    add_places(
        datasette,
        [
            "10 Main St, Columbus, OH 43215",
            "  10   main st,  columbus, oh 43215  ",  # same address after cleaning: sent once
            None,
            "   ",
            "1 NOMATCH Road",
            "5 AMBIGUOUS St",
            "BADADDR",
            "UNSUPPORTED corner",
        ],
    )
    job = await run_job(
        datasette,
        "places",
        SLUG,
        forward_form(
            candidates_column="mollusk_candidate_ids", parcel_column="mollusk_parcel_id", h3_column="mollusk_h3"
        ),
    )
    assert job["status"] == "finished"
    assert job["done_count"] == 8
    assert job["error_count"] == 0
    rows = by_id(datasette)
    assert rows[1]["mollusk_status"] == "matched"
    assert rows[1]["mollusk_precision"] == "rooftop"
    assert rows[1]["mollusk_normalized_address"].endswith("(MOCK)")
    assert rows[1]["mollusk_parcel_id"].startswith("mp_mock_")
    assert re.fullmatch(r"[0-9a-f]{15}", rows[1]["mollusk_h3"])
    assert rows[5]["mollusk_h3"] is None and rows[6]["mollusk_h3"] is None
    assert rows[1]["mollusk_geocoded_at"].endswith("Z")
    assert (rows[2]["latitude"], rows[2]["longitude"]) == (rows[1]["latitude"], rows[1]["longitude"])
    for i in (3, 4):
        assert rows[i]["mollusk_status"] == "invalid_input"
        assert rows[i]["latitude"] is None and rows[i]["longitude"] is None
    assert rows[5]["mollusk_status"] == "no_match"
    assert rows[6]["mollusk_status"] == "ambiguous"
    assert rows[6]["mollusk_candidate_ids"].startswith('["c1.')
    assert rows[7]["mollusk_status"] == "invalid_input"
    assert rows[8]["mollusk_status"] == "invalid_input"
    for i in (5, 6, 7, 8):
        assert rows[i]["latitude"] is None and rows[i]["longitude"] is None
    # Other columns untouched.
    assert [rows[i]["other"] for i in range(1, 9)] == [f"keep{i}" for i in range(8)]
    # Blank inputs are not sent; the duplicate is sent once.
    sent = mock_api.items_sent()
    assert len(sent) == 5
    assert len({s["id"] for s in sent}) == 5
    # Column types.
    types = {r["name"]: r["type"] for r in sql(datasette, "select * from pragma_table_info('places')")}
    assert types["latitude"] == "REAL" and types["mollusk_status"] == "TEXT" and types["mollusk_h3"] == "TEXT"
    # A new output column is added after the others.
    assert list(types)[-1] == "mollusk_h3"


@pytest.mark.asyncio
async def test_split_columns(datasette, mock_api, api_key):
    write(
        datasette,
        "insert into split (street, city, state, zip, note) values (?, ?, ?, ?, ?)",
        [
            ("10 Main St", "Boston", "MA", 2134, "a"),
            (None, None, "MA", None, "b"),
            (None, "Columbus", "OH", "43215", "c"),
        ],
    )
    form = forward_form(
        address_column="", street_column="street", city_column="city", state_column="state", zip_column="zip"
    )
    job = await run_job(datasette, "split", SLUG, form)
    assert job["status"] == "finished"
    rows = by_id(datasette, "split")
    assert rows[1]["mollusk_status"] == "matched"
    assert rows[2]["mollusk_status"] == "invalid_input"
    assert rows[3]["mollusk_status"] == "matched"
    sent = mock_api.items_sent()
    assert {k: v for k, v in sent[0].items() if k != "id"} == {
        "street": "10 Main St",
        "city": "Boston",
        "state": "MA",
        "zip": "02134",
    }
    assert len(sent) == 2
    assert rows[1]["note"] == "a"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides,message",
    [
        ({"street_column": "name"}, "not both"),
        ({"address_column": ""}, "Pick an address column"),
        ({"address_column": "", "city_column": "name"}, "street column is needed"),
        ({"address_column": "nope"}, "Not a column of this table"),
        ({"confirm_send": None}, "Tick this box"),
        ({"latitude_column": "address"}, "cannot be one of the input columns"),
        ({"latitude_column": "id"}, "primary key"),
        ({"longitude_column": "latitude"}, "its own name"),
        ({"status_column": "rowid"}, "reserved"),
        ({"normalized_column": " padded"}, "spaces"),
        ({"max_rows": "0"}, "1 or more"),
    ],
)
async def test_form_validation(datasette, api_key, overrides, message):
    response = await post_form(datasette, "places", SLUG, forward_form(**overrides))
    assert response.status_code == 200
    errors = form_errors(response.text)
    assert any(message in e for e in errors), errors
    assert not sql(datasette, "select name from sqlite_master where name = '_enrichment_jobs'") or not sql(
        datasette, "select * from _enrichment_jobs"
    )


@pytest.mark.asyncio
async def test_type_collisions(datasette, api_key):
    response = await post_form(datasette, "typed", SLUG, forward_form())
    errors = form_errors(response.text)
    assert any("latitude exists with type text" in e.lower() for e in errors), errors
    assert any("mollusk_status exists with type integer" in e.lower() for e in errors), errors
    response = await post_form(datasette, "gen", SLUG, forward_form())
    assert any("generated" in e for e in form_errors(response.text))


@pytest.mark.asyncio
async def test_existing_compatible_columns_are_reused(datasette, mock_api, api_key):
    write(datasette, "alter table places add column latitude float")
    write(datasette, "alter table places add column mollusk_status varchar(20)")
    add_places(datasette, ["1 A St"])
    job = await run_job(datasette, "places", SLUG, forward_form())
    assert job["status"] == "finished"
    assert by_id(datasette)[1]["mollusk_status"] == "matched"


@pytest.mark.asyncio
async def test_view_is_refused(datasette, api_key):
    response = await post_form(datasette, "places_view", SLUG, forward_form())
    assert any("ordinary tables" in e for e in form_errors(response.text))


@pytest.mark.asyncio
async def test_partial_batch(datasette, mock_api, api_key):
    add_places(
        datasette, ["1 Good St", "2 ITEMERR St", "3 FLAKY St", "4 BADREQ St", "5 ZEROPOINT St", "6 WEIRDCODE St"]
    )
    job = await run_job(datasette, "places", SLUG, forward_form())
    assert job["status"] == "finished"
    rows = by_id(datasette)
    assert rows[1]["mollusk_status"] == "matched"
    assert rows[2]["mollusk_status"] == "error"
    assert rows[3]["mollusk_status"] == "matched"  # not_answered once, then answered on the retry
    assert rows[4]["mollusk_status"] == "invalid_input"
    assert rows[5]["mollusk_status"] == "error"  # an answer of 0,0 is never written
    assert rows[6]["mollusk_status"] == "error"
    for i in (2, 4, 5, 6):
        assert rows[i]["latitude"] is None and rows[i]["longitude"] is None
    assert len(mock_api.calls) == 2
    assert {i["address"] for i in mock_api.calls[1]["json"]["addresses"]} == {"2 ITEMERR St", "3 FLAKY St"}
    errors = sql(datasette, "select row_pks, error from _enrichment_errors order by id")
    assert {e["error"] for e in errors} == {
        "Mollusk API item error internal",
        "Mollusk API answer had no usable point",
        "Mollusk API answer had an unknown code",
    }
    assert job["error_count"] == 3
    # No address text in the error log.
    assert not any("St" in e["error"] for e in errors)


@pytest.mark.asyncio
async def test_id_mismatch(datasette, mock_api, api_key):
    add_places(datasette, ["1 A St", "2 B St", "3 C St"])

    def mangle(results):
        results = list(reversed(results))  # order must not matter
        results[0]["id"] = "not-sent"  # was the answer for "3 C St"
        return results

    mock_api.mangle = mangle
    job = await run_job(datasette, "places", SLUG, forward_form())
    rows = by_id(datasette)
    assert rows[1]["mollusk_status"] == "matched"
    assert rows[1]["mollusk_normalized_address"].startswith("1 A ST")
    assert rows[2]["mollusk_normalized_address"].startswith("2 B ST")
    assert rows[3]["mollusk_status"] == "error"
    assert rows[3]["latitude"] is None
    assert job["error_count"] == 1


@pytest.mark.asyncio
async def test_timeout_pauses_then_resume(datasette, mock_api, api_key):
    add_places(datasette, ["1 A St", "2 B St"])
    mock_api.queue = [httpx.ReadTimeout("slow")]
    job = await run_job(datasette, "places", SLUG, forward_form())
    assert job["status"] == "paused"
    rows = by_id(datasette)
    assert rows[1]["mollusk_status"] is None and rows[1]["latitude"] is None
    progress = sql(datasette, "select message from _enrichment_progress where message like 'paused%'")
    assert "timeout" in progress[0]["message"]
    resume = await post_action(datasette, f"/-/enrich/data/-/jobs/{job['id']}/resume")
    assert resume.status_code in (302, 200), resume.text[:300]
    job = await wait(datasette, job["id"])
    assert job["status"] == "finished"
    assert by_id(datasette)[2]["mollusk_status"] == "matched"


@pytest.mark.asyncio
async def test_429_waits_and_finishes(datasette, mock_api, api_key):
    add_places(datasette, ["1 A St"])
    mock_api.queue = [rate_limited("2")]
    job = await run_job(datasette, "places", SLUG, forward_form())
    assert job["status"] == "finished"
    assert mock_api.sleeps == [2.0]
    assert by_id(datasette)[1]["mollusk_status"] == "matched"


@pytest.mark.asyncio
async def test_429_long_wait_pauses(datasette, mock_api, api_key):
    add_places(datasette, ["1 A St"])
    mock_api.queue = [rate_limited("600")]
    job = await run_job(datasette, "places", SLUG, forward_form())
    assert job["status"] == "paused"
    assert mock_api.sleeps == []


@pytest.mark.asyncio
async def test_quota_pauses(datasette, mock_api, api_key):
    add_places(datasette, ["1 A St"])
    mock_api.queue = [error_response(402, "quota_exceeded")]
    job = await run_job(datasette, "places", SLUG, forward_form())
    assert job["status"] == "paused"
    message = sql(datasette, "select message from _enrichment_progress where message like 'paused%'")[0]["message"]
    assert "quota_exceeded" in message
    assert by_id(datasette)[1]["mollusk_status"] is None


@pytest.mark.asyncio
async def test_auth_failure_cancels(datasette, mock_api, monkeypatch):
    monkeypatch.setenv("DATASETTE_SECRETS_MOLLUSK_API_KEY", "mgk_live_WRONGKEY_do_not_log")
    add_places(datasette, ["1 A St", "2 B St"])
    job = await run_job(datasette, "places", SLUG, forward_form())
    assert job["status"] == "cancelled"
    assert "invalid_key" in job["cancel_reason"]
    assert "WRONGKEY" not in job["cancel_reason"]
    assert by_id(datasette)[1]["mollusk_status"] is None


@pytest.mark.asyncio
async def test_forbidden_cancels(datasette, mock_api, api_key):
    add_places(datasette, ["1 A St"])
    mock_api.queue = [error_response(403, "key_revoked")]
    job = await run_job(datasette, "places", SLUG, forward_form())
    assert job["status"] == "cancelled"
    assert "key_revoked" in job["cancel_reason"]


@pytest.mark.asyncio
async def test_whole_call_refused_marks_rows_error(datasette, mock_api, api_key):
    add_places(datasette, ["1 A St"])
    mock_api.queue = [error_response(400, "bad_request")]
    job = await run_job(datasette, "places", SLUG, forward_form())
    assert job["status"] == "finished"
    row = by_id(datasette)[1]
    assert row["mollusk_status"] == "error" and row["latitude"] is None
    assert (
        sql(datasette, "select error from _enrichment_errors")[0]["error"]
        == "Mollusk API HTTP 400 bad_request (request_id mockreq0001)"
    )


@pytest.mark.asyncio
async def test_cancel_and_rerun(datasette, mock_api, api_key, monkeypatch):
    monkeypatch.setattr(_MolluskEnrichment, "batch_size", 2)
    add_places(datasette, [f"{i} Elm St" for i in range(1, 6)])
    path = datasette._test_path

    def cancel_during_first_call(request):
        # The user presses Cancel while the first batch is being answered.
        conn = sqlite3.connect(path)
        with conn:
            conn.execute("update _enrichment_jobs set status = 'cancelled'")
        conn.close()
        mock_api.calls.pop()  # handler() logs it again below
        return mock_api.handler(request)

    mock_api.queue = [cancel_during_first_call]
    job = await run_job(datasette, "places", SLUG, forward_form())
    assert job["status"] == "cancelled"
    done = [r for r in by_id(datasette).values() if r["mollusk_status"]]
    assert len(done) == 2  # the batch in flight was written, nothing after it
    sent_first = len(mock_api.items_sent())
    assert sent_first == 2

    job = await run_job(datasette, "places", SLUG, forward_form())
    assert job["status"] == "finished"
    assert all(r["mollusk_status"] == "matched" for r in by_id(datasette).values())
    assert len(mock_api.items_sent()) == 5  # the rerun sent only the 3 rows not done


@pytest.mark.asyncio
async def test_overwrite_policies(datasette, mock_api, api_key):
    add_places(datasette, ["1 A St", "2 NOMATCH St"])
    await run_job(datasette, "places", SLUG, forward_form())
    assert len(mock_api.items_sent()) == 2

    # Default: skip rows with coordinates, retry the no_match row.
    await run_job(datasette, "places", SLUG, forward_form())
    assert [i["address"] for i in mock_api.items_sent()[2:]] == ["2 NOMATCH St"]

    # skip_attempted: nothing to send.
    calls = len(mock_api.calls)
    await run_job(datasette, "places", SLUG, forward_form(overwrite="skip_attempted"))
    assert len(mock_api.calls) == calls

    # overwrite: everything again.
    write(datasette, "update places set latitude = 1.5 where id = 1")
    await run_job(datasette, "places", SLUG, forward_form(overwrite="overwrite"))
    assert len(mock_api.items_sent()) == 5
    assert by_id(datasette)[1]["latitude"] != 1.5


@pytest.mark.asyncio
async def test_max_rows(datasette, mock_api, api_key, monkeypatch):
    monkeypatch.setattr(_MolluskEnrichment, "batch_size", 2)
    add_places(datasette, [f"{i} Oak St" for i in range(1, 6)] + ["1 oak st"])
    job = await run_job(datasette, "places", SLUG, forward_form(max_rows="3"))
    assert job["status"] == "cancelled"
    assert "maximum of 3" in job["cancel_reason"]
    assert len(mock_api.items_sent()) == 3
    statuses = [r["mollusk_status"] for r in by_id(datasette).values()]
    assert statuses.count("matched") == 3


@pytest.mark.asyncio
async def test_composite_pk(datasette, mock_api, api_key):
    write(
        datasette,
        "insert into compound (region, code, address, keep) values (?, ?, ?, ?)",
        [("east", 1, "1 A St", "k1"), ("east", 2, "NOMATCH", "k2"), ("west", 1, "2 B St", "k3")],
    )
    job = await run_job(datasette, "compound", SLUG, forward_form())
    assert job["status"] == "finished"
    rows = {(r["region"], r["code"]): r for r in sql(datasette, "select * from compound")}
    assert rows[("east", 1)]["mollusk_normalized_address"].startswith("1 A ST")
    assert rows[("east", 2)]["mollusk_status"] == "no_match"
    assert rows[("west", 1)]["mollusk_normalized_address"].startswith("2 B ST")
    assert rows[("west", 1)]["keep"] == "k3"


@pytest.mark.asyncio
async def test_rowid_table(datasette, mock_api, api_key):
    write(
        datasette,
        "insert into plain (address, keep) values (?, ?)",
        [("1 A St", "x"), ("2 ITEMERR", "y"), ("3 C St", "z")],
    )
    job = await run_job(datasette, "plain", SLUG, forward_form())
    assert job["status"] == "finished"
    rows = sql(datasette, "select rowid, * from plain order by rowid")
    assert [r["mollusk_status"] for r in rows] == ["matched", "error", "matched"]
    assert [r["keep"] for r in rows] == ["x", "y", "z"]
    assert sql(datasette, "select row_pks from _enrichment_errors")[0]["row_pks"] == "[2]"


@pytest.mark.asyncio
async def test_malicious_identifiers(datasette, mock_api, api_key):
    table = 'odd "table"; drop table places; --'
    write(
        datasette,
        'insert into "odd ""table""; drop table places; --" ("addr ""x]") values (?)',
        [("1 A St",), ("NOMATCH",)],
    )
    write(datasette, "insert into places (address) values ('keep me')")
    form = forward_form(
        address_column='addr "x]',
        latitude_column='lat"; drop table places; --',
        longitude_column="lon]) values (1); --",
        status_column="status'",
    )
    job = await run_job(datasette, table, SLUG, form)
    assert job["status"] == "finished"
    rows = sql(datasette, 'select * from "odd ""table""; drop table places; --" order by id')
    assert rows[0]["status'"] == "matched"
    assert rows[0]['lat"; drop table places; --'] is not None
    assert rows[1]["status'"] == "no_match"
    assert sql(datasette, "select count(*) as n from places")[0]["n"] == 1


@pytest.mark.asyncio
async def test_immutable_database_refused(tmp_path, api_key):
    path = str(tmp_path / "data.db")
    sqlite3.connect(path).execute("create table places (id integer primary key, address text)").connection.close()
    ds = make_datasette([], immutables=[path])
    await ds.invoke_startup()
    ds._test_path = path
    response = await post_form(ds, "places", SLUG, forward_form())
    errors = form_errors(response.text)
    assert any("read-only" in e for e in errors), errors


@pytest.mark.asyncio
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root can write read-only files")
async def test_read_only_file_refused(tmp_path, api_key):
    path = tmp_path / "data.db"
    conn = sqlite3.connect(path)
    conn.execute("create table places (id integer primary key, address text)")
    conn.commit()
    conn.close()
    os.chmod(path, 0o444)
    try:
        ds = make_datasette([str(path)])
        await ds.invoke_startup()
        ds._test_path = str(path)
        response = await post_form(ds, "places", SLUG, forward_form())
        assert response.status_code == 200
        errors = form_errors(response.text)
        assert any("cannot be written" in e or "read-only" in e for e in errors), errors
    finally:
        os.chmod(path, 0o644)


@pytest.mark.asyncio
async def test_secret_entered_in_form_is_never_stored(datasette, mock_api):
    secret = "mgk_test_STASHED_SECRET_VALUE_123"
    mock_api.key = secret
    add_places(datasette, ["1 A St", "2 ITEMERR St"])
    form_page = await request(datasette, "get", f"/-/enrich/data/places/{SLUG}", cookies=cookies(datasette))
    assert 'name="enrichment_secret"' in form_page.text
    assert "https://geocoder.mollusk.io/dashboard" in form_page.text
    job = await run_job(datasette, "places", SLUG, forward_form(enrichment_secret=secret))
    assert job["status"] == "finished"
    assert mock_api.calls[0]["headers"]["authorization"] == f"Bearer {secret}"
    conn = sqlite3.connect(datasette._test_path)
    dump = "\n".join(conn.iterdump())
    conn.close()
    assert secret not in dump
    page = await request(datasette, "get", f"/-/enrich/data/-/jobs/{job['id']}", cookies=cookies(datasette))
    assert secret not in page.text
    assert FAKE_KEY not in dump


@pytest.mark.asyncio
async def test_missing_key_cancels(datasette, mock_api, api_key, monkeypatch):
    # A job whose key is gone (a stashed key after a restart, a removed secret) stops instead of calling.
    from datasette_enrichments import SecretError

    async def no_secret(self, datasette, config):
        raise SecretError("gone")

    monkeypatch.setattr(_MolluskEnrichment, "get_secret", no_secret)
    add_places(datasette, ["1 A St"])
    job = await run_job(datasette, "places", SLUG, forward_form())
    assert job["status"] == "cancelled"
    assert "No Mollusk API key" in job["cancel_reason"]
    assert mock_api.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("plugin_config", [{"base_url": "http://localhost:9999"}])
async def test_base_url_from_plugin_config(datasette, mock_api, api_key, plugin_config):
    add_places(datasette, ["1 A St"])
    await run_job(datasette, "places", SLUG, forward_form())
    assert mock_api.calls[0]["path"] == "/v1/geocode/bulk"
    assert by_id(datasette)[1]["mollusk_status"] == "matched"


@pytest.mark.asyncio
async def test_failed_item_retry_keeps_first_answers(datasette, mock_api, api_key):
    add_places(datasette, ["1 A St", "2 FLAKY St"])

    def fail_second_call(request):
        return error_response(503, "not_available")

    # First call answers normally; the retry of the not_answered item fails twice (503, then 503 again).
    mock_api.queue = []
    original = mock_api.handler

    def handler(request):
        if len(mock_api.calls) >= 1:
            mock_api.calls.append({"path": request.url.path, "json": None, "headers": {}})
            return fail_second_call(request)
        return original(request)

    mock_api.handler = handler
    job = await run_job(datasette, "places", SLUG, forward_form())
    assert job["status"] == "finished"
    rows = by_id(datasette)
    assert rows[1]["mollusk_status"] == "matched"
    assert rows[2]["mollusk_status"] == "error"
