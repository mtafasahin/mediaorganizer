from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Callable, Dict, Iterable, List

import imagehash
from PIL import Image

from duplicate_finder import BKTree, UnionFind, hamming_distance, is_path_excluded
from db_cache import CacheUpsertRow, CachedFolderEntry, PostgresScanCache
from video_date_detector import detect_video_datetime

try:
    import cv2
except Exception as exc:  # pragma: no cover - runtime dependency guard
    cv2 = None
    CV2_IMPORT_ERROR = exc
else:
    CV2_IMPORT_ERROR = None

SUPPORTED_VIDEO_EXTENSIONS = {
    ".mp4",
    ".mov",
    ".m4v",
    ".avi",
    ".mkv",
    ".wmv",
    ".webm",
    ".flv",
    ".mpeg",
    ".mpg",
}


@dataclass
class VideoRecord:
    path: Path
    exact_hash: str
    phash_int: int
    file_size: int
    sampled_frames: int


def iter_video_paths(root: Path, excluded_paths: List[Path] | None = None) -> Iterable[Path]:
    normalized_excluded = [path.resolve() for path in (excluded_paths or [])]
    for file_path in root.rglob("*"):
        if not file_path.is_file():
            continue
        if file_path.suffix.lower() not in SUPPORTED_VIDEO_EXTENSIONS:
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


def _build_sample_indexes(frame_count: int, sample_frames: int) -> List[int]:
    if frame_count <= 0:
        return [0]
    if frame_count <= sample_frames:
        return list(range(frame_count))

    indexes: List[int] = []
    step = (frame_count - 1) / (sample_frames - 1)
    for i in range(sample_frames):
        indexes.append(int(round(i * step)))
    return sorted(set(indexes))


def _aggregate_hashes(sampled_hashes: List[int], bit_count: int) -> int:
    if not sampled_hashes:
        raise ValueError("Video icin pHash uretilemedi")

    result = 0
    half = len(sampled_hashes) / 2
    for bit in range(bit_count):
        ones = 0
        for value in sampled_hashes:
            if (value >> bit) & 1:
                ones += 1
        if ones >= half:
            result |= 1 << bit
    return result


def compute_video_phash(file_path: Path, sample_frames: int = 8, hash_size: int = 8) -> tuple[int, int]:
    if cv2 is None:
        raise RuntimeError(f"opencv-python-headless import edilemedi: {CV2_IMPORT_ERROR}")

    capture = cv2.VideoCapture(str(file_path))
    if not capture.isOpened():
        capture.release()
        raise ValueError("Video acilamadi")

    sampled_hashes: List[int] = []
    frame_count = int(capture.get(cv2.CAP_PROP_FRAME_COUNT))
    indexes = _build_sample_indexes(frame_count, max(2, sample_frames))

    for frame_index in indexes:
        if frame_count > 0:
            capture.set(cv2.CAP_PROP_POS_FRAMES, frame_index)
        ok, frame = capture.read()
        if not ok or frame is None:
            continue

        rgb_frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        pil_image = Image.fromarray(rgb_frame)
        phash_value = int(str(imagehash.phash(pil_image, hash_size=hash_size)), 16)
        sampled_hashes.append(phash_value)

    capture.release()

    bit_count = hash_size * hash_size
    aggregated = _aggregate_hashes(sampled_hashes, bit_count)
    return aggregated, len(sampled_hashes)


