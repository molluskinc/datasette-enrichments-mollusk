"""Make samples/sample-geocoded-MOCK.db: sample.db enriched by this plugin against a MOCK Mollusk API.

    python samples/make_mock_geocoded.py

NOTHING IN THE RESULT COMES FROM MOLLUSK. The mock (tests/mock_mollusk.py) answers each address with the USGS source
point of that facility and a made-up "(MOCK)" normalized address, and each point with a made-up address. It shows
what the plugin writes and lets datasette-cluster-map draw a map without a key. A copy geocoded with a real key
will replace it.

The script drives the real enrichments through Datasette's own UI routes, exactly as a user would.
"""

from __future__ import annotations

import asyncio
import csv
import shutil
import sqlite3
import sys
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent / "tests"))

from datasette.app import Datasette  # noqa: E402
from mock_mollusk import FAKE_KEY, MockMollusk  # noqa: E402

from datasette_enrichments_mollusk import _MolluskEnrichment  # noqa: E402

SOURCE = HERE / "sample.db"
OUT = HERE / "sample-geocoded-MOCK.db"
NOTICE = (
    "MOCK DATA. Every value in the mollusk_* columns, latitude and longitude was written by "
    "datasette-enrichments-mollusk against a MOCK Mollusk API, not by Mollusk Geocoder. latitude/longitude are the "
    "USGS source points echoed back by the mock; mollusk_normalized_address and the reverse geocoding columns are "
    "made up. A copy geocoded with a real key will replace this file."
)


async def run(ds: Datasette, table: str, slug: str, form: dict) -> None:
    cookies = {"ds_actor": ds.sign({"a": {"id": "root"}}, "actor")}
    url = f"/-/enrich/sample-geocoded-MOCK/{table}/{slug}"
    page = await ds.client.get(url, cookies=cookies)
    token = page.cookies.get("ds_csrftoken")
    if token:
        cookies["ds_csrftoken"] = token
        form = dict(form, csrftoken=token)
    response = await ds.client.post(url, cookies=cookies, data=form)
    assert response.status_code == 302, response.text[:500]
    job_id = int(response.headers["location"].split("=")[-1])
    db = ds.get_database("sample-geocoded-MOCK")
    for _ in range(1000):
        status = (await db.execute("select status from _enrichment_jobs where id = ?", (job_id,))).first()[0]
        if status in ("finished", "cancelled", "paused"):
            assert status == "finished", status
            await asyncio.sleep(0.1)
            return
        await asyncio.sleep(0.05)
    raise SystemExit("job did not finish")


async def main() -> None:
    points = {}
    with (HERE / "facilities.csv").open() as fh:
        fh.readline()
        for r in csv.DictReader(fh):
            text = ", ".join(v for v in (r["address"], r["city"], r["state"], r["zip"]) if v)
            points[" ".join(text.split())] = (float(r["usgs_latitude"]), float(r["usgs_longitude"]))
    mock = MockMollusk(points=points)
    _MolluskEnrichment.http_transport = mock.transport

    OUT.unlink(missing_ok=True)
    shutil.copy(SOURCE, OUT)
    import os

    os.environ["DATASETTE_SECRETS_MOLLUSK_API_KEY"] = FAKE_KEY
    ds = Datasette([str(OUT)])
    ds.root_enabled = True
    await ds.invoke_startup()
    await run(
        ds,
        "facilities",
        "mollusk-geocode",
        {
            "street_column": "address",
            "city_column": "city",
            "state_column": "state",
            "zip_column": "zip",
            "parcel_column": "mollusk_parcel_id",
            "overwrite": "skip",
            "confirm_send": "y",
        },
    )
    await run(ds, "facility_points", "mollusk-reverse-geocode", {"overwrite": "skip", "confirm_send": "y"})

    conn = sqlite3.connect(OUT)
    with conn:
        # Keep only the data: the job history of this run is of no use to readers.
        for t in ("_enrichment_jobs", "_enrichment_progress", "_enrichment_errors", "_enrichment_activity"):
            conn.execute(f"drop table if exists {t}")
        conn.execute("create table about_this_file (notice text)")
        conn.execute("insert into about_this_file values (?)", (NOTICE,))
    conn.execute("vacuum")
    counts = conn.execute("select mollusk_status, count(*) from facilities group by 1").fetchall()
    conn.close()
    print(f"{OUT}: {counts}; {len(mock.items_sent())} items sent to the MOCK API")


if __name__ == "__main__":
    asyncio.run(main())
