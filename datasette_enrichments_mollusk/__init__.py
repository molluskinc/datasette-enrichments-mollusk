"""Datasette enrichments that geocode and reverse geocode rows with Mollusk Geocoder."""

from __future__ import annotations

import asyncio
import json
import math
import re
import sqlite3
from collections import OrderedDict
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

import httpx
from datasette_enrichments import Enrichment, SecretError
from datasette_secrets import Secret
from markupsafe import Markup
from wtforms import BooleanField, Form, IntegerField, SelectField, StringField
from wtforms.validators import NumberRange
from wtforms.validators import Optional as OptionalValidator

from . import _api
from ._schema import (
    TableInfo,
    add_missing_columns,
    column_problems,
    probe_writable,
    quote_identifier,
    table_info,
)
from ._version import __version__

if TYPE_CHECKING:  # pragma: no cover
    from datasette.app import Datasette
    from datasette.database import Database

__all__ = ["MolluskGeocodeEnrichment", "MolluskReverseGeocodeEnrichment", "__version__"]

PLUGIN_NAME = "datasette-enrichments-mollusk"
SECRET_NAME = "MOLLUSK_API_KEY"
OBTAIN_URL = "https://geocoder.mollusk.io/dashboard"

# Row statuses written to the status column.
MATCHED = "matched"
AMBIGUOUS = "ambiguous"
NO_MATCH = "no_match"
INVALID_INPUT = "invalid_input"
ERROR = "error"
STATUSES = (MATCHED, AMBIGUOUS, NO_MATCH, INVALID_INPUT, ERROR)

# The API's answer codes (Answer.code) mapped to row statuses.
CODE_TO_STATUS = {
    "OK": MATCHED,
    "APPROXIMATE": MATCHED,
    "AMBIGUOUS": AMBIGUOUS,
    "NO_MATCH": NO_MATCH,
    "UNSUPPORTED": INVALID_INPUT,
    "BAD_ADDRESS": INVALID_INPUT,
}
# Per-item errors of a bulk call. bad_request is not counted and will not change on a retry; not_answered and
# internal are not counted either and are worth one more try.
RETRYABLE_ITEM_ERRORS = {"not_answered", "internal"}

OVERWRITE_CHOICES_TAIL = [
    ("skip_attempted", "Skip rows that already have any Mollusk status (do not retry failures)"),
    ("overwrite", "Process every row again and overwrite earlier results"),
]

# The forward API refuses text over 512 bytes as BAD_ADDRESS and counts it; we answer that ourselves.
MAX_INPUT_BYTES = 512


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clean_text(value: Any) -> Optional[str]:
    """A cell as input text: whitespace collapsed, empty as None. Blobs and other shapes are not text."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        text = str(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            return None
        text = str(int(value)) if value.is_integer() else str(value)
    elif isinstance(value, str):
        text = value
    else:
        return None
    text = " ".join(text.split())
    return text or None


def _clean_zip(value: Any) -> Optional[str]:
    # A ZIP stored as a number loses its leading zeros ("02134" -> 2134): put them back.
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        value = int(value)
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 100000:
        return f"{value:05d}"
    return _clean_text(value)


def _coordinate(value: Any, limit: float) -> Optional[float]:
    """A cell as a coordinate within +-limit, or None. Numeric text is accepted; nothing is guessed."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(number) or abs(number) > limit:
        return None
    return number


# The H3 cell (v4, resolution 15) of an answer's point, as the API gives it.
_H3_CELL = re.compile(r"[0-9a-f]{15}")


def _usable_point(answer: Dict[str, Any]) -> Optional[Tuple[float, float]]:
    lat = _coordinate(answer.get("lat"), 90)
    lon = _coordinate(answer.get("lon"), 180)
    if lat is None or lon is None or (lat == 0 and lon == 0):
        return None
    return lat, lon


