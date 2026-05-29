from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import errno
from pathlib import Path
import shutil
from typing import Callable, Iterable

from PIL import Image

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

EXIF_DATE_TAGS = (36867, 36868, 306)
PNG_DATE_KEYS = (
    "creation_time",
    "date:create",
    "date:modify",
    "timestamp",
)


@dataclass
class FileDateInfo:
    file_path: Path
    detected_at: datetime
    source: str


@dataclass
class PlannedMove:
    src: Path
    dst: Path
    detected_at: datetime
    source: str


def iter_image_files(root: Path, excluded_roots: list[Path] | None = None) -> Iterable[Path]:
    normalized_excluded = [path.resolve() for path in (excluded_roots or [])]
    for file_path in root.rglob("*"):
        if not file_path.is_file():
            continue
        if file_path.suffix.lower() not in SUPPORTED_EXTENSIONS:
            continue
        if _has_karantina_segment(file_path):
            continue
        if _is_excluded(file_path, normalized_excluded):
            continue
        yield file_path


def detect_image_datetime(file_path: Path) -> FileDateInfo:
    try:
        with Image.open(file_path) as image:
            exif = image.getexif()
            for tag_id in EXIF_DATE_TAGS:
                raw = exif.get(tag_id)
                parsed = _parse_exif_datetime(raw)
                if parsed is not None:
                    return FileDateInfo(file_path=file_path, detected_at=parsed, source="exif")

            for key in PNG_DATE_KEYS:
                raw = image.info.get(key)
                parsed = _parse_flexible_datetime(raw)
                if parsed is not None:
                    return FileDateInfo(file_path=file_path, detected_at=parsed, source=f"metadata:{key}")
    except Exception:
        pass

    stat_info = file_path.stat()
    return FileDateInfo(
        file_path=file_path,
        detected_at=datetime.fromtimestamp(stat_info.st_mtime),
        source="filesystem_mtime",
    )


def build_move_plan(source_root: Path, time_based_root: Path) -> list[PlannedMove]:
    return build_move_plan_with_progress(source_root, time_based_root)


def build_move_plan_with_progress(
    source_root: Path,
    time_based_root: Path,
    on_progress: Callable[[int, int, Path], None] | None = None,
) -> list[PlannedMove]:
    excluded = [time_based_root.resolve()]
    planned: list[PlannedMove] = []

    files = list(iter_image_files(source_root, excluded_roots=excluded))
    total = len(files)

    for index, file_path in enumerate(files, start=1):
        if on_progress is not None:
            on_progress(index, total, file_path)
        info = detect_image_datetime(file_path)
        source_folder = _normalize_source_folder(info.source)
        month_folder = info.detected_at.strftime("%Y%m")
        destination = time_based_root / source_folder / month_folder / file_path.name
        destination = _deduplicate_destination(destination)

        if file_path.resolve() == destination.resolve():
            continue

        planned.append(
            PlannedMove(
                src=file_path,
                dst=destination,
                detected_at=info.detected_at,
                source=info.source,
            )
        )

    return planned


def apply_move_plan(
    plan: list[PlannedMove],
    on_progress: Callable[[int, int, PlannedMove, bool, str | None], None] | None = None,
) -> list[tuple[Path, Path]]:
    moved: list[tuple[Path, Path]] = []
    total = len(plan)
    for index, item in enumerate(plan, start=1):
        moved_current = False
        error_message: str | None = None
        item.dst.parent.mkdir(parents=True, exist_ok=True)
        if not item.src.exists():
            error_message = "kaynak yok"
            if on_progress is not None:
                on_progress(index, total, item, moved_current, error_message)
            continue

        moved_current, error_message = _safe_move(item.src, item.dst)
        if moved_current:
            moved.append((item.src, item.dst))

        if on_progress is not None:
            on_progress(index, total, item, moved_current, error_message)
    return moved


def _safe_move(src: Path, dst: Path) -> tuple[bool, str | None]:
    try:
        src.rename(dst)
        return True, None
    except OSError as exc:
        if exc.errno not in {errno.EXDEV, errno.EPERM, errno.EACCES}:
            return False, str(exc)

    try:
        shutil.move(str(src), str(dst))
        return True, None
    except Exception as exc:
        return False, str(exc)


def _parse_exif_datetime(raw: object) -> datetime | None:
    if not isinstance(raw, str):
        return None
    value = raw.strip()
    try:
        return datetime.strptime(value, "%Y:%m:%d %H:%M:%S")
    except ValueError:
        return None


def _parse_flexible_datetime(raw: object) -> datetime | None:
    if not isinstance(raw, str):
        return None

    value = raw.strip().replace("Z", "+00:00")
    known_formats = (
        "%Y-%m-%d %H:%M:%S",
        "%Y:%m:%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S",
    )

    for fmt in known_formats:
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue

    try:
        parsed = datetime.fromisoformat(value)
        return parsed.replace(tzinfo=None) if parsed.tzinfo else parsed
    except ValueError:
        return None


def _is_excluded(file_path: Path, excluded_roots: list[Path]) -> bool:
    for root in excluded_roots:
        try:
            file_path.resolve().relative_to(root)
            return True
        except ValueError:
            continue
    return False


def _has_karantina_segment(file_path: Path) -> bool:
    return "_karantina" in {part.lower() for part in file_path.parts}


def _deduplicate_destination(destination: Path) -> Path:
    if not destination.exists():
        return destination

    stem = destination.stem
    suffix = destination.suffix
    counter = 1
    candidate = destination
    while candidate.exists():
        candidate = destination.with_name(f"{stem}_{counter}{suffix}")
        counter += 1
    return candidate


def _normalize_source_folder(source: str) -> str:
    cleaned = source.lower().strip()
    normalized_chars = []
    for char in cleaned:
        if char.isalnum() or char in {"_", "-"}:
            normalized_chars.append(char)
        else:
            normalized_chars.append("_")

    normalized = "".join(normalized_chars)
    while "__" in normalized:
        normalized = normalized.replace("__", "_")

    normalized = normalized.strip("_")
    return normalized or "unknown"
