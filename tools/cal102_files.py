"""Offline input acquisition and no-clobber publication for CAL-102."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
import ctypes
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
from typing import BinaryIO
import zipfile

from app.db.writer_guard import WriterLease
from app.version import APP_NAME
from tools.cal102_mapping import ConversionError, SOURCE_VERSION


DATABASE_NAME = "caloriek.sqlite3"
PROJECT_ROOT = Path(__file__).resolve().parent.parent
MAX_DB_BYTES = 8 * 1024**3
MAX_METADATA_BYTES = 64 * 1024
SIDECARS = ("-wal", "-shm", "-journal")


def _entry(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _local_ntfs(path: Path) -> Path:
    if os.name != "nt" or ctypes.sizeof(ctypes.c_void_p) != 8:
        raise ConversionError("The offline file tool requires 64-bit Windows.")
    from ctypes import wintypes

    path = Path(os.path.abspath(path.expanduser()))
    is_reserved = getattr(os.path, "isreserved", lambda value: Path(value).is_reserved())
    if len(path.drive) != 2 or path.drive[1] != ":" or any(
        ":" in part or part.endswith((" ", ".")) or is_reserved(part)
        for part in path.parts[1:]
    ):
        raise ConversionError("Use a local drive-letter path without device names or alternate streams.")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetDriveTypeW.argtypes = (wintypes.LPCWSTR,)
    kernel.GetDriveTypeW.restype = wintypes.UINT
    kernel.GetVolumeInformationW.argtypes = (
        wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD,
        wintypes.LPDWORD, wintypes.LPDWORD, wintypes.LPDWORD,
        wintypes.LPWSTR, wintypes.DWORD,
    )
    kernel.GetVolumeInformationW.restype = wintypes.BOOL
    name = ctypes.create_unicode_buffer(32)
    if kernel.GetDriveTypeW(path.anchor) not in (2, 3) or not kernel.GetVolumeInformationW(
        path.anchor, None, 0, None, None, None, name, len(name)
    ) or name.value.upper() != "NTFS":
        raise ConversionError("Source and output must use local NTFS volumes.")
    for item in (*reversed(path.parents), path):
        info = _entry(item)
        if info is not None and (
            stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ConversionError("Symbolic links and reparse points are not allowed.")
    return path.resolve()


def _regular_input(path: Path) -> os.stat_result:
    info = _entry(path)
    if info is None or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ConversionError("Input must be an existing regular file without hard-link aliases.")
    if not 0 < info.st_size <= MAX_DB_BYTES:
        raise ConversionError("Input size is outside the supported range.")
    return info


def checked_paths(source: Path, destination: Path) -> tuple[Path, Path]:
    source, destination = _local_ntfs(source), _local_ntfs(destination)
    _regular_input(source)
    if destination.is_relative_to(PROJECT_ROOT) or PROJECT_ROOT.is_relative_to(destination):
        raise ConversionError("Place the output in a private directory outside the source tree.")
    if source.is_relative_to(destination) or destination.is_relative_to(source) or destination in {
        Path(f"{source}{suffix}") for suffix in SIDECARS
    }:
        raise ConversionError("Input and output paths must be distinct.")
    if _entry(destination) is not None:
        raise ConversionError("Output directory already exists; choose a new name.")
    if not destination.parent.is_dir():
        raise ConversionError("Choose a new directory inside an existing private parent.")
    return source, destination


def _identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_nlink


@contextmanager
def _exclusive_read(path: Path) -> Iterator[BinaryIO]:
    from ctypes import wintypes
    import msvcrt

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    )
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    # GENERIC_READ, no sharing, OPEN_EXISTING, OPEN_REPARSE_POINT. Refuse
    # active readers/writers rather than asking SQLite to recover the source.
    handle = kernel.CreateFileW(str(path), 0x80000000, 0, None, 3, 0x00200000, None)
    if not handle or handle == ctypes.c_void_p(-1).value:
        raise ConversionError(
            "Cannot open the input exclusively for reading. Close CalorieK and use a verified offline copy or backup ZIP."
        )
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(handle)
        raise
    with os.fdopen(fd, "rb") as stream:
        yield stream


def _refuse_sidecars(path: Path) -> None:
    if any(_entry(Path(f"{path}{suffix}")) is not None for suffix in SIDECARS):
        raise ConversionError("SQLite sidecars are present. Use CalorieK's backup ZIP; this tool does not recover WAL or journals.")


def _copy_with_hash(source: BinaryIO, destination: Path, expected_bytes: int) -> str:
    digest = hashlib.sha256()
    size = 0
    with destination.open("xb") as target:
        while chunk := source.read(1024 * 1024):
            size += len(chunk)
            if size > expected_bytes:
                raise ConversionError("Input size changed or exceeds the declared size.")
            digest.update(chunk)
            target.write(chunk)
    if size != expected_bytes:
        raise ConversionError("Input is truncated.")
    return digest.hexdigest()


def _read_metadata(archive: zipfile.ZipFile, member: str) -> object:
    def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ConversionError("Duplicate JSON metadata keys are not supported.")
        return result

    return json.loads(archive.read(member).decode("utf-8"), object_pairs_hook=unique_object)


def _from_archive(archive_path: Path, snapshot: Path) -> None:
    with zipfile.ZipFile(archive_path) as archive:
        entries = archive.infolist()
        sizes = {DATABASE_NAME: MAX_DB_BYTES, "manifest.json": MAX_METADATA_BYTES, "config.json": MAX_METADATA_BYTES}
        if len(entries) != len(sizes) or {entry.filename for entry in entries} != sizes.keys():
            raise ConversionError("Unsupported CalorieK ZIP member list.")
        for entry in entries:
            if (
                entry.is_dir() or entry.orig_filename != entry.filename or entry.flag_bits & 1
                or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                or stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG)
                or not 0 < entry.file_size <= sizes[entry.filename]
            ):
                raise ConversionError("Unsafe CalorieK ZIP member.")
        manifest = _read_metadata(archive, "manifest.json")
        config = _read_metadata(archive, "config.json")
        if (
            not isinstance(manifest, dict) or manifest.get("app_name") != APP_NAME
            or type(manifest.get("schema_version")) is not int or manifest["schema_version"] != SOURCE_VERSION
            or manifest.get("database_file") != DATABASE_NAME
            or not all(isinstance(manifest.get(key), str) and manifest[key] for key in ("app_version", "created_at"))
            or not isinstance(config, dict)
            or not all(isinstance(config.get(key), str) for key in ("data_directory", "database_filename"))
        ):
            raise ConversionError("Unsupported CalorieK backup manifest; only Schema 3 backup ZIP is accepted.")
        # Do not use the file or directory names inside config.json as paths.
        with archive.open(DATABASE_NAME) as member:
            _copy_with_hash(member, snapshot, archive.getinfo(DATABASE_NAME).file_size)


def _check_sqlite_header(snapshot: Path, *, from_archive: bool) -> None:
    with snapshot.open("rb") as stream:
        header = stream.read(100)
    if len(header) != 100 or not header.startswith(b"SQLite format 3\x00"):
        raise ConversionError("The input does not contain a SQLite database.")
    modes = (b"\x01\x01", b"\x02\x02") if from_archive else (b"\x01\x01",)
    if header[18:20] not in modes:
        raise ConversionError(
            "Cannot establish completeness of a raw WAL-mode main file. Use the original CalorieK backup ZIP."
        )
    if not from_archive:
        page_size = int.from_bytes(header[16:18], "big")
        if page_size == 1:
            page_size = 65536
        pages = int.from_bytes(header[28:32], "big")
        if (
            header[24:28] != header[92:96] or not pages or not 512 <= page_size <= 65536
            or page_size & (page_size - 1) or pages * page_size != snapshot.stat().st_size
        ):
            raise ConversionError("Standalone SQLite header is inconsistent. Use the CalorieK backup ZIP.")


@contextmanager
def capture_input(
    path: Path, scratch: Path, *, verified_standalone: bool,
) -> Iterator[tuple[Path, str, Callable[[], None]]]:
    from_archive = path.suffix.lower() == ".zip"
    if not from_archive and path.suffix.lower() not in {".sqlite3", ".sqlite", ".db"}:
        raise ConversionError("Use a CalorieK .zip or a standalone SQLite file.")
    if not from_archive and not verified_standalone:
        raise ConversionError("Use an original backup ZIP, or confirm verified offline acquisition with --verified-standalone.")
    before = _regular_input(path)
    if shutil.disk_usage(scratch).free < before.st_size:
        raise ConversionError("Not enough space in the output volume to stage the input.")
    with ExitStack() as resources:
        if not from_archive:
            resources.enter_context(WriterLease(path))
            _refuse_sidecars(path)
        reader = resources.enter_context(_exclusive_read(path))
        if _identity(os.fstat(reader.fileno())) != _identity(before):
            raise ConversionError("Input identity changed before it was acquired.")
        snapshot = scratch / "source.sqlite3"
        captured = scratch / "source.zip" if from_archive else snapshot
        fingerprint = _copy_with_hash(reader, captured, before.st_size)
        if from_archive:
            _from_archive(captured, snapshot)
        _check_sqlite_header(snapshot, from_archive=from_archive)

        def verify_source() -> None:
            if _local_ntfs(path) != path or _identity(_regular_input(path)) != _identity(before):
                raise ConversionError("Input identity changed while it was held.")
            if not from_archive:
                _refuse_sidecars(path)
            reader.seek(0)
            if hashlib.file_digest(reader, "sha256").hexdigest() != fingerprint:
                raise ConversionError("Input bytes changed; discard any prior review.")

        yield snapshot, fingerprint, verify_source


def publish_directory(pending: Path, output: Path, parent: os.stat_result) -> None:
    actual = output.parent.stat()
    if _local_ntfs(output) != output or (actual.st_dev, actual.st_ino) != (parent.st_dev, parent.st_ino):
        raise ConversionError("Output parent identity changed; do not publish.")
    # Windows rename fails if the destination exists, including an empty
    # directory. The pending directory is on this same volume.
    pending.rename(output)
