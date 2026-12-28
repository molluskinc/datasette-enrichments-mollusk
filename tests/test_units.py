"""Unit tests of input cleaning, answer mapping and schema checks."""

import sqlite3

import pytest

from datasette_enrichments_mollusk import (
    ERROR,
    INVALID_INPUT,
    MATCHED,
    MolluskGeocodeEnrichment,
    MolluskReverseGeocodeEnrichment,
    _base_url,
    _clean_text,
    _clean_zip,
    _coordinate,
)
from datasette_enrichments_mollusk._schema import (
    affinity,
    column_problems,
    probe_writable,
    quote_identifier,
    table_info,
    valid_column_name,
)

FWD = MolluskGeocodeEnrichment()
REV = MolluskReverseGeocodeEnrichment()


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, None),
        ("", None),
        ("   \t\n ", None),
        ("  10   Main\tSt  ", "10 Main St"),
        (42, "42"),
        (42.0, "42"),
        (float("nan"), None),
        (True, None),
        ({"$base64": True, "encoded": "AA=="}, None),
    ],
)
def test_clean_text(value, expected):
    assert _clean_text(value) == expected


@pytest.mark.parametrize(
    "value,expected", [(2134, "02134"), (2134.0, "02134"), ("02134", "02134"), (" 43215 ", "43215")]
)
def test_clean_zip(value, expected):
    assert _clean_zip(value) == expected


@pytest.mark.parametrize(
    "value,limit,expected",
    [
        (40.5, 90, 40.5),
        ("  40.5 ", 90, 40.5),
        (-90, 90, -90.0),
        (90.0001, 90, None),
        (-181, 180, None),
        ("abc", 90, None),
        ("", 90, None),
        (None, 90, None),
        (float("inf"), 90, None),
        (True, 90, None),
    ],
)
def test_coordinate(value, limit, expected):
    assert _coordinate(value, limit) == expected


def test_prepare_forward_single_and_split():
    config = {"address_column": "a"}
    p = FWD.prepare({"a": "  10  Main St "}, config)
    assert p.item == {"address": "10 Main St"}
    assert FWD.prepare({"a": "10 MAIN st"}, config).key == p.key  # duplicates ignore case
    assert FWD.prepare({"a": None}, config).local_status == INVALID_INPUT
    assert FWD.prepare({"a": "x" * 513}, config).local_status == INVALID_INPUT

    split = {"street_column": "s", "city_column": "c", "state_column": "st", "zip_column": "z"}
    p = FWD.prepare({"s": "10 Main St", "c": " Boston ", "st": "MA", "z": 2134}, split)
    assert p.item == {"street": "10 Main St", "city": "Boston", "state": "MA", "zip": "02134"}
    assert FWD.prepare({"s": None, "c": None, "st": "MA", "z": None}, split).local_status == INVALID_INPUT
    assert FWD.prepare({"s": None, "c": None, "st": "OH", "z": "43215"}, split).item == {"state": "OH", "zip": "43215"}


def test_prepare_reverse():
    config = {"latitude_column": "y", "longitude_column": "x"}
    assert REV.prepare({"y": 40.1, "x": -83.0}, config).item == {"lat": 40.1, "lon": -83.0}
    assert REV.prepare({"y": "40.1", "x": "-83"}, config).item == {"lat": 40.1, "lon": -83.0}
    for bad in [(None, -83), (40, None), ("abc", -83), (91, -83), (40, 181), (0, 0), (0.0, "0")]:
        assert REV.prepare({"y": bad[0], "x": bad[1]}, config).local_status == INVALID_INPUT


def test_forward_values_never_zero_zero():
    status, values, message = FWD.values_for({"code": "OK", "lat": 0, "lon": 0}, {})
    assert status == ERROR and values == {} and message
    status, values, _ = FWD.values_for({"code": "OK", "lat": "40", "lon": None}, {})
    assert status == ERROR
    status, values, _ = FWD.values_for({"code": "OK", "lat": 95, "lon": -83}, {})
    assert status == ERROR
    status, values, _ = FWD.values_for(
        {"code": "APPROXIMATE", "accuracy": "zip", "lat": 30.27, "lon": -97.74, "address": {"formatted": "TX 78701"}},
        {},
    )
    assert status == MATCHED
    assert values["latitude_column"] == 30.27
    assert values["precision_column"] == "zip"
    assert "h3_column" not in values  # the answer had no h3


