from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path

CONFIG_PATH = Path(__file__).parent / "appsettings.json"


@dataclass
class AppConfig:
    source_dir: str
    quarantine_dir: str
    postgres_dsn: str


def default_app_config() -> AppConfig:
    return AppConfig(
        source_dir=str(Path.home() / "Pictures"),
        quarantine_dir=str(Path.home() / "Pictures" / "_karantina"),
        postgres_dsn="postgresql://postgres:postgres@localhost:5432/photo_archive",
    )


def load_app_config() -> AppConfig:
    defaults = default_app_config()

    if not CONFIG_PATH.exists():
        return defaults

    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return defaults

    return AppConfig(
        source_dir=str(raw.get("source_dir") or defaults.source_dir),
        quarantine_dir=str(raw.get("quarantine_dir") or defaults.quarantine_dir),
        postgres_dsn=str(raw.get("postgres_dsn") or defaults.postgres_dsn),
    )


def save_app_config(config: AppConfig) -> None:
    payload = {
        "source_dir": config.source_dir,
        "quarantine_dir": config.quarantine_dir,
        "postgres_dsn": config.postgres_dsn,
    }
    CONFIG_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
