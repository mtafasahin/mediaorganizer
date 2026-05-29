from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
import threading
import time
from typing import Callable, Dict, Iterable, List, Set

from PIL import Image, UnidentifiedImageError
import imagehash

from db_cache import CacheUpsertRow, CachedFolderEntry, PostgresScanCache

try:
    from pillow_heif import register_heif_opener

    register_heif_opener()
except Exception:
    # Optional dependency: without this, HEIC/HEIF files may be skipped.
    pass

SUPPORTED_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".bmp",
    ".tif",
    ".tiff",
    ".heic",
    ".heif",
}


@dataclass
class ImageRecord:
    path: Path
    exact_hash: str
    phash_int: int
    phash_hex: str
    file_size: int


class ScanWorker:
    def __init__(
        self,
        root: Path,
        hash_size: int = 16,
        cache: PostgresScanCache | None = None,
        performance_mode: bool = False,
        max_workers: int = 4,
        db_batch_size: int = 200,
        excluded_paths: List[Path] | None = None,
    ) -> None:
        self.root = root
        self.hash_size = hash_size
        self.cache = cache
        self.performance_mode = performance_mode
        self.max_workers = max(1, max_workers)
        self.db_batch_size = max(50, db_batch_size)
        self.excluded_paths = [path.resolve() for path in (excluded_paths or [])]
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._lock = threading.Lock()
        self._pause_event = threading.Event()
        self._pause_event.set()
        self._stop_event = threading.Event()

        self.total = 0
        self.current = 0
        self.current_path = ""
        self.status = "idle"
        self.current_action = "prepare"
        self.skipped_count = 0
        self.cache_hit_count = 0
        self.records: List[ImageRecord] = []
        self.skipped: List[str] = []
        self.error_message = ""
        self._pending_upserts: List[CacheUpsertRow] = []

    def start(self) -> None:
        with self._lock:
            if self.status != "idle":
                return
            self.status = "running"
        self._thread.start()

    def pause(self) -> None:
        with self._lock:
            if self.status == "running":
                self.status = "paused"
                self._pause_event.clear()

    def resume(self) -> None:
        with self._lock:
            if self.status == "paused":
                self.status = "running"
                self._pause_event.set()

    def stop(self) -> None:
        self._stop_event.set()
        self._pause_event.set()

    def is_alive(self) -> bool:
        return self._thread.is_alive()

    def snapshot(self) -> Dict[str, object]:
        with self._lock:
            return {
                "total": self.total,
                "current": self.current,
                "current_path": self.current_path,
                "status": self.status,
                "current_action": self.current_action,
                "skipped_count": self.skipped_count,
                "cache_hit_count": self.cache_hit_count,
                "records": list(self.records),
                "skipped": list(self.skipped),
                "error_message": self.error_message,
            }

    def _is_stopped(self) -> bool:
        return self._stop_event.is_set()

    def _wait_if_paused(self) -> bool:
        while not self._pause_event.is_set():
            if self._is_stopped():
                return False
            time.sleep(0.1)
        return not self._is_stopped()

    def _set_stopped(self) -> None:
        with self._lock:
            self.status = "stopped"
            self.current_action = "stopped"

    def _mark_progress(self, file_path: Path, action: str) -> None:
        with self._lock:
            self.current += 1
            self.current_path = str(file_path)
            self.current_action = action

    def _mark_skipped(self, file_path: Path, message: str) -> None:
        with self._lock:
            self.skipped.append(f"{file_path}: {message}")
            self.skipped_count = len(self.skipped)
            self.current += 1
            self.current_path = str(file_path)
            self.current_action = "skipped"

    def _mark_cached_ok(self, file_path: Path, stat_size: int, exact_hash: str, phash_hex: str) -> bool:
        try:
            phash_int = int(phash_hex, 16)
        except ValueError:
            return False

        with self._lock:
            self.records.append(
                ImageRecord(
                    path=file_path,
                    exact_hash=exact_hash,
                    phash_int=phash_int,
                    phash_hex=phash_hex,
                    file_size=stat_size,
                )
            )
            self.cache_hit_count += 1
            self.current += 1
            self.current_path = str(file_path)
            self.current_action = "cache_hit"
        return True

    def _mark_cached_skipped(self, file_path: Path, error_text: str | None) -> None:
        message = error_text or "Önceki taramada atlandı"
        with self._lock:
            self.skipped.append(f"{file_path}: {message}")
            self.skipped_count = len(self.skipped)
            self.cache_hit_count += 1
            self.current += 1
            self.current_path = str(file_path)
            self.current_action = "cache_hit"

    def _mark_hash_ok(self, file_path: Path, stat_size: int, exact_hash: str, phash_hex: str) -> None:
        with self._lock:
            self.records.append(
                ImageRecord(
                    path=file_path,
                    exact_hash=exact_hash,
                    phash_int=int(phash_hex, 16),
                    phash_hex=phash_hex,
                    file_size=stat_size,
                )
            )
            self.current += 1
            self.current_path = str(file_path)
            self.current_action = "ok"

    def _queue_upsert_ok(self, file_path: Path, stat_size: int, mtime_ns: int, exact_hash: str, phash_hex: str) -> None:
        if self.cache is None:
            return
        self._pending_upserts.append(
            CacheUpsertRow(
                folder_root=str(self.root),
                file_path=str(file_path),
                file_size=stat_size,
                file_mtime_ns=mtime_ns,
                status="ok",
                exact_hash=exact_hash,
                phash_hex=phash_hex,
                error_text=None,
            )
        )
        self._flush_pending_upserts_if_needed()

    def _queue_upsert_skipped(self, file_path: Path, stat_size: int, mtime_ns: int, error_text: str) -> None:
        if self.cache is None:
            return
        self._pending_upserts.append(
            CacheUpsertRow(
                folder_root=str(self.root),
                file_path=str(file_path),
                file_size=stat_size,
                file_mtime_ns=mtime_ns,
                status="skipped",
                exact_hash=None,
                phash_hex=None,
                error_text=error_text,
            )
        )
        self._flush_pending_upserts_if_needed()

    def _flush_pending_upserts_if_needed(self) -> None:
        if self.cache is None:
            return
        if len(self._pending_upserts) < self.db_batch_size:
            return
        self.cache.batch_upsert(self._pending_upserts)
        self._pending_upserts = []

    def _flush_pending_upserts(self) -> None:
        if self.cache is None:
            return
        if not self._pending_upserts:
            return
        self.cache.batch_upsert(self._pending_upserts)
        self._pending_upserts = []

    def _try_consume_cache(
        self,
        file_path: Path,
        stat_size: int,
        mtime_ns: int,
        cached_entry: CachedFolderEntry | None,
    ) -> bool:
        if cached_entry is None:
            return False
        if cached_entry.file_size != stat_size or cached_entry.file_mtime_ns != mtime_ns:
            return False

        if cached_entry.status == "ok" and cached_entry.exact_hash and cached_entry.phash_hex:
            return self._mark_cached_ok(file_path, stat_size, cached_entry.exact_hash, cached_entry.phash_hex)

        # Always reprocess previously skipped files to allow recovery from transient errors.
        if cached_entry.status == "skipped":
            return False

        return False

    def _hash_file(self, file_path: Path, stat_size: int) -> tuple[str, str, int]:
        exact_hash = compute_exact_hash(file_path)
        phash = compute_phash(file_path, hash_size=self.hash_size)
        return exact_hash, str(phash), stat_size

    def _process_sequential(self, image_paths: List[Path], cached_entries: dict[str, CachedFolderEntry]) -> None:
        for file_path in image_paths:
            if self._is_stopped() or not self._wait_if_paused():
                self._set_stopped()
                return

            try:
                stat_info = file_path.stat()
            except OSError as exc:
                self._mark_skipped(file_path, str(exc))
                continue

            with self._lock:
                self.current_path = str(file_path)
                self.current_action = "hash"

            cached_entry = cached_entries.get(str(file_path))
            if self._try_consume_cache(file_path, stat_info.st_size, stat_info.st_mtime_ns, cached_entry):
                continue

            try:
                exact_hash, phash_hex, stat_size = self._hash_file(file_path, stat_info.st_size)
                self._mark_hash_ok(file_path, stat_size, exact_hash, phash_hex)
                self._queue_upsert_ok(file_path, stat_size, stat_info.st_mtime_ns, exact_hash, phash_hex)
            except (UnidentifiedImageError, OSError, ValueError) as exc:
                self._mark_skipped(file_path, str(exc))
                self._queue_upsert_skipped(file_path, stat_info.st_size, stat_info.st_mtime_ns, str(exc))

    def _consume_done_futures(
        self,
        in_flight: Dict[Future[tuple[str, str, int]], tuple[Path, int, int]],
        block: bool,
    ) -> None:
        if not in_flight:
            return

        timeout = None if block else 0
        done, _ = wait(set(in_flight.keys()), timeout=timeout, return_when=FIRST_COMPLETED)
        for future in done:
            file_path, stat_size, mtime_ns = in_flight.pop(future)
            try:
                exact_hash, phash_hex, _ = future.result()
                self._mark_hash_ok(file_path, stat_size, exact_hash, phash_hex)
                self._queue_upsert_ok(file_path, stat_size, mtime_ns, exact_hash, phash_hex)
            except (UnidentifiedImageError, OSError, ValueError) as exc:
                self._mark_skipped(file_path, str(exc))
                self._queue_upsert_skipped(file_path, stat_size, mtime_ns, str(exc))

    def _process_parallel(self, image_paths: List[Path], cached_entries: dict[str, CachedFolderEntry]) -> None:
        in_flight: Dict[Future[tuple[str, str, int]], tuple[Path, int, int]] = {}
        max_in_flight = max(self.max_workers * 4, self.max_workers)

        with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
            for file_path in image_paths:
                if self._is_stopped() or not self._wait_if_paused():
                    self._set_stopped()
                    for future in in_flight:
                        future.cancel()
                    return

                try:
                    stat_info = file_path.stat()
                except OSError as exc:
                    self._mark_skipped(file_path, str(exc))
                    continue

                with self._lock:
                    self.current_path = str(file_path)
                    self.current_action = "hash"

                cached_entry = cached_entries.get(str(file_path))
                if self._try_consume_cache(file_path, stat_info.st_size, stat_info.st_mtime_ns, cached_entry):
                    continue

                future = executor.submit(self._hash_file, file_path, stat_info.st_size)
                in_flight[future] = (file_path, stat_info.st_size, stat_info.st_mtime_ns)

                while len(in_flight) >= max_in_flight:
                    self._consume_done_futures(in_flight, block=True)

            while in_flight:
                if self._is_stopped():
                    self._set_stopped()
                    for future in in_flight:
                        future.cancel()
                    return
                self._consume_done_futures(in_flight, block=True)

    def _run(self) -> None:
        try:
            image_paths = list(iter_image_paths(self.root, excluded_paths=self.excluded_paths))
            with self._lock:
                self.total = len(image_paths)
                self.current_action = "prepare"

            cached_entries: dict[str, CachedFolderEntry] = {}
            if self.cache is not None:
                self.cache.ensure_schema()
                cached_entries = self.cache.get_folder_entries(self.root)

            if not image_paths:
                with self._lock:
                    self.status = "completed"
                    self.current_action = "done"
                return

            use_parallel = self.performance_mode and self.max_workers > 1
            if use_parallel:
                self._process_parallel(image_paths, cached_entries)
            else:
                self._process_sequential(image_paths, cached_entries)

            self._flush_pending_upserts()

            if self._is_stopped():
                self._set_stopped()
                return

            with self._lock:
                self.status = "completed"
                self.current_action = "done"
        except Exception as exc:
            with self._lock:
                self.status = "error"
                self.current_action = "error"
                self.error_message = str(exc)


