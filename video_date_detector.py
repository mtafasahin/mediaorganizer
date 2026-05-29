from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import subprocess
from typing import Iterable

VIDEO_DATE_KEYS = (
    "creation_time",
    "com.apple.quicktime.creationdate",
    "date",
    "date_utc",
)


def detect_video_datetime(file_path: Path) -> tuple[datetime, str]:
    metadata_datetime, source = _detect_from_ffprobe(file_path)
    if metadata_datetime is not None:
        return metadata_datetime, source

    stat_info = file_path.stat()
    return datetime.fromtimestamp(stat_info.st_mtime), "filesystem_mtime"


def _detect_from_ffprobe(file_path: Path) -> tuple[datetime | None, str]:
    command = [
        "ffprobe",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_entries",
        "format_tags:stream_tags",
        str(file_path),
    ]

    try:
        completed = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=8,
        )
    except (FileNotFoundError, subprocess.SubprocessError, OSError):
        return None, ""

    if completed.returncode != 0 or not completed.stdout.strip():
        return None, ""

    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError:
        return None, ""

    for key, raw_value in _iter_ffprobe_tag_values(payload):
        parsed = _parse_video_datetime(raw_value)
        if parsed is not None:
            return parsed, f"metadata:ffprobe:{key}"

    return None, ""


def _iter_ffprobe_tag_values(payload: dict) -> Iterable[tuple[str, str]]:
    format_tags = payload.get("format", {}).get("tags", {})
    if isinstance(format_tags, dict):
        for key in VIDEO_DATE_KEYS:
            value = format_tags.get(key)
            if isinstance(value, str) and value.strip():
                yield key, value

    streams = payload.get("streams", [])
    if not isinstance(streams, list):
        return

    for stream in streams:
        tags = stream.get("tags", {}) if isinstance(stream, dict) else {}
        if not isinstance(tags, dict):
            continue
        for key in VIDEO_DATE_KEYS:
            value = tags.get(key)
            if isinstance(value, str) and value.strip():
                yield key, value


def _parse_video_datetime(raw: str) -> datetime | None:
    value = raw.strip()
    if not value:
        return None

    candidates = [value]
    if value.endswith("Z"):
        candidates.append(value[:-1] + "+00:00")

    if " " in value and "T" not in value:
        candidates.append(value.replace(" ", "T", 1))

    for candidate in candidates:
        try:
            parsed = datetime.fromisoformat(candidate)
            return parsed.replace(tzinfo=None) if parsed.tzinfo else parsed
        except ValueError:
            pass

    known_formats = (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M:%S.%f",
        "%Y-%m-%dT%H:%M:%S.%f",
        "%Y:%m:%d %H:%M:%S",
    )

    for fmt in known_formats:
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue

    return None
