"""Fetch ~200 public facilities in Ohio from the USGS National Structures Dataset into facilities.csv.

Source: USGS The National Map, National Structures Dataset (public domain, U.S. Government work),
https://carto.nationalmap.gov/arcgis/rest/services/structures/MapServer

    python samples/fetch_facilities.py

Writes samples/facilities.csv with the fetch date. build_sample_db.py turns that CSV into sample.db.
"""

from __future__ import annotations

import csv
import json
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path

SERVICE = "https://carto.nationalmap.gov/arcgis/rest/services/structures/MapServer"
# Layer id, kind, how many.
LAYERS = [(23, "School", 80), (3, "Post Office", 70), (4, "City/Town Hall", 50)]
STATE = "OH"
OUT = Path(__file__).with_name("facilities.csv")


def fetch(layer: int, count: int) -> list[dict]:
    params = {
        "where": f"STATE = '{STATE}' AND ADDRESS IS NOT NULL AND CITY IS NOT NULL AND ZIPCODE IS NOT NULL",
        "outFields": "PERMANENT_IDENTIFIER,NAME,ADDRESS,CITY,STATE,ZIPCODE,OBJECTID",
        "orderByFields": "OBJECTID",
        "returnGeometry": "true",
        "outSR": "4326",
        "resultRecordCount": str(count * 3),
        "f": "json",
    }
    url = f"{SERVICE}/{layer}/query?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=60) as response:
        data = json.load(response)
    features = data["features"]
    # Every third feature, so the sample spreads over the state instead of one county.
    return features[::3][:count]


def main() -> None:
    rows = []
    for layer, kind, count in LAYERS:
        for f in fetch(layer, count):
            a = {k.lower(): v for k, v in f["attributes"].items()}
            rows.append(
                {
                    "usgs_id": a["permanent_identifier"],
                    "name": (a["name"] or "").strip(),
                    "kind": kind,
                    "address": (a["address"] or "").strip(),
                    "city": (a["city"] or "").strip(),
                    "state": (a["state"] or "").strip(),
                    "zip": str(a["zipcode"] or "").strip()[:5],
                    "usgs_latitude": round(f["geometry"]["y"], 6),
                    "usgs_longitude": round(f["geometry"]["x"], 6),
                }
            )
    with OUT.open("w", newline="") as fh:
        fh.write(
            f"# USGS National Structures Dataset (public domain), fetched {date.today().isoformat()} from {SERVICE}\n"
        )
        writer = csv.DictWriter(fh, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    print(f"{len(rows)} rows -> {OUT}")


if __name__ == "__main__":
    main()
