from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime
import errno
from pathlib import Path
import shutil
from typing import Iterable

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
class MoveResult:
    src: Path
    dst: Path
    moved: bool
    error: str | None = None


def iter_video_files(root: Path) -> Iterable[Path]:
    for file_path in root.rglob("*"):
        if not file_path.is_file():
            continue
        if file_path.suffix.lower() not in SUPPORTED_VIDEO_EXTENSIONS:
            continue
        yield file_path


def deduplicate_destination(destination: Path) -> Path:
    if not destination.exists():
        return destination

    stem = destination.stem
    suffix = destination.suffix
    counter = 1
    while True:
        candidate = destination.with_name(f"{stem}_{counter}{suffix}")
        if not candidate.exists():
            return candidate
        counter += 1


def safe_move(src: Path, dst: Path) -> tuple[bool, str | None]:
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


def restore_videos(timebased_root: Path, source_root: Path, dry_run: bool) -> list[MoveResult]:
    results: list[MoveResult] = []
    source_root.mkdir(parents=True, exist_ok=True)

    for video_path in iter_video_files(timebased_root):
        destination = deduplicate_destination(source_root / video_path.name)

        if dry_run:
            results.append(MoveResult(src=video_path, dst=destination, moved=False))
            continue

        moved, error = safe_move(video_path, destination)
        results.append(MoveResult(src=video_path, dst=destination, moved=moved, error=error))

    return results


def remove_empty_dirs(root: Path) -> int:
    removed = 0
    for folder in sorted((p for p in root.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
        try:
            next(folder.iterdir())
        except StopIteration:
            folder.rmdir()
            removed += 1
        except OSError:
            continue
    return removed


def write_log(results: list[MoveResult], log_path: Path, dry_run: bool) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    mode = "DRY_RUN" if dry_run else "MOVE"
    lines = ["mode,src,dst,status,error"]

    for item in results:
        status = "planned" if dry_run else ("moved" if item.moved else "failed")
        error = (item.error or "").replace("\n", " ").replace(",", " ")
        lines.append(f"{mode},{item.src},{item.dst},{status},{error}")

    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="TimeBasedVideo altindaki tum videolari tek bir kaynak klasore geri tasir."
    )
    parser.add_argument(
        "--timebased-root",
        required=True,
        help="TimeBasedVideo ana klasoru",
    )
    parser.add_argument(
        "--source-root",
        required=True,
        help="Videolari geri toplamak istedigin eski ana klasor",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Tasima yapmadan sadece hangi dosyanin nereye gidecegini goster",
    )
    parser.add_argument(
        "--cleanup-empty-dirs",
        action="store_true",
        help="Tasima sonrasi TimeBasedVideo altinda bos kalan klasorleri sil",
    )
    parser.add_argument(
        "--log-file",
        default="",
        help="CSV log dosyasi yolu (bos birakilirsa otomatik ad uretilir)",
    )
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    timebased_root = Path(args.timebased_root).expanduser().resolve()
    source_root = Path(args.source_root).expanduser().resolve()

    if not timebased_root.exists() or not timebased_root.is_dir():
        print(f"HATA: timebased-root gecersiz: {timebased_root}")
        return 1

    if source_root == timebased_root:
        print("HATA: source-root ve timebased-root ayni olamaz.")
        return 1

    results = restore_videos(timebased_root, source_root, dry_run=args.dry_run)

    planned_count = len(results)
    moved_count = sum(1 for r in results if r.moved)
    failed_count = sum(1 for r in results if r.error)

    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    default_log = Path.cwd() / f"video_restore_log_{timestamp}.csv"
    log_path = Path(args.log_file).expanduser().resolve() if args.log_file else default_log
    write_log(results, log_path, dry_run=args.dry_run)

    print(f"Toplam video: {planned_count}")
    if args.dry_run:
        print("Dry-run modunda tasima yapilmadi.")
    else:
        print(f"Tasinan: {moved_count}")
        print(f"Basarisiz: {failed_count}")

    if not args.dry_run and args.cleanup_empty_dirs:
        removed_dirs = remove_empty_dirs(timebased_root)
        print(f"Silinen bos klasor: {removed_dirs}")

    print(f"Log: {log_path}")

    if not args.dry_run and failed_count > 0:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