class BKNode:
    def __init__(self, value: int, index: int) -> None:
        self.value = value
        self.indexes = [index]
        self.children: Dict[int, "BKNode"] = {}


class BKTree:
    def __init__(self) -> None:
        self.root: BKNode | None = None

    def add(self, value: int, index: int) -> None:
        if self.root is None:
            self.root = BKNode(value, index)
            return

        node = self.root
        while True:
            distance = hamming_distance(node.value, value)
            if distance == 0:
                node.indexes.append(index)
                return
            child = node.children.get(distance)
            if child is None:
                node.children[distance] = BKNode(value, index)
                return
            node = child

    def query(self, value: int, max_distance: int) -> List[int]:
        if self.root is None:
            return []
        result: List[int] = []
        stack = [self.root]

        while stack:
            node = stack.pop()
            distance = hamming_distance(node.value, value)
            if distance <= max_distance:
                result.extend(node.indexes)

            low = distance - max_distance
            high = distance + max_distance
            for edge_distance, child in node.children.items():
                if low <= edge_distance <= high:
                    stack.append(child)

        return result


class UnionFind:
    def __init__(self, size: int) -> None:
        self.parent = list(range(size))
        self.rank = [0] * size

    def find(self, x: int) -> int:
        if self.parent[x] != x:
            self.parent[x] = self.find(self.parent[x])
        return self.parent[x]

    def union(self, a: int, b: int) -> None:
        root_a = self.find(a)
        root_b = self.find(b)
        if root_a == root_b:
            return

        if self.rank[root_a] < self.rank[root_b]:
            self.parent[root_a] = root_b
        elif self.rank[root_a] > self.rank[root_b]:
            self.parent[root_b] = root_a
        else:
            self.parent[root_b] = root_a
            self.rank[root_a] += 1


