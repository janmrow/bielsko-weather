#!/usr/bin/env python3
"""Verified SQLite backup, verification and restoration for Bielsko Weather.

This module intentionally uses only the Python standard library. It is installed
outside release directories so a broken release cannot break scheduled backups.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import grp
import json
import os
import pwd
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import urlopen

BACKUP_RE = re.compile(
    r"^weather-(?P<stamp>\d{8}T\d{6}Z)-(?P<kind>daily|predeploy|manual)"
    r"(?:-(?P<sequence>\d+))?\.sqlite3$"
)
LATEST_NAME = "latest.sqlite3"
EXPECTED_TABLES = frozenset({"observations", "air_quality_observations"})
DEFAULT_RETENTION = {"daily": 7, "predeploy": 3, "manual": 5}
BACKUP_TIMEOUT_SECONDS = 300.0
LOCK_TIMEOUT_SECONDS = 60.0


class DatabaseError(RuntimeError):
    """A user-facing backup, verification or restoration failure."""


def log(message: str) -> None:
    print(f"{datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')} {message}", flush=True)


def utc_stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def _connect(path: Path, *, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        uri = f"file:{quote(str(path), safe='/')}?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=5.0)
    else:
        connection = sqlite3.connect(path, timeout=5.0)
    connection.execute("PRAGMA busy_timeout = 5000")
    return connection


def _table_names(connection: sqlite3.Connection) -> set[str]:
    return {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }


def _row_counts(connection: sqlite3.Connection, tables: set[str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for table in sorted(tables & EXPECTED_TABLES):
        quoted = table.replace('"', '""')
        counts[table] = int(connection.execute(f'SELECT COUNT(*) FROM "{quoted}"').fetchone()[0])
    return counts


def _verification_copy(path: Path) -> tuple[Path, Path | None]:
    """Copy a WAL-mode backup with sidecars into an isolated temp directory.

    Read-only verification of a WAL database may otherwise create -wal/-shm
    files next to an operator-supplied off-site backup.
    """
    sidecars = [Path(f"{path}{suffix}") for suffix in ("-wal", "-shm")]
    if not any(sidecar.exists() for sidecar in sidecars):
        return path, None
    temporary_dir = Path(tempfile.mkdtemp(prefix=".verify-", dir=path.parent))
    try:
        shutil.copy2(path, temporary_dir / path.name)
        for sidecar in sidecars:
            if sidecar.exists():
                shutil.copy2(sidecar, temporary_dir / sidecar.name)
    except OSError:
        shutil.rmtree(temporary_dir, ignore_errors=True)
        raise
    return temporary_dir / path.name, temporary_dir


def verify_database(path: Path, *, require_app_tables: bool = True) -> dict[str, object]:
    """Verify a standalone SQLite database and return basic metadata."""
    path = Path(path)
    try:
        resolved = path.resolve(strict=True)
    except FileNotFoundError as exc:
        raise DatabaseError(f"database does not exist: {path}") from exc
    if not resolved.is_file():
        raise DatabaseError(f"not a regular file: {resolved}")
    if resolved.stat().st_size == 0:
        raise DatabaseError(f"database is empty: {resolved}")

    verification_path = resolved
    temporary_dir: Path | None = None
    try:
        verification_path, temporary_dir = _verification_copy(resolved)
        connection = _connect(verification_path, readonly=True)
        try:
            result = connection.execute("PRAGMA integrity_check").fetchone()
            if result is None or result[0] != "ok":
                raise DatabaseError(
                    f"SQLite integrity_check failed for {resolved}: "
                    f"{result[0] if result else 'no result'}"
                )
            tables = _table_names(connection)
            if require_app_tables:
                missing = EXPECTED_TABLES - tables
                if missing:
                    raise DatabaseError(
                        f"database {resolved} lacks required tables: {', '.join(sorted(missing))}"
                    )
            counts = _row_counts(connection, tables)
        finally:
            connection.close()
    except sqlite3.Error as exc:
        raise DatabaseError(f"cannot verify {resolved}: {exc}") from exc
    except OSError as exc:
        raise DatabaseError(f"cannot read {resolved} for verification: {exc}") from exc
    finally:
        if temporary_dir is not None:
            shutil.rmtree(temporary_dir, ignore_errors=True)

    return {
        "path": str(resolved),
        "size_bytes": resolved.stat().st_size,
        "tables": sorted(tables),
        "rows": counts,
    }


def _fsync_file(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _remove_database_sidecars(path: Path) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)


def _remove_database_files(path: Path) -> None:
    Path(path).unlink(missing_ok=True)
    _remove_database_sidecars(path)


def _cleanup_stale_temporary(destination_dir: Path) -> None:
    cutoff = time.time() - 86_400
    for path in destination_dir.glob(".weather-backup-*"):
        try:
            if path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink()
        except OSError:
            continue


def _publish_no_overwrite(temporary: Path, destination_dir: Path, kind: str) -> Path:
    stamp = utc_stamp()
    for sequence in range(100):
        suffix = f"-{sequence}" if sequence else ""
        final = destination_dir / f"weather-{stamp}-{kind}{suffix}.sqlite3"
        try:
            os.link(temporary, final)
        except FileExistsError:
            continue
        except OSError as exc:
            if exc.errno not in {errno.EPERM, errno.EOPNOTSUPP, errno.EXDEV}:
                raise
            if final.exists():
                continue
            os.rename(temporary, final)
        else:
            temporary.unlink(missing_ok=True)
        os.chmod(final, 0o600)
        return final
    raise DatabaseError("could not publish backup without overwriting an existing file")


def _update_latest(destination_dir: Path, backup: Path) -> None:
    temporary = destination_dir / f".{LATEST_NAME}.tmp.{os.getpid()}"
    temporary.unlink(missing_ok=True)
    os.symlink(backup.name, temporary)
    os.replace(temporary, destination_dir / LATEST_NAME)


def _latest_target(destination_dir: Path) -> Path | None:
    latest = destination_dir / LATEST_NAME
    try:
        resolved = latest.resolve(strict=True)
    except (FileNotFoundError, OSError):
        return None
    try:
        if resolved.parent != destination_dir.resolve():
            return None
    except OSError:
        return None
    return resolved


def prune_backups(destination_dir: Path, retention: dict[str, int]) -> list[Path]:
    """Remove only old, regular backup files in the dedicated backup directory."""
    destination_dir = Path(destination_dir)
    if not destination_dir.is_dir():
        return []
    protected = _latest_target(destination_dir)
    grouped: dict[str, list[tuple[str, int, Path]]] = {kind: [] for kind in DEFAULT_RETENTION}
    for entry in destination_dir.iterdir():
        match = BACKUP_RE.match(entry.name)
        if match is None:
            continue
        try:
            metadata = entry.lstat()
        except OSError:
            continue
        if not stat.S_ISREG(metadata.st_mode) or entry.is_symlink():
            continue
        if entry.parent.resolve() != destination_dir.resolve():
            continue
        sequence = int(match.group("sequence") or 0)
        grouped[match.group("kind")].append((match.group("stamp"), sequence, entry))

    removed: list[Path] = []
    for kind, items in grouped.items():
        keep = max(0, int(retention.get(kind, DEFAULT_RETENTION[kind])))
        items.sort(key=lambda item: (item[0], item[1]), reverse=True)
        for _, _, entry in items[keep:]:
            if protected is not None and entry.resolve() == protected:
                continue
            try:
                entry.unlink()
            except OSError as exc:
                log(f"warning: cannot remove old backup {entry}: {exc}")
                continue
            removed.append(entry)
    return removed


def create_backup(
    database: Path,
    destination_dir: Path,
    *,
    kind: str,
    retention: dict[str, int] | None = None,
    timeout_seconds: float = BACKUP_TIMEOUT_SECONDS,
) -> Path:
    """Create a consistent, integrity-checked SQLite backup."""
    if kind not in DEFAULT_RETENTION:
        raise DatabaseError(f"invalid backup kind: {kind}")
    database = Path(database)
    destination_dir = Path(destination_dir)
    if not database.is_file():
        raise DatabaseError(f"database does not exist: {database}")
    if database.stat().st_size == 0:
        raise DatabaseError(f"database is empty: {database}")

    try:
        source = _connect(database)
        try:
            tables = _table_names(source)
            missing = EXPECTED_TABLES - tables
            if missing:
                raise DatabaseError(
                    f"database {database} lacks required tables: {', '.join(sorted(missing))}"
                )
        finally:
            source.close()
    except sqlite3.Error as exc:
        raise DatabaseError(f"cannot read source database {database}: {exc}") from exc

    destination_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    _cleanup_stale_temporary(destination_dir)

    def new_temporary() -> Path:
        descriptor, name = tempfile.mkstemp(
            prefix=".weather-backup-", suffix=".sqlite3", dir=destination_dir
        )
        os.close(descriptor)
        path = Path(name)
        os.chmod(path, 0o600)
        return path

    temporary = new_temporary()
    deadline = time.monotonic() + timeout_seconds

    def progress(_status: int, _remaining: int, _total: int) -> None:
        if time.monotonic() > deadline:
            raise TimeoutError("SQLite backup exceeded its time budget")

    try:
        last_error: Exception | None = None
        for attempt in range(1, 4):
            try:
                source = _connect(database)
                destination = _connect(temporary)
                try:
                    source.backup(
                        destination,
                        pages=1024,
                        progress=progress,
                        sleep=0.05,
                    )
                finally:
                    destination.close()
                    source.close()
                # A backup copied from a WAL source may itself be in WAL mode.
                # Convert the standalone copy to rollback-journal mode so
                # verification does not leave -wal/-shm files behind.
                copied = _connect(temporary)
                try:
                    copied.execute("PRAGMA journal_mode = DELETE")
                finally:
                    copied.close()
                _remove_database_sidecars(temporary)
                last_error = None
                break
            except sqlite3.OperationalError as exc:
                last_error = exc
                if attempt == 3:
                    break
                _remove_database_files(temporary)
                temporary = new_temporary()
                time.sleep(0.2 * attempt)
        if last_error is not None:
            raise DatabaseError(f"SQLite backup failed: {last_error}") from last_error

        _fsync_file(temporary)
        verify_database(temporary, require_app_tables=True)
        final = _publish_no_overwrite(temporary, destination_dir, kind)
        _update_latest(destination_dir, final)
        _fsync_directory(destination_dir)
        removed = prune_backups(destination_dir, retention or DEFAULT_RETENTION)
        log(
            f"backup created: {final} "
            f"({final.stat().st_size} bytes, integrity ok, {len(removed)} old removed)"
        )
        return final
    except Exception:
        _remove_database_files(temporary)
        raise


def acquire_lock(path: Path, timeout_seconds: float = LOCK_TIMEOUT_SECONDS) -> int:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    deadline = time.monotonic() + timeout_seconds
    while True:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return descriptor
        except BlockingIOError:
            if time.monotonic() >= deadline:
                os.close(descriptor)
                raise DatabaseError("another deployment or restore holds the lock") from None
            time.sleep(0.5)


def _run_systemctl(
    systemctl: str, *arguments: str, timeout: float = 30.0
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            [systemctl, *arguments],
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DatabaseError(f"systemctl {' '.join(arguments)} failed: {exc}") from exc


def _service_active(systemctl: str, service: str) -> bool:
    return _run_systemctl(systemctl, "is-active", "--quiet", service).returncode == 0


def _wait_service_inactive(systemctl: str, service: str, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _service_active(systemctl, service):
            return
        time.sleep(1.0)
    raise DatabaseError(f"service {service} did not stop within {timeout:.0f}s")


def quarantine_current(database: Path, quarantine_root: Path) -> tuple[Path | None, list[Path]]:
    """Move the current database and sidecars into a same-filesystem quarantine."""
    database = Path(database)
    quarantine_root = Path(quarantine_root)
    try:
        if quarantine_root.resolve().parent != database.parent.resolve():
            raise DatabaseError(
                "quarantine directory must be a direct child of the database directory"
            )
    except OSError as exc:
        raise DatabaseError(f"cannot validate quarantine directory: {exc}") from exc
    quarantine_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = quarantine_root / f"{utc_stamp()}-pre-restore"
    target.mkdir(mode=0o700, exist_ok=False)
    moved: list[Path] = []
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{database}{suffix}")
        if not candidate.exists():
            continue
        destination = target / candidate.name
        os.replace(candidate, destination)
        moved.append(destination)
    _fsync_directory(database.parent)
    return (target if moved else None), moved


def _owner_ids(owner: str | None, group: str | None) -> tuple[int, int] | None:
    if owner is None or group is None:
        return None
    try:
        return pwd.getpwnam(owner).pw_uid, grp.getgrnam(group).gr_gid
    except KeyError as exc:
        raise DatabaseError(f"unknown owner or group: {exc}") from exc


def install_database(
    backup: Path,
    database: Path,
    *,
    owner: str | None = None,
    group: str | None = None,
) -> None:
    """Atomically install a verified backup at the persistent database path."""
    backup = Path(backup)
    database = Path(database)
    ids = _owner_ids(owner, group)
    database.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=".restore-", suffix=".sqlite3", dir=database.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as destination, backup.open("rb") as source:
            shutil.copyfileobj(source, destination, length=1024 * 1024)
            destination.flush()
            os.fsync(destination.fileno())
        os.chmod(temporary, 0o600)
        if ids is not None:
            os.chown(temporary, *ids)
        os.replace(temporary, database)
        _fsync_directory(database.parent)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def _ready_payload_ok(payload: str) -> bool:
    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        return False
    if not isinstance(data, dict):
        return False
    if data.get("status") not in {"ready", "degraded"}:
        return False
    checks = data.get("checks")
    if not isinstance(checks, dict):
        return False
    storage = checks.get("storage")
    if not isinstance(storage, dict):
        return False
    if storage.get("weather") != "ok" or storage.get("air_quality") != "ok":
        return False
    collector = checks.get("collector")
    if not isinstance(collector, dict) or not collector:
        return False
    return all(state == "running" for state in collector.values())


def wait_ready(base_url: str, timeout: float, *, opener=urlopen) -> None:
    deadline = time.monotonic() + timeout
    base = base_url.rstrip("/")
    last_error = "not ready"
    while time.monotonic() < deadline:
        try:
            with opener(f"{base}/healthz", timeout=5) as response:
                if response.status != 200:
                    last_error = f"healthz HTTP {response.status}"
                    time.sleep(1.0)
                    continue
            with opener(f"{base}/readyz", timeout=5) as response:
                payload = response.read().decode("utf-8")
                if response.status != 200 or not _ready_payload_ok(payload):
                    last_error = f"readyz HTTP {response.status}"
                    time.sleep(1.0)
                    continue
            return
        except (HTTPError, URLError, OSError, TimeoutError) as exc:
            last_error = str(exc)
            time.sleep(1.0)
    raise DatabaseError(f"application did not become ready within {timeout:.0f}s: {last_error}")


def restore_database(
    backup: Path,
    database: Path,
    *,
    backup_dir: Path,
    quarantine_dir: Path,
    service: str,
    health_url: str,
    lock_file: Path,
    owner: str | None = None,
    group: str | None = None,
    smoke_script: Path | None = None,
    systemctl: str = "systemctl",
    timeout: float = 90.0,
) -> None:
    """Deliberately restore a verified backup. Never called automatically."""
    try:
        backup = Path(backup).resolve(strict=True)
        backup_root = Path(backup_dir).resolve(strict=True)
    except FileNotFoundError as exc:
        raise DatabaseError(f"backup or backup directory does not exist: {exc}") from exc
    try:
        backup.relative_to(backup_root)
    except ValueError as exc:
        raise DatabaseError(f"backup is outside {backup_dir}: {backup}") from exc
    info = verify_database(backup, require_app_tables=True)
    log(f"verified backup {backup} ({info['size_bytes']} bytes, rows={info['rows']})")
    database = Path(database)
    if not database.parent.is_dir():
        raise DatabaseError(f"database directory does not exist: {database.parent}")
    needed = backup.stat().st_size + 64 * 1024 * 1024
    if shutil.disk_usage(database.parent).free < needed:
        raise DatabaseError(
            f"insufficient free space for restore in {database.parent}; "
            f"need at least {needed} bytes"
        )

    lock_descriptor = acquire_lock(lock_file)
    try:
        if _service_active(systemctl, service):
            log(f"stopping {service}")
            result = _run_systemctl(systemctl, "stop", service)
            if result.returncode != 0:
                raise DatabaseError(f"cannot stop {service}: {result.stderr.strip()}")
            _wait_service_inactive(systemctl, service, timeout=30.0)

        quarantine, moved = quarantine_current(database, quarantine_dir)
        if quarantine is not None:
            log(f"quarantined current database at {quarantine} ({len(moved)} files)")

        install_database(backup, database, owner=owner, group=group)
        _remove_database_sidecars(database)
        verify_database(database, require_app_tables=True)
        log(f"installed and verified {backup} at {database}")

        result = _run_systemctl(systemctl, "start", service)
        if result.returncode != 0:
            raise DatabaseError(f"cannot start {service}: {result.stderr.strip()}")
        wait_ready(health_url, timeout)
        log("application is ready after restore")

        if smoke_script is not None:
            completed = subprocess.run(
                [
                    sys.executable,
                    str(smoke_script),
                    "--base-url",
                    health_url,
                    "--mode",
                    "local",
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=60,
            )
            if completed.returncode != 0:
                raise DatabaseError(
                    "post-restore smoke test failed: "
                    f"{completed.stdout.strip()} {completed.stderr.strip()}".strip()
                )
        log("restore completed")
    finally:
        fcntl.flock(lock_descriptor, fcntl.LOCK_UN)
        os.close(lock_descriptor)


def _add_retention_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--retain-daily", type=int, default=DEFAULT_RETENTION["daily"])
    parser.add_argument("--retain-predeploy", type=int, default=DEFAULT_RETENTION["predeploy"])
    parser.add_argument("--retain-manual", type=int, default=DEFAULT_RETENTION["manual"])


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    backup = subparsers.add_parser("backup", help="create and verify a backup")
    backup.add_argument("--database", type=Path, required=True)
    backup.add_argument("--destination-dir", type=Path, required=True)
    backup.add_argument("--kind", choices=sorted(DEFAULT_RETENTION), required=True)
    _add_retention_arguments(backup)

    verify = subparsers.add_parser("verify", help="verify a backup or database")
    verify.add_argument("--database", type=Path, required=True)

    restore = subparsers.add_parser("restore", help="restore a verified backup")
    restore.add_argument("--backup", type=Path, required=True)
    restore.add_argument("--database", type=Path, required=True)
    restore.add_argument("--backup-dir", type=Path, required=True)
    restore.add_argument("--quarantine-dir", type=Path, required=True)
    restore.add_argument("--service", default="bielsko-weather")
    restore.add_argument("--health-url", required=True)
    restore.add_argument("--lock-file", type=Path, required=True)
    restore.add_argument("--owner")
    restore.add_argument("--group")
    restore.add_argument("--smoke-script", type=Path)
    restore.add_argument("--systemctl", default="systemctl")
    restore.add_argument("--timeout", type=float, default=90.0)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    arguments = parser.parse_args(argv)
    try:
        if arguments.command == "backup":
            retention = {
                "daily": arguments.retain_daily,
                "predeploy": arguments.retain_predeploy,
                "manual": arguments.retain_manual,
            }
            create_backup(
                arguments.database,
                arguments.destination_dir,
                kind=arguments.kind,
                retention=retention,
            )
        elif arguments.command == "verify":
            info = verify_database(arguments.database, require_app_tables=True)
            print(json.dumps(info, indent=2, sort_keys=True))
        elif arguments.command == "restore":
            if os.geteuid() != 0 and os.environ.get("BIELSKO_WEATHER_TESTING") != "1":
                raise DatabaseError("restore must run as root")
            restore_database(
                arguments.backup,
                arguments.database,
                backup_dir=arguments.backup_dir,
                quarantine_dir=arguments.quarantine_dir,
                service=arguments.service,
                health_url=arguments.health_url,
                lock_file=arguments.lock_file,
                owner=arguments.owner,
                group=arguments.group,
                smoke_script=arguments.smoke_script,
                systemctl=arguments.systemctl,
                timeout=arguments.timeout,
            )
    except DatabaseError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