def scan_videos(
    root: Path,
    sample_frames: int = 8,
    hash_size: int = 8,
    progress_callback: Callable[[int, int, Path | None, str, int], None] | None = None,
    excluded_paths: List[Path] | None = None,
    cache: PostgresScanCache | None = None,
    db_batch_size: int = 200,
) -> tuple[List[VideoRecord], List[str]]:
    records: List[VideoRecord] = []
    skipped: List[str] = []
    pending_upserts: List[CacheUpsertRow] = []

    video_paths = list(iter_video_paths(root, excluded_paths=excluded_paths))
    total = len(video_paths)
    cached_entries: dict[str, CachedFolderEntry] = {}

    if cache is not None:
        cache.ensure_schema()
        cached_entries = cache.get_folder_entries(root)

    if progress_callback is not None:
        progress_callback(0, total, None, "prepare", 0)

    def flush_pending_upserts() -> None:
        nonlocal pending_upserts
        if cache is None or not pending_upserts:
            return
        cache.batch_upsert(pending_upserts)
        pending_upserts = []

    for index, file_path in enumerate(video_paths, start=1):
        try:
            stat_info = file_path.stat()
            cached_entry = cached_entries.get(str(file_path))
            if (
                cached_entry is not None
                and cached_entry.file_size == stat_info.st_size
                and cached_entry.file_mtime_ns == stat_info.st_mtime_ns
            ):
                if cached_entry.status == "ok" and cached_entry.exact_hash and cached_entry.phash_hex:
                    records.append(
                        VideoRecord(
                            path=file_path,
                            exact_hash=cached_entry.exact_hash,
                            phash_int=int(cached_entry.phash_hex, 16),
                            file_size=stat_info.st_size,
                            sampled_frames=sample_frames,
                        )
                    )
                    if progress_callback is not None:
                        progress_callback(index, total, file_path, "cache_hit", len(skipped))
                    continue

            exact_hash = compute_exact_hash(file_path)
            phash_int, sampled = compute_video_phash(file_path, sample_frames=sample_frames, hash_size=hash_size)
            records.append(
                VideoRecord(
                    path=file_path,
                    exact_hash=exact_hash,
                    phash_int=phash_int,
                    file_size=file_path.stat().st_size,
                    sampled_frames=sampled,
                )
            )

            if cache is not None:
                phash_width = max(1, (hash_size * hash_size + 3) // 4)
                pending_upserts.append(
                    CacheUpsertRow(
                        folder_root=str(root),
                        file_path=str(file_path),
                        file_size=stat_info.st_size,
                        file_mtime_ns=stat_info.st_mtime_ns,
                        status="ok",
                        exact_hash=exact_hash,
                        phash_hex=format(phash_int, f"0{phash_width}x"),
                        error_text=None,
                    )
                )
                if len(pending_upserts) >= max(50, db_batch_size):
                    flush_pending_upserts()

            if progress_callback is not None:
                progress_callback(index, total, file_path, "ok", len(skipped))
        except Exception as exc:
            skipped.append(f"{file_path}: {exc}")

            if cache is not None:
                try:
                    stat_info = file_path.stat()
                    pending_upserts.append(
                        CacheUpsertRow(
                            folder_root=str(root),
                            file_path=str(file_path),
                            file_size=stat_info.st_size,
                            file_mtime_ns=stat_info.st_mtime_ns,
                            status="skipped",
                            exact_hash=None,
                            phash_hex=None,
                            error_text=str(exc),
                        )
                    )
                    if len(pending_upserts) >= max(50, db_batch_size):
                        flush_pending_upserts()
                except OSError:
                    pass

            if progress_callback is not None:
                progress_callback(index, total, file_path, "skipped", len(skipped))

    flush_pending_upserts()

    return records, skipped


def find_exact_duplicate_groups(records: List[VideoRecord]) -> List[List[VideoRecord]]:
    by_hash: Dict[str, List[VideoRecord]] = {}
    for record in records:
        by_hash.setdefault(record.exact_hash, []).append(record)

    groups = [group for group in by_hash.values() if len(group) > 1]
    groups.sort(key=len, reverse=True)
    return groups


def find_similar_groups(records: List[VideoRecord], threshold: int = 10) -> List[List[VideoRecord]]:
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
        root_index = uf.find(index)
        grouped_indexes.setdefault(root_index, []).append(index)

    groups = [
        [records[idx] for idx in indexes]
        for indexes in grouped_indexes.values()
        if len(indexes) > 1
    ]
    groups.sort(key=len, reverse=True)
    return groups


def choose_keep_video_path(paths: List[Path]) -> Path:
    max_size = max(path.stat().st_size for path in paths)
    size_candidates = [path for path in paths if path.stat().st_size == max_size]

    no_hash_candidates = [path for path in size_candidates if "#" not in path.name]
    preferred_pool = no_hash_candidates if no_hash_candidates else size_candidates

    return sorted(preferred_pool, key=lambda path: path.name.lower())[0]


def move_non_kept_video_paths(
    group_paths: List[Path],
    keep_path: Path,
    source_root: Path,
    quarantine_root: Path,
) -> List[tuple[Path, Path]]:
    moved: List[tuple[Path, Path]] = []

    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    for file_path in group_paths:
        if file_path == keep_path:
            continue
        if not file_path.exists():
            continue

        try:
            relative = file_path.relative_to(source_root)
        except ValueError:
            relative = Path(file_path.name)

        try:
            detected_at, _ = detect_video_datetime(file_path)
            month_folder = detected_at.strftime("%Y%m")
        except OSError:
            month_folder = datetime.now().strftime("%Y%m")

        destination = quarantine_root / month_folder / timestamp / relative
        destination.parent.mkdir(parents=True, exist_ok=True)

        if destination.exists():
            stem = destination.stem
            suffix = destination.suffix
            counter = 1
            while destination.exists():
                destination = destination.with_name(f"{stem}_{counter}{suffix}")
                counter += 1

        file_path.rename(destination)
        moved.append((file_path, destination))

    return moved