def hamming_distance(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def is_path_excluded(file_path: Path, excluded_paths: List[Path]) -> bool:
    for excluded_path in excluded_paths:
        try:
            file_path.relative_to(excluded_path)
            return True
        except ValueError:
            continue
    return False


def iter_image_paths(root: Path, excluded_paths: List[Path] | None = None) -> Iterable[Path]:
    normalized_excluded = [path.resolve() for path in (excluded_paths or [])]
    for file_path in root.rglob("*"):
        if not file_path.is_file():
            continue
        if file_path.suffix.lower() not in SUPPORTED_EXTENSIONS:
            continue
        if is_path_excluded(file_path, normalized_excluded):
            continue
        yield file_path


def compute_exact_hash(file_path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = sha256()
    with file_path.open("rb") as file:
        while True:
            chunk = file.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def compute_phash(file_path: Path, hash_size: int = 16) -> imagehash.ImageHash:
    with Image.open(file_path) as image:
        image = image.convert("RGB")
        return imagehash.phash(image, hash_size=hash_size)


def scan_images(
    root: Path,
    hash_size: int = 16,
    progress_callback: Callable[[int, int, Path | None, str, int], None] | None = None,
    excluded_paths: List[Path] | None = None,
) -> tuple[List[ImageRecord], List[str]]:
    records: List[ImageRecord] = []
    skipped: List[str] = []

    image_paths = list(iter_image_paths(root, excluded_paths=excluded_paths))
    total = len(image_paths)

    if progress_callback is not None:
        progress_callback(0, total, None, "prepare", 0)

    for index, file_path in enumerate(image_paths, start=1):
        try:
            exact_hash = compute_exact_hash(file_path)
            phash = compute_phash(file_path, hash_size=hash_size)
            records.append(
                ImageRecord(
                    path=file_path,
                    exact_hash=exact_hash,
                    phash_int=int(str(phash), 16),
                    phash_hex=str(phash),
                    file_size=file_path.stat().st_size,
                )
            )
            if progress_callback is not None:
                progress_callback(index, total, file_path, "ok", len(skipped))
        except (UnidentifiedImageError, OSError, ValueError) as exc:
            skipped.append(f"{file_path}: {exc}")
            if progress_callback is not None:
                progress_callback(index, total, file_path, "skipped", len(skipped))

    return records, skipped


def find_exact_duplicate_groups(records: List[ImageRecord]) -> List[List[ImageRecord]]:
    by_hash: Dict[str, List[ImageRecord]] = {}
    for record in records:
        by_hash.setdefault(record.exact_hash, []).append(record)

    groups = [group for group in by_hash.values() if len(group) > 1]
    groups.sort(key=len, reverse=True)
    return groups


def find_similar_groups(records: List[ImageRecord], threshold: int = 6) -> List[List[ImageRecord]]:
    if not records:
        return []

    tree = BKTree()
    for index, record in enumerate(records):
        tree.add(record.phash_int, index)

    uf = UnionFind(len(records))

    for index, record in enumerate(records):
        neighbors = tree.query(record.phash_int, threshold)
        for neighbor in neighbors:
            if neighbor <= index:
                continue
            if hamming_distance(record.phash_int, records[neighbor].phash_int) <= threshold:
                uf.union(index, neighbor)

    grouped_indexes: Dict[int, List[int]] = {}
    for index in range(len(records)):
        root = uf.find(index)
        grouped_indexes.setdefault(root, []).append(index)

    groups = [
        [records[idx] for idx in indexes]
        for indexes in grouped_indexes.values()
        if len(indexes) > 1
    ]
    groups.sort(key=len, reverse=True)
    return groups


def unique_records_from_groups(groups: List[List[ImageRecord]]) -> List[ImageRecord]:
    seen: Set[Path] = set()
    unique: List[ImageRecord] = []

    for group in groups:
        for record in group:
            if record.path in seen:
                continue
            seen.add(record.path)
            unique.append(record)

    return unique


def move_non_kept_files(
    group: List[ImageRecord],
    keep_path: Path,
    source_root: Path,
    quarantine_root: Path,
) -> List[tuple[Path, Path]]:
    moved: List[tuple[Path, Path]] = []

    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    for record in group:
        if record.path == keep_path:
            continue

        if not record.path.exists():
            continue

        try:
            relative = record.path.relative_to(source_root)
        except ValueError:
            relative = Path(record.path.name)

        destination = quarantine_root / timestamp / relative
        destination.parent.mkdir(parents=True, exist_ok=True)

        if destination.exists():
            stem = destination.stem
            suffix = destination.suffix
            counter = 1
            while destination.exists():
                destination = destination.with_name(f"{stem}_{counter}{suffix}")
                counter += 1

        record.path.rename(destination)
        moved.append((record.path, destination))

    return moved