def _base_url(datasette) -> str:
    config = datasette.plugin_config(PLUGIN_NAME) or {}
    url = config.get("base_url") or _api.DEFAULT_BASE_URL
    parts = urlsplit(url)
    local = parts.hostname in ("localhost", "127.0.0.1", "::1")
    if parts.scheme != "https" and not (parts.scheme == "http" and local):
        raise ValueError("base_url must be an https:// URL")
    return url


class _Prepared:
    """What to do with one eligible row: a local status without a call, or an item to send."""

    __slots__ = ("local_status", "item", "key")

    def __init__(self, local_status: Optional[str] = None, item: Optional[dict] = None, key: Any = None):
        self.local_status = local_status
        self.item = item
        self.key = key


class _MolluskEnrichment(Enrichment):
    """Shared machinery: config form pieces, schema checks, the bulk call and the batch write."""

    batch_size = 100  # Rows a batch; one bulk call each (the API takes up to 1,000).
    log_traceback = False  # Tracebacks could hold input values; our messages are enough.
    secret = Secret(
        name=SECRET_NAME,
        description="A Mollusk Geocoder API key (mgk_live_...)",
        obtain_url=OBTAIN_URL,
        obtain_label="Get a key",
    )

    # Tests replace these: an httpx transport (MockTransport) and the sleep used between retries.
    http_transport: Optional[httpx.AsyncBaseTransport] = None
    sleep = staticmethod(asyncio.sleep)

    # Set by subclasses.
    endpoint: str = ""
    items_key: str = ""
    # (config key, label, default, SQL type, optional?)
    outputs: Sequence[Tuple[str, str, str, str, bool]] = ()
    status_key: str = ""
    time_key: str = ""
    done_keys: Sequence[str] = ()  # Output columns that, all filled, mean the row is done ("skip").
    skip_label: str = ""
    noun: str = ""
    input_keys: Sequence[str] = ()

    # ---- config ---------------------------------------------------------------------------------------------

    def input_columns(self, config: dict) -> List[str]:
        raise NotImplementedError

    def output_columns(self, config: dict) -> List[Tuple[str, str]]:
        """[(column name, SQL type)] for the configured outputs, optional ones only when named."""
        result = []
        for key, _label, default, sql_type, optional in self.outputs:
            name = config.get(key)
            if name is None and not optional:
                name = default
            if isinstance(name, str):
                name = name.strip() if optional else name
            if name:
                result.append((name, sql_type))
        return result

    def _out(self, config: dict, key: str) -> Optional[str]:
        for k, _label, default, _t, optional in self.outputs:
            if k == key:
                value = config.get(key)
                if value is None and not optional:
                    value = default
                if isinstance(value, str) and optional:
                    value = value.strip()
                return value or None
        return None

    async def _schema_facts(self, db: Database, table: str) -> Tuple[TableInfo, Optional[str]]:
        info = await db.execute_fn(lambda conn: table_info(conn, table))
        problem = None
        if not db.is_mutable:
            problem = "This database is read-only (opened as immutable). Open it as a writable database to enrich it."
        elif not info.exists:
            problem = "This table does not exist."
        elif info.kind != "table":
            problem = "Only ordinary tables can be enriched, not a {}.".format(info.kind or "view")
        else:
            problem = await db.execute_write_fn(probe_writable)
        return info, problem

    def _shared_fields(self, info: TableInfo, total_rows: Optional[int], done_rows: Optional[int]):
        estimate = "Leave blank for no limit."
        if total_rows is not None:
            estimate = (
                "This table has {:,} row{}{}. Each {} sent counts as one record of your Mollusk plan "
                "(the same {} twice in a batch is sent once). Leave blank for no limit.".format(
                    total_rows,
                    "" if total_rows == 1 else "s",
                    f" ({done_rows:,} already done and skipped by default)" if done_rows else "",
                    self.noun,
                    self.noun,
                )
            )
        return {
            "overwrite": SelectField(
                "Rows already processed",
                choices=[("skip", self.skip_label)] + OVERWRITE_CHOICES_TAIL,
                default="skip",
            ),
            "max_rows": IntegerField(
                f"Maximum {self.noun}s to send",
                description=estimate,
                validators=[OptionalValidator(), NumberRange(min=1, message="Enter a number of 1 or more.")],
            ),
            "confirm_send": BooleanField(
                "Send to Mollusk",
                description=Markup(
                    "The selected columns of every row in this run are sent over HTTPS to Mollusk Geocoder "
                    '(<a href="https://geocoder.mollusk.io" target="_blank" rel="noopener">geocoder.mollusk.io</a>)'
                    " to be looked up. Tick to confirm."
                ),
            ),
        }

    def _validate_common(self, form, info: TableInfo, problem: Optional[str], first_field) -> bool:
        ok = True
        if problem:
            first_field.errors.append(problem)
            ok = False
        if not form.confirm_send.data:
            form.confirm_send.errors.append("Tick this box to send the data to Mollusk.")
            ok = False
        config = {field.name: field.data for field in form}
        for key in self.input_keys:
            value = config.get(key)
            if value and (info.column(value) is None or info.column(value).generated):
                getattr(form, key).errors.append("Not a column of this table.")
                ok = False
        for key, _label, _default, _t, optional in self.outputs:
            if not optional and not (config.get(key) or "").strip():
                getattr(form, key).errors.append("A column name is required.")
                ok = False
        if not problem:
            problems = column_problems(info, self.output_columns(config), self.input_columns(config))
            for key, *_ in self.outputs:
                name = self._out(config, key)
                if name and name in problems:
                    getattr(form, key).errors.append(problems[name])
                    ok = False
        return ok

    async def _row_counts(self, db: Database, table: str, info: TableInfo) -> Tuple[Optional[int], Optional[int]]:
        try:
            total = (await db.execute(f"select count(*) from {quote_identifier(table)}")).first()[0]
        except Exception:
            return None, None
        done = None
        defaults = {k: d for k, _l, d, _t, _o in self.outputs}
        done_cols = [defaults[k] for k in self.done_keys]
        if done_cols and all(info.column(c) for c in done_cols):
            where = " and ".join(f"{quote_identifier(c)} is not null" for c in done_cols)
            try:
                done = (await db.execute(f"select count(*) from {quote_identifier(table)} where {where}")).first()[0]
            except Exception:
                done = None
        return total, done

    # ---- run ------------------------------------------------------------------------------------------------

    async def initialize(self, datasette: Datasette, db: Database, table: str, config: dict):
        info, problem = await self._schema_facts(db, table)
        if problem:
            raise ValueError(problem)
        problems = column_problems(info, self.output_columns(config), self.input_columns(config))
        if problems:
            raise ValueError("; ".join(sorted(set(problems.values()))))
        for column in self.input_columns(config):
            if info.column(column) is None:
                raise ValueError(f"Input column {column} is not in this table.")
        outputs = self.output_columns(config)
        await db.execute_write_fn(lambda conn: add_missing_columns(conn, table, outputs))
        if config.get("max_rows"):
            await db.execute_write(
                "create table if not exists _enrichment_mollusk_usage (job_id integer primary key, sent integer not null)"
            )

    def prepare(self, row: dict, config: dict) -> _Prepared:
        raise NotImplementedError

    def payload(self, items: List[dict], config: dict) -> dict:
        return {self.items_key: items}

    def values_for(self, answer: Dict[str, Any], config: dict) -> Tuple[str, Dict[str, Any], Optional[str]]:
        """(status, {config key: value}, error message or None) for one answered item."""
        raise NotImplementedError

    def _is_done(self, row: dict, config: dict) -> bool:
        policy = config.get("overwrite") or "skip"
        if policy == "overwrite":
            return False
        if policy == "skip_attempted":
            return row.get(self._out(config, self.status_key)) is not None
        return all(row.get(self._out(config, k)) is not None for k in self.done_keys)

    async def _sent_so_far(self, db: Database, job_id: int) -> int:
        try:
            row = (await db.execute("select sent from _enrichment_mollusk_usage where job_id = ?", (job_id,))).first()
        except Exception:
            return 0
        return row[0] if row else 0

    async def enrich_batch(
        self,
        datasette: Datasette,
        db: Database,
        table: str,
        rows: List[dict],
        pks: List[str],
        config: dict,
        job_id: int,
    ) -> int:
        pks = pks or ["rowid"]
        try:
            api_key = await self.get_secret(datasette, config)
        except SecretError:
            raise self.Cancel(f"No Mollusk API key: set {SECRET_NAME} and run the enrichment again.") from None
        if not api_key:
            raise self.Cancel(f"No Mollusk API key: set {SECRET_NAME} and run the enrichment again.") from None
        base_url = _base_url(datasette)

        todo = [row for row in rows if not self._is_done(row, config)]

        prepared: List[Tuple[dict, _Prepared]] = [(row, self.prepare(row, config)) for row in todo]
        unique: OrderedDict[Any, dict] = OrderedDict()
        for _row, p in prepared:
            if p.item is not None and p.key not in unique:
                unique[p.key] = p.item

        max_rows = config.get("max_rows")
        if max_rows:
            room = max_rows - await self._sent_so_far(db, job_id)
            if room <= 0:
                raise self.Cancel(f"Stopped: sent the maximum of {max_rows:,} {self.noun}s set for this run.") from None
            if len(unique) > room:
                keep = set(list(unique)[:room])
                unique = OrderedDict((k, v) for k, v in unique.items() if k in keep)
                prepared = [(r, p) for r, p in prepared if p.item is None or p.key in keep]

        # One id per distinct input. Results are matched to rows by this id, never by their order.
        key_to_id = {key: str(i) for i, key in enumerate(unique)}
        answers: Dict[str, Dict[str, Any]] = {}
        batch_error: Optional[str] = None
        if unique:
            try:
                answers = await self._call(api_key, base_url, unique, key_to_id, config)
            except _api.AuthError as ex:
                raise self.Cancel(
                    f"{ex.safe_message()}. Check the {SECRET_NAME} secret and run the enrichment again."
                ) from None
            except _api.QuotaError as ex:
                raise self.Pause(f"{ex.safe_message()}. Resume the job when your plan has records left.") from None
            except _api.RateLimitError as ex:
                raise self.Pause(f"{ex.safe_message()}. Resume the job to try this batch again.") from None
            except _api.TransientError as ex:
                raise self.Pause(f"{ex.safe_message()}. Resume the job to try this batch again.") from None
            except _api.RequestRefused as ex:
                batch_error = ex.safe_message()

        # Build the row updates.
        stamp = _now()
        out_keys = [k for k, *_ in self.outputs if self._out(config, k)]
        updates: List[Tuple[dict, Dict[str, Any]]] = []
        errors: Dict[str, List[Any]] = {}
        for row, p in prepared:
            values: Dict[str, Any] = {k: None for k in out_keys}
            message = None
            if p.item is None:
                status = p.local_status or INVALID_INPUT
            elif batch_error:
                status, message = ERROR, batch_error
            else:
                answer = answers.get(key_to_id[p.key])
                if answer is None:
                    status, message = ERROR, "Mollusk API returned no result for this row's id"
                elif isinstance(answer.get("error"), dict):
                    code = _api._safe_code(answer["error"].get("code"), "error")
                    if code == "bad_request":
                        status = INVALID_INPUT
                    else:
                        status, message = ERROR, f"Mollusk API item error {code}"
                else:
                    status, found, message = self.values_for(answer, config)
                    values.update({k: v for k, v in found.items() if k in values})
            values[self.status_key] = status
            values[self.time_key] = stamp
            updates.append((row, values))
            if message:
                errors.setdefault(message, []).append(_row_id(row, pks))

        sent = len(unique) if (unique and not batch_error) else 0
        if updates:
            await db.execute_write_fn(
                lambda conn: self._write(conn, table, pks, config, out_keys, updates, job_id, sent, max_rows)
            )
        for message, ids in errors.items():
            await self.log_error(db, job_id, ids, message)
        return len(rows) - sum(len(ids) for ids in errors.values())

    async def _call(self, api_key: str, base_url: str, unique, key_to_id, config: dict) -> Dict[str, Dict[str, Any]]:
        items = []
        for key, item in unique.items():
            items.append(dict(item, id=key_to_id[key]))
        answers: Dict[str, Dict[str, Any]] = {}
        async with httpx.AsyncClient(
            transport=self.http_transport, headers={"User-Agent": "datasette-enrichments-mollusk/" + __version__}
        ) as client:
            for start in range(0, len(items), _api.MAX_BULK_ITEMS):
                chunk = items[start : start + _api.MAX_BULK_ITEMS]
                ids = [i["id"] for i in chunk]
                result = await _api.post_bulk(
                    client,
                    api_key,
                    self.endpoint,
                    self.payload(chunk, config),
                    ids,
                    base_url=base_url,
                    sleep=self.sleep,
                )
                answers.update(result.by_id)
                # Items not answered in time, or that failed on Mollusk's side, are not counted: send them once more.
                retry = [i for i in chunk if _needs_retry(answers.get(i["id"]))]
                if retry:
                    # The first call's answers are already counted: if this retry fails, keep them and let the
                    # retried items end as errors, rather than pausing and sending the whole batch again.
                    try:
                        again = await _api.post_bulk(
                            client,
                            api_key,
                            self.endpoint,
                            self.payload(retry, config),
                            [i["id"] for i in retry],
                            base_url=base_url,
                            sleep=self.sleep,
                        )
                    except _api.MolluskAPIError:
                        continue
                    for item_id, answer in again.by_id.items():
                        answers[item_id] = answer
        return answers

    def _write(self, conn: sqlite3.Connection, table, pks, config, out_keys, updates, job_id, sent, max_rows):
        columns = [self._out(config, k) for k in out_keys]
        sql = "update {} set {} where {}".format(
            quote_identifier(table),
            ", ".join(f"{quote_identifier(c)} = ?" for c in columns),
            " and ".join(f"{quote_identifier(pk)} = ?" for pk in pks),
        )
        params = [[values[k] for k in out_keys] + [row[pk] for pk in pks] for row, values in updates]
        with conn:
            conn.executemany(sql, params)
            if max_rows and sent:
                conn.execute(
                    "insert into _enrichment_mollusk_usage (job_id, sent) values (?, ?) "
                    "on conflict (job_id) do update set sent = sent + excluded.sent",
                    (job_id, sent),
                )


