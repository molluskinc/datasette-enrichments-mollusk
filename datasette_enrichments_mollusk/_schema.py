"""Table and column helpers. Identifiers are always quoted; values are always bound as parameters."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

ROWID_ALIASES = {"rowid", "oid", "_rowid_"}
MAX_IDENTIFIER_LENGTH = 128


def quote_identifier(name: str) -> str:
    """Quote an SQLite identifier. Names are checked by valid_column_name before they get here."""
    if "\x00" in name:
        raise ValueError("Identifier contains a NUL byte")
    return '"' + name.replace('"', '""') + '"'


def valid_column_name(name: str) -> Optional[str]:
    """Return an error message for a column name we will not create, or None if it is fine."""
    if not name or not name.strip():
        return "A column name is required."
    if name != name.strip():
        return "Column names cannot start or end with spaces."
    if len(name) > MAX_IDENTIFIER_LENGTH:
        return f"Column names can be at most {MAX_IDENTIFIER_LENGTH} characters."
    if any(ord(c) < 32 or ord(c) == 127 for c in name):
        return "Column names cannot contain control characters."
    if name.lower() in ROWID_ALIASES:
        return f"{name} is reserved by SQLite."
    if name.lower().startswith("sqlite_"):
        return "Column names cannot start with sqlite_."
    return None


def affinity(declared_type: str) -> str:
    """SQLite's column affinity rules (https://www.sqlite.org/datatype3.html#determination_of_column_affinity)."""
    t = (declared_type or "").upper()
    if "INT" in t:
        return "INTEGER"
    if "CHAR" in t or "CLOB" in t or "TEXT" in t:
        return "TEXT"
    if "BLOB" in t or not t:
        return "BLOB"  # No declared type: values are stored as given.
    if "REAL" in t or "FLOA" in t or "DOUB" in t:
        return "REAL"
    return "NUMERIC"


# Affinities an existing output column may have. A column with no declared type (affinity BLOB) stores anything.
COMPATIBLE = {
    "REAL": {"REAL", "NUMERIC", "BLOB"},
    "TEXT": {"TEXT", "BLOB"},
}


@dataclass
class Column:
    name: str
    type: str
    pk: int
    hidden: int  # 0 normal; 1 hidden in a virtual table; 2/3 generated

    @property
    def generated(self) -> bool:
        return self.hidden != 0


@dataclass
class TableInfo:
    exists: bool
    kind: str  # "table", "view", "virtual" or ""
    columns: List[Column]
    without_rowid: bool = False

    def column(self, name: str) -> Optional[Column]:
        lowered = name.lower()
        for c in self.columns:
            if c.name.lower() == lowered:
                return c
        return None

    @property
    def pk_names(self) -> List[str]:
        return [c.name for c in sorted((c for c in self.columns if c.pk), key=lambda c: c.pk)]


def table_info(conn: sqlite3.Connection, table: str) -> TableInfo:
    row = conn.execute("select type, sql from sqlite_master where name = ?", (table,)).fetchone()
    if row is None:
        return TableInfo(False, "", [])
    kind, sql = row[0], row[1] or ""
    if kind == "table" and sql.lstrip().upper().startswith("CREATE VIRTUAL"):
        kind = "virtual"
    columns = [
        Column(name=r[1], type=r[2] or "", pk=r[5], hidden=r[6])
        for r in conn.execute("select * from pragma_table_xinfo(?)", (table,)).fetchall()
    ]
    without_rowid = "WITHOUT ROWID" in " ".join(sql.upper().split())
    return TableInfo(True, kind, columns, without_rowid)


def probe_writable(conn: sqlite3.Connection) -> Optional[str]:
    """Try a write that is rolled back. Returns an error message if the database cannot be written."""

    def run(statement: str) -> None:
        # Close each cursor at once: an open statement would block rolling back the schema change.
        conn.execute(statement).close()

    try:
        run("savepoint mollusk_probe")
        try:
            run("create table main._enrichment_mollusk_probe (x)")
        finally:
            run("rollback to savepoint mollusk_probe")
            run("release savepoint mollusk_probe")
    except sqlite3.Error as ex:
        return f"This database cannot be written to ({type(ex).__name__})."
    return None


def column_problems(info: TableInfo, outputs: Sequence[Tuple[str, str]], inputs: Sequence[str]) -> Dict[str, str]:
    """Check output columns against the schema. outputs is [(name, "REAL" | "TEXT")]. Returns {name: error}."""
    problems: Dict[str, str] = {}
    seen: Dict[str, str] = {}
    input_lower = {i.lower() for i in inputs if i}
    pk_lower = {p.lower() for p in info.pk_names}
    for name, wanted in outputs:
        msg = valid_column_name(name)
        if msg:
            problems[name] = msg
            continue
        lowered = name.lower()
        if lowered in seen:
            problems[name] = "Each output column needs its own name."
            continue
        seen[lowered] = name
        if lowered in input_lower:
            problems[name] = "An output column cannot be one of the input columns."
            continue
        if lowered in pk_lower:
            problems[name] = "An output column cannot be part of the primary key."
            continue
        existing = info.column(name)
        if existing is None:
            continue
        if existing.generated:
            problems[name] = "This column is generated and cannot be written."
            continue
        have = affinity(existing.type)
        if have not in COMPATIBLE[wanted]:
            problems[name] = "Column {} exists with type {} but this output needs {}.".format(
                name, existing.type or "(none)", wanted
            )
    return problems


def add_missing_columns(conn: sqlite3.Connection, table: str, outputs: Sequence[Tuple[str, str]]) -> List[str]:
    """Add output columns that do not exist yet, in one transaction. Returns the names added."""
    info = table_info(conn, table)
    added = []
    with conn:
        for name, wanted in outputs:
            if info.column(name) is None:
                conn.execute(f"alter table {quote_identifier(table)} add column {quote_identifier(name)} {wanted}")
                added.append(name)
    return added