def test_forward_h3():
    answer = {"code": "OK", "accuracy": "rooftop", "lat": 30.000203, "lon": -139.998951, "h3": "8f364267116ab74"}
    assert FWD.values_for(answer, {})[1]["h3_column"] == "8f364267116ab74"
    # Not in the documented form: not written.
    assert "h3_column" not in FWD.values_for(dict(answer, h3="8F364267116AB74"), {})[1]
    assert "h3_column" not in FWD.values_for(dict(answer, h3=123), {})[1]
    # Opt-in like the parcel column, and the last output: earlier outputs keep their places.
    keys = [o[0] for o in FWD.outputs]
    assert keys[-1] == "h3_column" and FWD.outputs[-1][3:] == ("TEXT", True)
    assert keys[:-1] == [
        "latitude_column",
        "longitude_column",
        "status_column",
        "precision_column",
        "normalized_column",
        "geocoded_at_column",
        "parcel_column",
        "candidates_column",
    ]
    assert FWD.output_columns({})[-1][0] != "mollusk_h3"  # not added unless named


def test_unknown_code_is_error():
    assert FWD.values_for({"code": "NEW_THING"}, {})[0] == ERROR
    assert REV.values_for({"code": None}, {})[0] == ERROR


def test_reverse_values():
    status, values, _ = REV.values_for(
        {
            "code": "OK",
            "accuracy": "nearest_address",
            "distance_m": 3,
            "address": {
                "house_number": "10",
                "street": "Main St",
                "city": "X",
                "state": "OH",
                "zip": "1",
                "formatted": "F",
            },
        },
        {},
    )
    assert status == MATCHED
    assert values["street_out_column"] == "10 Main St"
    assert values["distance_column"] == 3.0
    assert REV.values_for({"code": "OK", "address": {}}, {})[0] == ERROR
    assert REV.values_for({"code": "NO_MATCH"}, {}) == ("no_match", {}, None)


def test_affinity():
    assert affinity("INTEGER") == "INTEGER"
    assert affinity("varchar(10)") == "TEXT"
    assert affinity("") == "BLOB"
    assert affinity("double precision") == "REAL"
    assert affinity("decimal(10,5)") == "NUMERIC"


def test_quote_identifier():
    assert quote_identifier('a"b') == '"a""b"'
    with pytest.raises(ValueError):
        quote_identifier("a\x00b")


@pytest.mark.parametrize("name", ["", " lat", "lat ", "rowid", "OID", "sqlite_x", "a\nb", "x" * 129])
def test_invalid_column_names(name):
    assert valid_column_name(name)


def test_column_problems():
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "create table t (id integer primary key, address text, lat text, n integer, g real generated always as (1) virtual, free)"
    )
    info = table_info(conn, "t")
    problems = column_problems(
        info,
        [
            ("lat", "REAL"),
            ("n", "TEXT"),
            ("g", "REAL"),
            ("address", "TEXT"),
            ("id", "TEXT"),
            ("free", "REAL"),
            ("New", "TEXT"),
            ("new", "TEXT"),
        ],
        ["address"],
    )
    assert "lat" in problems and "TEXT" in problems["lat"]
    assert "n" in problems
    assert "generated" in problems["g"]
    assert "input" in problems["address"]
    assert "primary key" in problems["id"]
    assert "free" not in problems  # untyped column takes anything
    assert "New" not in problems and "new" in problems  # same name, different case


def test_table_info_kinds():
    conn = sqlite3.connect(":memory:")
    conn.execute("create table t (a)")
    conn.execute("create view v as select * from t")
    assert table_info(conn, "t").kind == "table"
    assert table_info(conn, "v").kind == "view"
    assert not table_info(conn, "nope").exists


def test_probe_writable(tmp_path):
    path = tmp_path / "ro.db"
    conn = sqlite3.connect(path)
    conn.execute("create table t (a)")
    conn.commit()
    assert probe_writable(conn) is None
    assert conn.execute("select count(*) from sqlite_master where name like '%probe%'").fetchone()[0] == 0
    conn.close()
    ro = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    assert "cannot be written" in probe_writable(ro)


class FakeDatasette:
    def __init__(self, config):
        self.config = config

    def plugin_config(self, name):
        return self.config


def test_base_url():
    assert _base_url(FakeDatasette(None)) == "https://geocoder.mollusk.io"
    assert _base_url(FakeDatasette({"base_url": "http://localhost:8080"})) == "http://localhost:8080"
    with pytest.raises(ValueError):
        _base_url(FakeDatasette({"base_url": "http://example.com"}))