def _needs_retry(answer: Optional[Dict[str, Any]]) -> bool:
    if answer is None:
        return False  # Missing ids are reported, not resent: the call may have been counted.
    error = answer.get("error")
    return isinstance(error, dict) and error.get("code") in RETRYABLE_ITEM_ERRORS


def _row_id(row: dict, pks: List[str]):
    return row[pks[0]] if len(pks) == 1 else tuple(row[pk] for pk in pks)


def _column_choices(info: TableInfo) -> List[Tuple[str, str]]:
    return [("", "-- none --")] + [(c.name, c.name) for c in info.columns if not c.generated]


def _blank(value):
    # A "none" choice posts an empty value, which form parsing drops: read it as "".
    return value or ""


def _column_field(label: str, choices, default: str = "", description: str = "") -> SelectField:
    # Choices are checked against the live schema in validate(), so a column added since the form was drawn is fine.
    return SelectField(
        label, choices=choices, default=default, description=description, validate_choice=False, filters=[_blank]
    )


def _output_field(label: str, default: str, optional: bool, description: str = "") -> StringField:
    return StringField(
        label,
        default=None if optional else default,
        description=description,
        render_kw={"placeholder": default} if optional else {},
    )


class MolluskGeocodeEnrichment(_MolluskEnrichment):
    name = "Mollusk geocoding"
    slug = "mollusk-geocode"
    description = (
        "Geocode US addresses to latitude/longitude with Mollusk Geocoder. "
        "The address columns you pick are sent to Mollusk; each address counts as one record of your plan."
    )
    endpoint = _api.GEOCODE_BULK_PATH
    items_key = "addresses"
    noun = "address"
    outputs = (
        ("latitude_column", "Latitude column", "latitude", "REAL", False),
        ("longitude_column", "Longitude column", "longitude", "REAL", False),
        ("status_column", "Status column", "mollusk_status", "TEXT", False),
        ("precision_column", "Precision column", "mollusk_precision", "TEXT", False),
        ("normalized_column", "Normalized address column", "mollusk_normalized_address", "TEXT", False),
        ("geocoded_at_column", "Geocoded-at column", "mollusk_geocoded_at", "TEXT", False),
        ("parcel_column", "Parcel id column (optional)", "mollusk_parcel_id", "TEXT", True),
        ("candidates_column", "Candidate ids column (optional)", "mollusk_candidate_ids", "TEXT", True),
        # New outputs go last: earlier ones keep their places.
        ("h3_column", "H3 cell column (optional)", "mollusk_h3", "TEXT", True),
    )
    status_key = "status_column"
    time_key = "geocoded_at_column"
    done_keys = ("latitude_column", "longitude_column")
    skip_label = "Skip rows that already have coordinates (default)"
    _split = ("street_column", "city_column", "state_column", "zip_column")
    input_keys = ("address_column",) + _split

    def input_columns(self, config: dict) -> List[str]:
        names = [config.get("address_column")] + [config.get(k) for k in self._split]
        return [n for n in names if n]

    async def get_config_form(self, datasette: Datasette, db: Database, table: str):
        info, problem = await self._schema_facts(db, table)
        total, done = await self._row_counts(db, table, info) if info.exists else (None, None)
        choices = _column_choices(info)
        enrichment = self

        fields = {
            "address_column": _column_field(
                "Address column (one line)",
                choices,
                description="The whole address in one column. Or leave this as none and pick the columns below.",
            ),
            "street_column": _column_field("Street column", choices, description="House number and street."),
            "city_column": _column_field("City column", choices),
            "state_column": _column_field("State column", choices),
            "zip_column": _column_field("ZIP column", choices),
        }
        for key, label, default, _t, optional in self.outputs:
            description = ""
            if key == "parcel_column":
                description = "Leave blank to skip. Stores Mollusk's parcel id when the answer has one."
            elif key == "candidates_column":
                description = "Leave blank to skip. For ambiguous rows, stores the candidate ids as a JSON list."
            fields[key] = _output_field(label, default, optional, description)
        fields.update(self._shared_fields(info, total, done))

        def validate(form, extra_validators=None):
            ok = Form.validate(form, extra_validators=extra_validators)
            single = form.address_column.data
            split = [getattr(form, k).data for k in enrichment._split]
            if single and any(split):
                form.address_column.errors.append(
                    "Pick either one address column or street/city/state/ZIP columns, not both."
                )
                ok = False
            elif not single and not any(split):
                form.address_column.errors.append("Pick an address column, or a street column and the others.")
                ok = False
            elif not single and not form.street_column.data:
                form.street_column.errors.append("A street column is needed when the address is split.")
                ok = False
            return enrichment._validate_common(form, info, problem, form.address_column) and ok

        return type("MolluskGeocodeForm", (Form,), dict(fields, validate=validate))

    def prepare(self, row: dict, config: dict) -> _Prepared:
        if config.get("address_column"):
            text = _clean_text(row.get(config["address_column"]))
            if not text:
                return _Prepared(INVALID_INPUT)
            item = {"address": text}
        else:
            parts = {
                "street": _clean_text(row.get(config.get("street_column") or ""))
                if config.get("street_column")
                else None,
                "city": _clean_text(row.get(config["city_column"])) if config.get("city_column") else None,
                "state": _clean_text(row.get(config["state_column"])) if config.get("state_column") else None,
                "zip": _clean_zip(row.get(config["zip_column"])) if config.get("zip_column") else None,
            }
            item = {k: v for k, v in parts.items() if v}
            # The API needs a street, a ZIP or a city; a state alone is not an address.
            if not (item.get("street") or item.get("zip") or item.get("city")):
                return _Prepared(INVALID_INPUT)
        if sum(len(v.encode("utf-8")) for v in item.values()) > MAX_INPUT_BYTES:
            return _Prepared(INVALID_INPUT)
        key = tuple(sorted((k, v.casefold()) for k, v in item.items()))
        return _Prepared(item=item, key=key)

    def values_for(self, answer, config):
        code = answer.get("code")
        status = CODE_TO_STATUS.get(code) if isinstance(code, str) else None
        if status is None:
            return ERROR, {}, "Mollusk API answer had an unknown code"
        values: Dict[str, Any] = {}
        if status == MATCHED:
            point = _usable_point(answer)
            if point is None:
                return ERROR, {}, "Mollusk API answer had no usable point"
            values["latitude_column"], values["longitude_column"] = point
            accuracy = answer.get("accuracy")
            values["precision_column"] = accuracy if isinstance(accuracy, str) else None
            address = answer.get("address")
            if isinstance(address, dict) and isinstance(address.get("formatted"), str):
                values["normalized_column"] = address["formatted"]
            parcel = answer.get("mollusk_parcel_id")
            if isinstance(parcel, str) and parcel:
                values["parcel_column"] = parcel
            h3 = answer.get("h3")
            if isinstance(h3, str) and _H3_CELL.fullmatch(h3):
                values["h3_column"] = h3
        elif status == AMBIGUOUS:
            candidates = answer.get("candidates")
            if isinstance(candidates, list):
                ids = [
                    c.get("candidate_id")
                    for c in candidates
                    if isinstance(c, dict) and isinstance(c.get("candidate_id"), str)
                ]
                if ids:
                    values["candidates_column"] = json.dumps(ids)
        return status, values, None


