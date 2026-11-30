"""SQLite connection, schema, and cache-invalidation primitives.

The application keeps every write behind this module so that SQLite settings and
transaction semantics are consistent outside the GUI as well as inside it.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager, nullcontext
from datetime import date, datetime
from pathlib import Path
from typing import Any

from app.db.migrations import (
    current_schema_sql, execute_schema, read_schema_version, require_current_layout, validate_schema,
)
from app.db.writer_guard import WriterLease
from app.timestamps import compare_local_timestamps, normalize_datetime, now_iso, parse_datetime
from app.version import SCHEMA_VERSION

LATEST_SCHEMA_VERSION = SCHEMA_VERSION


def normalize_date(value: date | datetime | str) -> str:
    """Normalize a date-like value to ``YYYY-MM-DD``.

    ISO datetimes are accepted to make service methods convenient for callers.
    """

    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip()
    if not text:
        raise ValueError("date must not be empty")
    try:
        if "T" in text or " " in text:
            return parse_datetime(text).date().isoformat()
        return date.fromisoformat(text).isoformat()
    except ValueError as exc:
        raise ValueError(f"invalid ISO date: {value!r}") from exc


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


class Database:
    """Own SQLite connections and schema lifecycle for one database file."""

    def __init__(self, path: str | Path, *, timeout: float = 10.0) -> None:
        self.path = Path(path).expanduser().resolve()
        # Hold across service reads and later transactions, not just writes.
        # Multiple objects on the owner thread share the same OS ownership.
        self._writer_lease = WriterLease(self.path)
        self.timeout = timeout

    def connect(self) -> sqlite3.Connection:
        """Open a configured connection.

        The caller owns the returned connection. Service code should normally use
        :meth:`connection` or :meth:`transaction` so it is always closed.
        """

        self.check_access()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(
            self.path,
            timeout=self.timeout,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.create_collation("CALORIEK_LOCAL", compare_local_timestamps)
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(f"PRAGMA busy_timeout = {int(self.timeout * 1000)}")
        return connection

    def close(self) -> None:
        """Release ownership after all connections/operations have finished."""
        self._writer_lease.close()

    def check_access(self) -> None:
        """Check ownership before workflows that also use raw SQLite handles."""
        self._writer_lease.check()

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        connection = self.connect()
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Run a write transaction with rollback on every exception."""

        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _ensure_wal(self) -> None:
        """Activate a validated database under its existing writer lease."""

        self.check_access()
        try:
            # Never create a replacement if the validated file disappeared.
            with closing(sqlite3.connect(
                self.path.as_uri() + "?mode=rw", uri=True, timeout=self.timeout,
                isolation_level=None,
            )) as connection:
                connection.execute("PRAGMA trusted_schema = OFF")
                # Read through the writable pager even if already in WAL mode,
                # so SQLite can clean up its sidecars when this is the last close.
                if read_schema_version(connection) != LATEST_SCHEMA_VERSION:
                    raise RuntimeError("database version changed before WAL activation")
                mode = connection.execute("PRAGMA journal_mode").fetchone()
                if not mode or mode[0] != "wal":
                    mode = connection.execute("PRAGMA journal_mode = WAL").fetchone()
                if not mode or mode[0] != "wal":
                    raise RuntimeError("could not enable WAL for the validated database")
        except sqlite3.Error as exc:
            raise RuntimeError(f"could not enable WAL for the validated database: {exc}") from exc

    def initialize(self, *, seed_foods: bool = True) -> bool:
        """Validate or create the current schema before enabling runtime WAL."""

        self.check_access()
        try:
            existing = self.path.stat()
        except FileNotFoundError:
            pass
        else:
            require_current_layout(self.path)
            with closing(sqlite3.connect(
                self.path.as_uri() + "?mode=ro", uri=True, timeout=self.timeout,
            )) as connection:
                connection.execute("PRAGMA trusted_schema = OFF")
                connection.execute("BEGIN")
                validate_schema(connection)
            if not os.path.samestat(existing, self.path.stat()):
                raise RuntimeError("database file changed during validation")
            self._ensure_wal()
            return False

        # An absent main file with existing sidecars is not a new database.
        for suffix in ("-wal", "-shm", "-journal"):
            try:
                Path(f"{self.path}{suffix}").lstat()
            except FileNotFoundError:
                continue
            raise RuntimeError("database main file is missing but SQLite sidecars remain")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Do not initialize over a file that appeared after the existence check.
        with self.path.open("xb"):
            pass
        with self.transaction() as connection:
            execute_schema(connection, current_schema_sql())
            timestamp = now_iso()
            connection.execute(
                "INSERT INTO schema_version(version, applied_at) VALUES (?, ?)",
                (LATEST_SCHEMA_VERSION, timestamp),
            )
            connection.execute(
                "INSERT INTO recalculation_state(id, dirty_from_date, updated_at) VALUES (1, NULL, ?)",
                (timestamp,),
            )
            if seed_foods:
                from app.db.seed_foods import seed_builtin_foods

                seed_builtin_foods(connection)
            validate_schema(connection)
        self._ensure_wal()
        return True

    def get_schema_version(self) -> int:
        with self.connection() as connection:
            try:
                row = connection.execute(
                    "SELECT COALESCE(MAX(version), 0) FROM schema_version"
                ).fetchone()
            except sqlite3.OperationalError:
                return 0
        return int(row[0])

    def mark_dirty(
        self,
        value: date | datetime | str,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> str:
        """Invalidate cached daily results from a date onward.

        If a connection is supplied this participates in the caller's transaction,
        so a failed fact write cannot leave an unrelated dirty marker behind.
        """

        dirty_date = normalize_date(value)

        def apply(conn: sqlite3.Connection) -> None:
            timestamp = now_iso()
            conn.execute(
                "INSERT OR IGNORE INTO recalculation_state(id, dirty_from_date, updated_at) "
                "VALUES (1, NULL, ?)",
                (timestamp,),
            )
            conn.execute(
                "UPDATE recalculation_state "
                "SET dirty_from_date = CASE "
                "  WHEN dirty_from_date IS NULL OR ? < dirty_from_date THEN ? "
                "  ELSE dirty_from_date END, updated_at = ? WHERE id = 1",
                (dirty_date, dirty_date, timestamp),
            )
            conn.execute(
                "UPDATE daily_metrics_cache SET is_dirty = 1 WHERE date >= ?",
                (dirty_date,),
            )

        if connection is not None:
            apply(connection)
        else:
            with self.transaction() as own_connection:
                apply(own_connection)
        return dirty_date

    invalidate_from = mark_dirty

    def get_dirty_from_date(self, *, connection: sqlite3.Connection | None = None) -> str | None:
        with (nullcontext(connection) if connection is not None else self.connection()) as connection:
            row = connection.execute(
                "SELECT dirty_from_date FROM recalculation_state WHERE id = 1"
            ).fetchone()
        return None if row is None else row[0]

    def clear_dirty(self) -> None:
        """Clear invalidation after the calculation layer completes its rebuild."""

        with self.transaction() as connection:
            connection.execute(
                "UPDATE recalculation_state SET dirty_from_date = NULL, updated_at = ? "
                "WHERE id = 1",
                (now_iso(),),
            )
            connection.execute("UPDATE daily_metrics_cache SET is_dirty = 0")

    def get_setting(
        self, key: str, default: str | None = None, *,
        connection: sqlite3.Connection | None = None,
    ) -> str | None:
        with (nullcontext(connection) if connection is not None else self.connection()) as connection:
            row = connection.execute(
                "SELECT value FROM app_settings WHERE key = ?", (key,)
            ).fetchone()
        return default if row is None else str(row[0])

    def set_setting(
        self, key: str, value: str, *, connection: sqlite3.Connection | None = None,
    ) -> None:
        """Upsert a setting, optionally inside a caller-owned transaction.

        A supplied connection is never committed, rolled back, or closed here.
        Without one, retain the standalone atomic-write behavior.
        """
        timestamp = now_iso()
        with (nullcontext(connection) if connection is not None else self.transaction()) as connection:
            connection.execute(
                "INSERT INTO app_settings(key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
                "updated_at = excluded.updated_at",
                (key, value, timestamp),
            )
