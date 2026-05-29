from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import psycopg
from psycopg.rows import dict_row


@dataclass
class CachedScanResult:
    status: str
    exact_hash: str | None
    phash_hex: str | None
    error_text: str | None


@dataclass
class CachedFolderEntry:
    file_size: int
    file_mtime_ns: int
    status: str
    exact_hash: str | None
    phash_hex: str | None
    error_text: str | None


@dataclass
class CacheUpsertRow:
    folder_root: str
    file_path: str
    file_size: int
    file_mtime_ns: int
    status: str
    exact_hash: str | None
    phash_hex: str | None
    error_text: str | None


@dataclass
class FolderSummary:
    folder_root: str
    total_files: int
    ok_files: int
    skipped_files: int
    duplicate_candidates: int
    total_size_bytes: int
    last_scanned_at: datetime | None


@dataclass
class ActiveCacheEntry:
    file_path: str
    exact_hash: str | None


class PostgresScanCache:
    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    def ensure_schema(self) -> None:
        with psycopg.connect(self.dsn) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS scan_cache (
                        id BIGSERIAL PRIMARY KEY,
                        folder_root TEXT NOT NULL,
                        file_path TEXT NOT NULL,
                        file_size BIGINT NOT NULL,
                        file_mtime_ns BIGINT NOT NULL,
                        status TEXT NOT NULL,
                        exact_hash TEXT,
                        phash_hex TEXT,
                        error_text TEXT,
                        scanned_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        UNIQUE (folder_root, file_path)
                    )
                    """
                )
                cur.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_scan_cache_lookup
                    ON scan_cache (folder_root, file_path, file_size, file_mtime_ns)
                    """
                )
            conn.commit()

    def get_cached_result(
        self,
        folder_root: Path,
        file_path: Path,
        file_size: int,
        file_mtime_ns: int,
    ) -> Optional[CachedScanResult]:
        query = """
            SELECT status, exact_hash, phash_hex, error_text
            FROM scan_cache
            WHERE folder_root = %s
              AND file_path = %s
              AND file_size = %s
              AND file_mtime_ns = %s
            LIMIT 1
        """
        with psycopg.connect(self.dsn, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    query,
                    (
                        str(folder_root),
                        str(file_path),
                        file_size,
                        file_mtime_ns,
                    ),
                )
                row = cur.fetchone()

        if row is None:
            return None

        return CachedScanResult(
            status=row["status"],
            exact_hash=row["exact_hash"],
            phash_hex=row["phash_hex"],
            error_text=row["error_text"],
        )

    def find_paths_by_exact_hash(self, folder_root: Path, exact_hash: str) -> list[str]:
        query = """
            SELECT file_path
            FROM scan_cache
            WHERE folder_root = %s
              AND status = 'ok'
              AND exact_hash = %s
        """

        with psycopg.connect(self.dsn, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute(query, (str(folder_root), exact_hash))
                rows = cur.fetchall()

        return [str(row["file_path"]) for row in rows]

    def list_ok_paths_with_phash(self, folder_root: Path) -> list[tuple[str, str]]:
        query = """
            SELECT file_path, phash_hex
            FROM scan_cache
            WHERE folder_root = %s
              AND status = 'ok'
              AND phash_hex IS NOT NULL
        """

        with psycopg.connect(self.dsn, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute(query, (str(folder_root),))
                rows = cur.fetchall()

        return [(str(row["file_path"]), str(row["phash_hex"])) for row in rows]

    def find_quarantined_paths_by_exact_hash(self, folder_root: Path, exact_hash: str) -> list[str]:
        query = """
            SELECT file_path
            FROM scan_cache
            WHERE folder_root = %s
              AND status = 'quarantined'
              AND exact_hash = %s
        """

        with psycopg.connect(self.dsn, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute(query, (str(folder_root), exact_hash))
                rows = cur.fetchall()

        return [str(row["file_path"]) for row in rows]

    def list_quarantined_paths_with_phash(self, folder_root: Path) -> list[tuple[str, str]]:
        query = """
            SELECT file_path, phash_hex
            FROM scan_cache
            WHERE folder_root = %s
              AND status = 'quarantined'
              AND phash_hex IS NOT NULL
        """

        with psycopg.connect(self.dsn, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute(query, (str(folder_root),))
                rows = cur.fetchall()

        return [(str(row["file_path"]), str(row["phash_hex"])) for row in rows]

    def list_active_entries(self, folder_root: Path) -> list[ActiveCacheEntry]:
        query = """
            SELECT file_path, exact_hash
            FROM scan_cache
            WHERE folder_root = %s
              AND status = 'ok'
        """

        with psycopg.connect(self.dsn, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute(query, (str(folder_root),))
                rows = cur.fetchall()

        return [
            ActiveCacheEntry(
                file_path=str(row["file_path"]),
                exact_hash=row["exact_hash"],
            )
            for row in rows
        ]

    def mark_paths_quarantined(self, folder_root: Path, moves: list[tuple[Path, Path]]) -> int:
        if not moves:
            return 0

        find_destination_query = """
            SELECT id
            FROM scan_cache
            WHERE folder_root = %s
              AND file_path = %s
            LIMIT 1
        """

        update_destination_query = """
            UPDATE scan_cache
            SET status = 'quarantined',
                scanned_at = %s
            WHERE id = %s
        """

        delete_source_query = """
            DELETE FROM scan_cache
            WHERE folder_root = %s
              AND file_path = %s
        """

        update_source_query = """
            UPDATE scan_cache
            SET file_path = %s,
                status = 'quarantined',
                scanned_at = %s
            WHERE folder_root = %s
              AND file_path = %s
        """

        now = datetime.now(timezone.utc)
        updated_rows = 0
        with psycopg.connect(self.dsn) as conn:
            with conn.cursor() as cur:
                for src, dst in moves:
                    cur.execute(find_destination_query, (str(folder_root), str(dst)))
                    destination_row = cur.fetchone()

                    if destination_row is not None:
                        cur.execute(update_destination_query, (now, destination_row[0]))
                        cur.execute(delete_source_query, (str(folder_root), str(src)))
                        updated_rows += cur.rowcount
                        continue

                    cur.execute(update_source_query, (str(dst), now, str(folder_root), str(src)))
                    updated_rows += cur.rowcount
            conn.commit()

        return updated_rows

    def remap_paths(self, folder_root: Path, moves: list[tuple[Path, Path]], status: str | None = None) -> int:
        if not moves:
            return 0

        find_destination_query = """
            SELECT id
            FROM scan_cache
            WHERE folder_root = %s
              AND file_path = %s
            LIMIT 1
        """

        if status is None:
            update_destination_query = """
                UPDATE scan_cache
                SET scanned_at = %s
                WHERE id = %s
            """
            update_source_query = """
                UPDATE scan_cache
                SET file_path = %s,
                    scanned_at = %s
                WHERE folder_root = %s
                  AND file_path = %s
            """
        else:
            update_destination_query = """
                UPDATE scan_cache
                SET status = %s,
                    scanned_at = %s
                WHERE id = %s
            """
            update_source_query = """
                UPDATE scan_cache
                SET file_path = %s,
                    status = %s,
                    scanned_at = %s
                WHERE folder_root = %s
                  AND file_path = %s
            """

        delete_source_query = """
            DELETE FROM scan_cache
            WHERE folder_root = %s
              AND file_path = %s
        """

        now = datetime.now(timezone.utc)
        updated_rows = 0
        with psycopg.connect(self.dsn) as conn:
            with conn.cursor() as cur:
                for src, dst in moves:
                    cur.execute(find_destination_query, (str(folder_root), str(dst)))
                    destination_row = cur.fetchone()

                    if destination_row is not None:
                        if status is None:
                            cur.execute(update_destination_query, (now, destination_row[0]))
                        else:
                            cur.execute(update_destination_query, (status, now, destination_row[0]))
                        cur.execute(delete_source_query, (str(folder_root), str(src)))
                        updated_rows += cur.rowcount
                        continue

                    if status is None:
                        cur.execute(update_source_query, (str(dst), now, str(folder_root), str(src)))
                    else:
                        cur.execute(update_source_query, (str(dst), status, now, str(folder_root), str(src)))
                    updated_rows += cur.rowcount
            conn.commit()

        return updated_rows

    def upsert_ok(
        self,
        folder_root: Path,
        file_path: Path,
        file_size: int,
        file_mtime_ns: int,
        exact_hash: str,
        phash_hex: str,
    ) -> None:
        self._upsert(
            folder_root=folder_root,
            file_path=file_path,
            file_size=file_size,
            file_mtime_ns=file_mtime_ns,
            status="ok",
            exact_hash=exact_hash,
            phash_hex=phash_hex,
            error_text=None,
        )

    def upsert_skipped(
        self,
        folder_root: Path,
        file_path: Path,
        file_size: int,
        file_mtime_ns: int,
        error_text: str,
    ) -> None:
        self._upsert(
            folder_root=folder_root,
            file_path=file_path,
            file_size=file_size,
            file_mtime_ns=file_mtime_ns,
            status="skipped",
            exact_hash=None,
            phash_hex=None,
            error_text=error_text,
        )

    def _upsert(
        self,
        folder_root: Path,
        file_path: Path,
        file_size: int,
        file_mtime_ns: int,
        status: str,
        exact_hash: str | None,
        phash_hex: str | None,
        error_text: str | None,
    ) -> None:
        now = datetime.now(timezone.utc)
        query = """
            INSERT INTO scan_cache (
                folder_root,
                file_path,
                file_size,
                file_mtime_ns,
                status,
                exact_hash,
                phash_hex,
                error_text,
                scanned_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (folder_root, file_path)
            DO UPDATE SET
                file_size = EXCLUDED.file_size,
                file_mtime_ns = EXCLUDED.file_mtime_ns,
                status = EXCLUDED.status,
                exact_hash = EXCLUDED.exact_hash,
                phash_hex = EXCLUDED.phash_hex,
                error_text = EXCLUDED.error_text,
                scanned_at = EXCLUDED.scanned_at
        """
        with psycopg.connect(self.dsn) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    query,
                    (
                        str(folder_root),
                        str(file_path),
                        file_size,
                        file_mtime_ns,
                        status,
                        exact_hash,
                        phash_hex,
                        error_text,
                        now,
                    ),
                )
            conn.commit()

    def get_folder_entries(self, folder_root: Path) -> dict[str, CachedFolderEntry]:
        query = """
            SELECT file_path, file_size, file_mtime_ns, status, exact_hash, phash_hex, error_text
            FROM scan_cache
            WHERE folder_root = %s
        """

        with psycopg.connect(self.dsn, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute(query, (str(folder_root),))
                rows = cur.fetchall()

        return {
            row["file_path"]: CachedFolderEntry(
                file_size=int(row["file_size"]),
                file_mtime_ns=int(row["file_mtime_ns"]),
                status=row["status"],
                exact_hash=row["exact_hash"],
                phash_hex=row["phash_hex"],
                error_text=row["error_text"],
            )
            for row in rows
        }

    def batch_upsert(self, rows: list[CacheUpsertRow]) -> None:
        if not rows:
            return

        query = """
            INSERT INTO scan_cache (
                folder_root,
                file_path,
                file_size,
                file_mtime_ns,
                status,
                exact_hash,
                phash_hex,
                error_text,
                scanned_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW())
            ON CONFLICT (folder_root, file_path)
            DO UPDATE SET
                file_size = EXCLUDED.file_size,
                file_mtime_ns = EXCLUDED.file_mtime_ns,
                status = EXCLUDED.status,
                exact_hash = EXCLUDED.exact_hash,
                phash_hex = EXCLUDED.phash_hex,
                error_text = EXCLUDED.error_text,
                scanned_at = EXCLUDED.scanned_at
        """

        values = [
            (
                row.folder_root,
                row.file_path,
                row.file_size,
                row.file_mtime_ns,
                row.status,
                row.exact_hash,
                row.phash_hex,
                row.error_text,
            )
            for row in rows
        ]

        with psycopg.connect(self.dsn) as conn:
            with conn.cursor() as cur:
                cur.executemany(query, values)
            conn.commit()

    def get_folder_summary(self, folder_root: Path) -> FolderSummary:
        query = """
            SELECT
                folder_root,
                COUNT(*)::BIGINT AS total_files,
                COUNT(*) FILTER (WHERE status = 'ok')::BIGINT AS ok_files,
                COUNT(*) FILTER (WHERE status = 'skipped')::BIGINT AS skipped_files,
                COALESCE(SUM(file_size), 0)::BIGINT AS total_size_bytes,
                MAX(scanned_at) AS last_scanned_at,
                COALESCE(
                    (
                        SELECT SUM(hash_groups.cnt - 1)
                        FROM (
                            SELECT exact_hash, COUNT(*)::BIGINT AS cnt
                            FROM scan_cache sc2
                            WHERE sc2.folder_root = sc.folder_root
                              AND sc2.status = 'ok'
                              AND sc2.exact_hash IS NOT NULL
                            GROUP BY exact_hash
                            HAVING COUNT(*) > 1
                        ) AS hash_groups
                    ),
                    0
                )::BIGINT AS duplicate_candidates
            FROM scan_cache sc
            WHERE folder_root = %s
            GROUP BY folder_root
        """

        with psycopg.connect(self.dsn, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute(query, (str(folder_root),))
                row = cur.fetchone()

        if row is None:
            return FolderSummary(
                folder_root=str(folder_root),
                total_files=0,
                ok_files=0,
                skipped_files=0,
                duplicate_candidates=0,
                total_size_bytes=0,
                last_scanned_at=None,
            )

        return FolderSummary(
            folder_root=row["folder_root"],
            total_files=int(row["total_files"]),
            ok_files=int(row["ok_files"]),
            skipped_files=int(row["skipped_files"]),
            duplicate_candidates=int(row["duplicate_candidates"]),
            total_size_bytes=int(row["total_size_bytes"]),
            last_scanned_at=row["last_scanned_at"],
        )

    def list_recent_folder_summaries(self, limit: int = 20) -> list[FolderSummary]:
        query = """
            SELECT
                folder_root,
                COUNT(*)::BIGINT AS total_files,
                COUNT(*) FILTER (WHERE status = 'ok')::BIGINT AS ok_files,
                COUNT(*) FILTER (WHERE status = 'skipped')::BIGINT AS skipped_files,
                COALESCE(SUM(file_size), 0)::BIGINT AS total_size_bytes,
                MAX(scanned_at) AS last_scanned_at,
                COALESCE(
                    (
                        SELECT SUM(hash_groups.cnt - 1)
                        FROM (
                            SELECT exact_hash, COUNT(*)::BIGINT AS cnt
                            FROM scan_cache sc2
                            WHERE sc2.folder_root = sc.folder_root
                              AND sc2.status = 'ok'
                              AND sc2.exact_hash IS NOT NULL
                            GROUP BY exact_hash
                            HAVING COUNT(*) > 1
                        ) AS hash_groups
                    ),
                    0
                )::BIGINT AS duplicate_candidates
            FROM scan_cache sc
            GROUP BY folder_root
            ORDER BY MAX(scanned_at) DESC
            LIMIT %s
        """

        with psycopg.connect(self.dsn, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute(query, (limit,))
                rows = cur.fetchall()

        return [
            FolderSummary(
                folder_root=row["folder_root"],
                total_files=int(row["total_files"]),
                ok_files=int(row["ok_files"]),
                skipped_files=int(row["skipped_files"]),
                duplicate_candidates=int(row["duplicate_candidates"]),
                total_size_bytes=int(row["total_size_bytes"]),
                last_scanned_at=row["last_scanned_at"],
            )
            for row in rows
        ]