class MolluskReverseGeocodeEnrichment(_MolluskEnrichment):
    name = "Mollusk reverse geocoding"
    slug = "mollusk-reverse-geocode"
    description = (
        "Find the nearest US address for latitude/longitude columns with Mollusk Geocoder. "
        "The coordinates are sent to Mollusk; each point counts as one record of your plan."
    )
    endpoint = _api.REVERSE_BULK_PATH
    items_key = "points"
    noun = "point"
    outputs = (
        ("address_out_column", "Address column", "mollusk_address", "TEXT", False),
        ("street_out_column", "Street column", "mollusk_street", "TEXT", False),
        ("city_out_column", "City column", "mollusk_city", "TEXT", False),
        ("state_out_column", "State column", "mollusk_state", "TEXT", False),
        ("zip_out_column", "ZIP column", "mollusk_zip", "TEXT", False),
        ("distance_column", "Distance column (metres)", "mollusk_distance_m", "REAL", False),
        ("status_column", "Status column", "mollusk_reverse_status", "TEXT", False),
        ("precision_column", "Precision column", "mollusk_reverse_precision", "TEXT", False),
        ("reversed_at_column", "Reversed-at column", "mollusk_reversed_at", "TEXT", False),
        ("parcel_column", "Parcel id column (optional)", "mollusk_parcel_id", "TEXT", True),
    )
    status_key = "status_column"
    time_key = "reversed_at_column"
    done_keys = ("address_out_column",)
    skip_label = "Skip rows that already have an address (default)"
    input_keys = ("latitude_column", "longitude_column")

    def input_columns(self, config: dict) -> List[str]:
        return [n for n in (config.get("latitude_column"), config.get("longitude_column")) if n]

    async def get_config_form(self, datasette: Datasette, db: Database, table: str):
        info, problem = await self._schema_facts(db, table)
        total, done = await self._row_counts(db, table, info) if info.exists else (None, None)
        choices = _column_choices(info)
        enrichment = self
        fields = {
            "latitude_column": _column_field(
                "Latitude column", choices, default=_guess(info, ("latitude", "lat", "y"))
            ),
            "longitude_column": _column_field(
                "Longitude column", choices, default=_guess(info, ("longitude", "lon", "lng", "long", "x"))
            ),
            "inside_parcel": BooleanField(
                "Prefer an address of the parcel at the point",
                description="Reads the parcel at the point first (inside_parcel). Without it, the nearest address.",
            ),
        }
        for key, label, default, _t, optional in self.outputs:
            description = "Leave blank to skip. Stores Mollusk's parcel id when the answer has one." if optional else ""
            fields[key] = _output_field(label, default, optional, description)
        fields.update(self._shared_fields(info, total, done))

        def validate(form, extra_validators=None):
            ok = Form.validate(form, extra_validators=extra_validators)
            if not form.latitude_column.data:
                form.latitude_column.errors.append("Pick the latitude column.")
                ok = False
            if not form.longitude_column.data:
                form.longitude_column.errors.append("Pick the longitude column.")
                ok = False
            if form.latitude_column.data and form.latitude_column.data == form.longitude_column.data:
                form.longitude_column.errors.append("Latitude and longitude must be different columns.")
                ok = False
            return enrichment._validate_common(form, info, problem, form.latitude_column) and ok

        return type("MolluskReverseGeocodeForm", (Form,), dict(fields, validate=validate))

    def payload(self, items, config):
        body: Dict[str, Any] = {"points": items}
        if config.get("inside_parcel"):
            body["inside_parcel"] = True
        return body

    def prepare(self, row: dict, config: dict) -> _Prepared:
        lat = _coordinate(row.get(config.get("latitude_column") or ""), 90)
        lon = _coordinate(row.get(config.get("longitude_column") or ""), 180)
        # Missing, non-numeric or out-of-range values are never guessed at; 0,0 is a placeholder, not a place.
        if lat is None or lon is None or (lat == 0 and lon == 0):
            return _Prepared(INVALID_INPUT)
        return _Prepared(item={"lat": lat, "lon": lon}, key=(lat, lon))

    def values_for(self, answer, config):
        code = answer.get("code")
        status = CODE_TO_STATUS.get(code) if isinstance(code, str) else None
        if status is None:
            return ERROR, {}, "Mollusk API answer had an unknown code"
        if status != MATCHED:
            return status, {}, None
        address = answer.get("address")
        if not isinstance(address, dict) or not isinstance(address.get("formatted"), str) or not address["formatted"]:
            return ERROR, {}, "Mollusk API answer had no address"
        street = " ".join(
            str(address[k]) for k in ("house_number", "street") if isinstance(address.get(k), str) and address[k]
        )
        values: Dict[str, Any] = {
            "address_out_column": address["formatted"],
            "street_out_column": street or None,
            "city_out_column": address.get("city") if isinstance(address.get("city"), str) else None,
            "state_out_column": address.get("state") if isinstance(address.get("state"), str) else None,
            "zip_out_column": address.get("zip") if isinstance(address.get("zip"), str) else None,
            "precision_column": answer.get("accuracy") if isinstance(answer.get("accuracy"), str) else None,
        }
        distance = answer.get("distance_m")
        if (
            isinstance(distance, (int, float))
            and not isinstance(distance, bool)
            and math.isfinite(distance)
            and distance >= 0
        ):
            values["distance_column"] = float(distance)
        parcel = answer.get("mollusk_parcel_id")
        if isinstance(parcel, str) and parcel:
            values["parcel_column"] = parcel
        return status, values, None


def _guess(info: TableInfo, names: Sequence[str]) -> str:
    for name in names:
        column = info.column(name)
        if column is not None:
            return column.name
    return ""
