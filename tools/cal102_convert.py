"""Inspect or convert an offline CalorieK Schema 3 snapshot; never in place."""

from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
from collections.abc import Iterator
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
from tempfile import TemporaryDirectory
from typing import Any
import zipfile

from app.timestamps import now_iso
from tools.cal102_files import DATABASE_NAME, capture_input, checked_paths, publish_directory
from tools.cal102_mapping import (
    MAPPING_REVISION, SOURCE_VERSION, TARGET_VERSION, ConversionError, Mapping,
)


REPORT_NAME = "cal102_private_report.json"
RECEIPT_NAME = "cal102_private_receipt.json"


@contextmanager
def _read_snapshot(path: Path) -> Iterator[sqlite3.Connection]:
    # Immutable is safe only for these verified, private standalone copies.
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as reader:
        reader.execute("PRAGMA trusted_schema = OFF")
        reader.execute("PRAGMA query_only = ON")
        yield reader


def _report(mapping: Mapping, fingerprint: str) -> dict[str, Any]:
    counts, issues = mapping.inspect()
    report: dict[str, Any] = {
        "mapping_revision": MAPPING_REVISION,
        "source_schema": SOURCE_VERSION,
        "target_schema": TARGET_VERSION,
        "source_sha256": fingerprint,
        "source_row_counts": counts,
        "requires_review": sum(bool(issue["review"]) for issue in issues),
        "issues": issues,
    }
    review_bytes = json.dumps(report, separators=(",", ":"), sort_keys=True).encode("utf-8")
    report["review_token"] = hashlib.sha256(review_bytes).hexdigest()
    return report


def _write_report(path: Path, report: dict[str, Any]) -> None:
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(report, stream, indent=2, sort_keys=True, allow_nan=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())


def _create_candidate(mapping: Mapping, path: Path, converted_at: str) -> str:
    with closing(sqlite3.connect(path, isolation_level=None)) as target:
        target.execute("PRAGMA foreign_keys = ON")
        target.execute("PRAGMA synchronous = FULL")
        if target.execute("PRAGMA journal_mode = DELETE").fetchone()[0] != "delete":
            raise ConversionError("Target could not use a standalone journal mode.")
        target.execute("BEGIN IMMEDIATE")
        try:
            mapping.copy(target, converted_at)
            mapping.verify(target, converted_at)
            target.commit()
        except BaseException:
            target.rollback()
            raise
    with _read_snapshot(path) as candidate:
        mapping.verify(candidate, converted_at)
    with path.open("r+b") as stream:
        os.fsync(stream.fileno())
        return hashlib.file_digest(stream, "sha256").hexdigest()


def run_conversion(
    source: Path,
    output: Path,
    *,
    inspect_only: bool,
    verified_standalone: bool = False,
    accept_review: str | None = None,
) -> dict[str, Any]:
    """Publish a private inspection report or one independently verified database."""
    source, output = checked_paths(source, output)
    parent_identity = output.parent.stat()
    with TemporaryDirectory(
        prefix=".cal102-work-", dir=output.parent, ignore_cleanup_errors=True,
    ) as temporary:
        scratch = Path(temporary)
        with capture_input(source, scratch, verified_standalone=verified_standalone) as (
            snapshot, fingerprint, verify_source,
        ):
            pending = scratch / "pending"
            pending.mkdir(mode=0o700)
            with _read_snapshot(snapshot) as old:
                mapping = Mapping(old)
                report = _report(mapping, fingerprint)
                if inspect_only:
                    report["status"] = "REVIEW_REQUIRED" if report["requires_review"] else "READY"
                    _write_report(pending / REPORT_NAME, report)
                else:
                    if accept_review is not None and accept_review != report["review_token"]:
                        raise ConversionError("Review token does not match this input and mapping. Inspect again.")
                    if report["requires_review"] and accept_review is None:
                        raise ConversionError("Unresolved nutrition requires review. Use inspect and confirm its exact token.")
                    if shutil.disk_usage(scratch).free < snapshot.stat().st_size:
                        raise ConversionError("Not enough space to create a separate converted database.")
                    converted_at = now_iso()
                    candidate = pending / "candidate.work"
                    fingerprint4 = _create_candidate(mapping, candidate, converted_at)
                    candidate.rename(pending / DATABASE_NAME)
                    report.update(
                        status="CONVERTED", converted_at=converted_at,
                        target_sha256=fingerprint4, approval_supplied=accept_review is not None,
                    )
                    _write_report(pending / RECEIPT_NAME, report)
            verify_source()
            # Remove private source copies before committing publication. After
            # rename, only the empty scratch directory remains to be cleaned.
            snapshot.unlink()
            (scratch / "source.zip").unlink(missing_ok=True)
            publish_directory(pending, output, parent_identity)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    inspect = commands.add_parser("inspect", help="Write a private review report, no database")
    inspect.add_argument("--source", required=True, type=Path)
    inspect.add_argument("--report-dir", required=True, type=Path)
    convert = commands.add_parser("convert", help="Publish a verified Schema 4 database into a new directory")
    convert.add_argument("--source", required=True, type=Path)
    convert.add_argument("--out-dir", required=True, type=Path)
    convert.add_argument("--accept-review", metavar="TOKEN", help="Explicitly accept the proposed dispositions from inspect")
    for command in (inspect, convert):
        command.add_argument(
            "--verified-standalone", action="store_true",
            help="Confirm that a raw rollback-mode SQLite file was acquired as a verified offline copy",
        )
    args = parser.parse_args(argv)
    inspect_only = args.command == "inspect"
    try:
        report = run_conversion(
            args.source, args.report_dir if inspect_only else args.out_dir,
            inspect_only=inspect_only, verified_standalone=args.verified_standalone,
            accept_review=None if inspect_only else args.accept_review,
        )
    except (OSError, RuntimeError, sqlite3.Error, ValueError, zipfile.BadZipFile) as exc:
        print(json.dumps(dict(status="REFUSED", error=str(exc)), ensure_ascii=False), file=sys.stderr)
        return 1
    # Details (row IDs, fingerprint and token) remain in the local report.
    print(json.dumps(dict(status=report["status"], requires_review=report["requires_review"])))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
