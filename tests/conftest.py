import asyncio
import re
import sqlite3
import sys
from html import unescape
from pathlib import Path

import pytest
import pytest_asyncio
from datasette import version as datasette_version
from datasette.app import Datasette
from datasette.utils import tilde_encode

sys.path.insert(0, str(Path(__file__).parent))

from mock_mollusk import FAKE_KEY, MockMollusk  # noqa: E402

from datasette_enrichments_mollusk import _MolluskEnrichment  # noqa: E402

TERMINAL = {"finished", "cancelled", "paused"}


@pytest.fixture(autouse=True)
def no_real_key(monkeypatch):
    # Never pick up a key from the machine running the tests.
    for name in ("DATASETTE_SECRETS_MOLLUSK_API_KEY", "MOLLUSK_API_KEY"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def api_key(monkeypatch):
    monkeypatch.setenv("DATASETTE_SECRETS_MOLLUSK_API_KEY", FAKE_KEY)
    return FAKE_KEY


@pytest.fixture
def mock_api(monkeypatch):
    mock = MockMollusk()
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(_MolluskEnrichment, "http_transport", mock.transport)
    monkeypatch.setattr(_MolluskEnrichment, "sleep", staticmethod(fake_sleep))
    mock.sleeps = sleeps
    return mock


def create_db(path):
    conn = sqlite3.connect(path)
    with conn:
        conn.executescript(
            """
            create table places (id integer primary key, name text, address text, other text);
            create table split (id integer primary key, street text, city text, state text, zip, note text);
            create table compound (region text, code integer, address text, keep text, primary key (region, code));
            create table plain (address text, keep text);
            create table typed (id integer primary key, address text, latitude text, mollusk_status integer);
            create table gen (id integer primary key, address text, latitude real generated always as (1.0) virtual);
            create table points (id integer primary key, lat, lon, note text);
            create view places_view as select * from places;
            """
        )
        conn.execute('create table "odd ""table""; drop table places; --" (id integer primary key, "addr ""x]" text)')
    conn.close()


DATASETTE_1 = datasette_version.__version__.startswith("1.")


def make_datasette(paths, plugin_config=None, immutables=None):
    # Only root may see the database. Datasette 1.0 reads permissions from config, 0.65 from metadata.
    settings = {"databases": {"data": {"allow": {"id": "root"}}}}
    if plugin_config:
        settings["plugins"] = {"datasette-enrichments-mollusk": plugin_config}
    kwargs = {"immutables": immutables} if immutables else {}
    if DATASETTE_1:
        ds = Datasette(paths, config=settings, **kwargs)
    else:
        ds = Datasette(paths, metadata=settings, **kwargs)
    ds.root_enabled = True
    return ds


@pytest.fixture
def plugin_config():
    return None


@pytest_asyncio.fixture
async def datasette(tmp_path, plugin_config):
    path = str(tmp_path / "data.db")
    create_db(path)
    ds = make_datasette([path], plugin_config)
    ds._test_path = path
    await ds.invoke_startup()
    return ds


def sql(datasette, query, params=()):
    conn = sqlite3.connect(datasette._test_path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(query, params).fetchall()]
    finally:
        conn.close()


def write(datasette, query, params=()):
    conn = sqlite3.connect(datasette._test_path)
    with conn:
        if isinstance(params, list):
            conn.executemany(query, params)
        else:
            conn.execute(query, params)
    conn.close()


def cookies(datasette):
    return {"ds_actor": datasette.sign({"a": {"id": "root"}}, "actor")}


async def request(datasette, method, url, **kwargs):
    """A request through Datasette's test client.

    Datasette 0.65 refreshes its in-memory _internal database (shared-cache SQLite) on every request; a request
    that lands while the enrichment's background job is doing the same can fail at once with "database table is
    locked: sqlite_master", before any view code runs. When it hits the table JSON request that datasette-enrichments
    0.5 makes inside its own view, that view fails with KeyError 'filtered_table_rows_count' instead. Retry those
    few times (nothing was written); any other response is returned. Seen with Python 3.10 only.
    """
    transient = ("table is locked", "filtered_table_rows_count")
    for _ in range(5):
        response = await getattr(datasette.client, method)(url, **kwargs)
        if not (response.status_code == 500 and any(t in response.text for t in transient)):
            return response
        await asyncio.sleep(0.05)
    return response


async def post_form(datasette, table, slug, data, query=""):
    c = cookies(datasette)
    url = f"/-/enrich/data/{tilde_encode(table)}/{slug}{query}"
    get = await request(datasette, "get", url, cookies=c)
    assert get.status_code == 200, get.text[:500]
    token = get.cookies.get("ds_csrftoken")
    if token:
        c["ds_csrftoken"] = token
        data = dict(data, csrftoken=token)
    return await request(datasette, "post", url, cookies=c, data=data)


async def post_action(datasette, path):
    """POST a job action (pause, resume, cancel) with a CSRF token where this Datasette wants one."""
    c = cookies(datasette)
    page = await request(datasette, "get", path.rsplit("/", 1)[0], cookies=c)
    token = page.cookies.get("ds_csrftoken")
    data = {}
    if token:
        c["ds_csrftoken"] = token
        data["csrftoken"] = token
    return await request(datasette, "post", path, cookies=c, data=data)


async def run_job(datasette, table, slug, data, query=""):
    """Start an enrichment through the UI form and wait until it stops. Returns the job row."""
    response = await post_form(datasette, table, slug, data, query)
    assert response.status_code == 302, form_errors(response.text) or response.text[:2000]
    job_id = int(response.headers["location"].split("=")[-1])
    return await wait(datasette, job_id)


def form_errors(html):
    """The error messages a rendered config form shows."""
    return [
        unescape(m)
        for m in re.findall(
            r"<li>(.*?)</li>", "".join(re.findall(r'<ul class="errors"[^>]*>(.*?)</ul>', html, re.S)), re.S
        )
    ]


async def wait(datasette, job_id, timeout=10):
    db = datasette.get_database("data")
    for _ in range(int(timeout / 0.02)):
        row = (await db.execute("select * from _enrichment_jobs where id = ?", (job_id,))).first()
        if row and row["status"] in TERMINAL:
            # Let the worker finish any write it started after setting the status.
            await asyncio.sleep(0.05)
            return dict((await db.execute("select * from _enrichment_jobs where id = ?", (job_id,))).first())
        await asyncio.sleep(0.02)
    raise AssertionError(f"job {job_id} did not stop")


def forward_form(**overrides):
    data = {
        "address_column": "address",
        "street_column": "",
        "city_column": "",
        "state_column": "",
        "zip_column": "",
        "latitude_column": "latitude",
        "longitude_column": "longitude",
        "status_column": "mollusk_status",
        "precision_column": "mollusk_precision",
        "normalized_column": "mollusk_normalized_address",
        "geocoded_at_column": "mollusk_geocoded_at",
        "parcel_column": "",
        "candidates_column": "",
        "h3_column": "",
        "overwrite": "skip",
        "max_rows": "",
        "confirm_send": "y",
    }
    data.update(overrides)
    return {k: v for k, v in data.items() if v is not None}


def reverse_form(**overrides):
    data = {
        "latitude_column": "lat",
        "longitude_column": "lon",
        "address_out_column": "mollusk_address",
        "street_out_column": "mollusk_street",
        "city_out_column": "mollusk_city",
        "state_out_column": "mollusk_state",
        "zip_out_column": "mollusk_zip",
        "distance_column": "mollusk_distance_m",
        "status_column": "mollusk_reverse_status",
        "precision_column": "mollusk_reverse_precision",
        "reversed_at_column": "mollusk_reversed_at",
        "parcel_column": "",
        "overwrite": "skip",
        "max_rows": "",
        "confirm_send": "y",
    }
    data.update(overrides)
    return {k: v for k, v in data.items() if v is not None}
