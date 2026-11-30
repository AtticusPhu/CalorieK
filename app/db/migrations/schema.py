"""Canonical SQLite layout and read-only schema validation helpers."""

from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from app.version import SCHEMA_VERSION


def current_schema_sql() -> str:
    return (Path(__file__).parent.parent / "schema.sql").read_text(encoding="utf-8")


def read_schema_version(connection: sqlite3.Connection) -> int:
    row = connection.execute("SELECT MAX(version) FROM schema_version").fetchone()
    if not row or type(row[0]) is not int or row[0] < 1:
        raise RuntimeError("database has no valid schema version")
    return row[0]


def require_current_layout(path: Path) -> None:
    """Screen the layout without opening a writable SQLite handle."""

    # Immutable is only a side-effect-free layout gate, not a data snapshot.
    # Callers validate the current contents with an ordinary SQLite reader.
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as connection:
        connection.execute("PRAGMA trusted_schema = OFF")
        version = read_schema_version(connection)
        if version > SCHEMA_VERSION:
            raise RuntimeError(f"database schema {version} is newer than supported schema {SCHEMA_VERSION}")
        if version != SCHEMA_VERSION:
            guidance = " Use the offline CAL-102 converter." if version == 3 else ""
            raise RuntimeError(f"unsupported database schema {version}; expected {SCHEMA_VERSION}.{guidance}")
        validate_schema(connection, structure_only=True)


def execute_schema(connection: sqlite3.Connection, sql: str) -> None:
    """Execute DDL without executescript's implicit pre-transaction commit."""

    statement = ""
    for line in sql.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            connection.execute(statement)
            statement = ""
    if statement.strip():
        raise RuntimeError("incomplete database schema statement")


def _definition_tokens(sql: str) -> tuple[str, ...]:
    """Compare DDL constraints without depending on SQLite's identifier quoting.

    PRAGMA table_info does not expose CHECK constraints or AUTOINCREMENT.
    SQLite adds quotes to identifiers during ALTER TABLE RENAME COLUMN, so raw
    sqlite_master SQL equality would incorrectly reject a legitimate upgrade.
    """

    tokens = re.findall(
        r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|`(?:[^`]|``)*`|\[[^\]]*\]|\w+|[^\s]",
        sql,
    )
    normalized = []
    for token in tokens:
        if token.startswith("'"):
            normalized.append(token)
        elif token.startswith(('"', '`')):
            normalized.append(token[1:-1].replace(token[0] * 2, token[0]).lower())
        elif token.startswith("["):
            normalized.append(token[1:-1].lower())
        else:
            normalized.append(token.lower())
    return tuple(normalized)


def schema_signature(connection: sqlite3.Connection) -> dict[str, Any]:
    tables = connection.execute(
        "SELECT name, sql FROM sqlite_master WHERE type = 'table' "
        "AND name NOT GLOB 'sqlite_*' ORDER BY name"
    ).fetchall()
    signature: dict[str, Any] = {}
    for raw_name, definition in tables:
        name = str(raw_name)
        quoted = name.replace('"', '""')
        indexes = []
        for index in connection.execute(f'PRAGMA index_list("{quoted}")'):
            index_name = str(index[1])
            index_quoted = index_name.replace('"', '""')
            columns = tuple(
                tuple(row[1:]) for row in connection.execute(f'PRAGMA index_xinfo("{index_quoted}")')
            )
            sql = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' AND name=?", (index_name,),
            ).fetchone()
            tokens = _definition_tokens(sql[0]) if sql and sql[0] is not None else ()
            indexes.append((index_name, index[2], index[3], index[4], columns, tokens))
        signature[name] = {
            "definition": _definition_tokens(definition),
            "columns": [tuple(row[1:6]) for row in connection.execute(f'PRAGMA table_info("{quoted}")')],
            "foreign_keys": [tuple(row[2:8]) for row in connection.execute(f'PRAGMA foreign_key_list("{quoted}")')],
            "indexes": sorted(indexes, key=repr),
        }
    return signature


def validate_schema(
    connection: sqlite3.Connection,
    version: int = SCHEMA_VERSION,
    *,
    reference_sql: str | None = None,
    structure_only: bool = False,
) -> None:
    """Check the exact layout and contents against a trusted DDL reference."""

    if version != SCHEMA_VERSION and reference_sql is None:
        raise RuntimeError(f"unsupported database schema {version}")
    with closing(sqlite3.connect(":memory:")) as expected:
        expected.executescript(current_schema_sql() if reference_sql is None else reference_sql)
        expected_signature = schema_signature(expected)
    actual_signature = schema_signature(connection)
    mismatches = sorted(
        name for name in expected_signature.keys() | actual_signature.keys()
        if actual_signature.get(name) != expected_signature.get(name)
    )
    if mismatches:
        raise RuntimeError("database schema structure is invalid: " + ", ".join(mismatches))
    if connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('trigger', 'view') LIMIT 1"
    ).fetchone() is not None:
        raise RuntimeError("database contains unsupported triggers or views")
    if read_schema_version(connection) != version or any(
        type(row[0]) is not int or not 1 <= row[0] <= version
        or not isinstance(row[1], str) or not row[1]
        for row in connection.execute("SELECT version, applied_at FROM schema_version")
    ):
        raise RuntimeError("database has an invalid schema version history")
    if structure_only:
        return
    integrity = connection.execute("PRAGMA integrity_check").fetchone()
    if not integrity or integrity[0] != "ok":
        raise RuntimeError("database integrity check failed")
    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise RuntimeError("database contains invalid foreign keys")
