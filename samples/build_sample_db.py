"""Build samples/sample.db from samples/facilities.csv (see fetch_facilities.py for the source).

    python samples/build_sample_db.py

Tables:
  facilities       200 public facilities in Ohio: name, kind and address (street/city/state/zip, and the same
                   address on one line in full_address). No coordinates: geocode them with "Mollusk geocoding".
  facility_points  The USGS points of the same facilities, latitude/longitude only: the reverse geocoding demo.
"""

from __future__ import annotations

import csv
import sqlite3
from pathlib import Path

HERE = Path(__file__).parent
CSV = HERE / "facilities.csv"
DB = HERE / "sample.db"


def main() -> None:
    with CSV.open() as fh:
        header = fh.readline()
        assert header.startswith("# "), "facilities.csv starts with its source line"
        rows = list(csv.DictReader(fh))
    DB.unlink(missing_ok=True)
    conn = sqlite3.connect(DB)
    with conn:
        conn.executescript(
            """
            create table facilities (
                id integer primary key,
                usgs_id text,
                name text,
                kind text,
                address text,
                city text,
                state text,
                zip text,
                full_address text
            );
            create table facility_points (
                id integer primary key,
                usgs_id text,
                latitude real,
                longitude real
            );
            """
        )
        for i, r in enumerate(rows, 1):
            full = f"{r['address']}, {r['city']}, {r['state']} {r['zip']}"
            conn.execute(
                "insert into facilities values (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (i, r["usgs_id"], r["name"], r["kind"], r["address"], r["city"], r["state"], r["zip"], full),
            )
            conn.execute(
                "insert into facility_points values (?, ?, ?, ?)",
                (i, r["usgs_id"], float(r["usgs_latitude"]), float(r["usgs_longitude"])),
            )
    conn.execute("vacuum")
    conn.close()
    print(f"{len(rows)} facilities -> {DB}")


if __name__ == "__main__":
    main()
