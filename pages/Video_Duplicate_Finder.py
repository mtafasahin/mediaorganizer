from __future__ import annotations

from pathlib import Path
from typing import List

import streamlit as st

from config_store import AppConfig, CONFIG_PATH, load_app_config, save_app_config
from db_cache import PostgresScanCache
from video_duplicate_finder import (
    VideoRecord,
    choose_keep_video_path,
    find_exact_duplicate_groups,
    find_similar_groups,
    move_non_kept_video_paths,
    scan_videos,
)

st.set_page_config(page_title="Video Tekrar Bulucu", page_icon="🎬", layout="wide")

st.title("Video Tekrar Bulucu")
st.caption("Ayni veya benzer videolari bulur, sectiginiz dosyayi birakir ve digerlerini karantinada YYYYMM/zaman-damgasi altina tasir.")


def format_bytes(size_bytes: int) -> str:
    size = float(size_bytes)
    units = ["B", "KB", "MB", "GB", "TB"]
    for unit in units:
        if size < 1024.0 or unit == units[-1]:
            return f"{size:.1f} {unit}"
        size /= 1024.0


def group_signature(group: List[VideoRecord]) -> str:
    return "|".join(sorted(str(record.path) for record in group))


def update_cache_for_moves(source_root: Path, moved: List[tuple[Path, Path]], enabled: bool, dsn_value: str) -> int:
    if not enabled or not dsn_value or not moved:
        return 0
    cache = PostgresScanCache(dsn_value)
    return cache.mark_paths_quarantined(source_root, moved)


if "video_config_loaded" not in st.session_state:
    loaded_config = load_app_config()
    st.session_state.video_source_input = loaded_config.source_dir
    st.session_state.video_quarantine_input = loaded_config.quarantine_dir
    st.session_state.video_db_dsn = loaded_config.postgres_dsn
    st.session_state.video_config_loaded = True

source_input = st.text_input("Video klasoru", key="video_source_input")
quarantine_input = st.text_input("Karantina klasoru", key="video_quarantine_input")
threshold = st.slider("Benzerlik esigi (dusuk = daha siki)", min_value=0, max_value=32, value=10)
sample_frames = st.slider("Her video icin ornek kare", min_value=2, max_value=20, value=8)
include_exact = st.checkbox("Birebir ayni videolari dahil et", value=True)
include_similar = st.checkbox("Benzer videolari dahil et", value=True)
use_db_cache = st.checkbox("PostgreSQL cache kullan (yarim kalan taramayi surdur)", value=False)
close_completed_groups = st.checkbox("Tamamlanan gruplari kapat", value=True)
db_dsn = st.text_input("PostgreSQL DSN", key="video_db_dsn", disabled=not use_db_cache)

config_cols = st.columns(3)
with config_cols[0]:
    if st.button("Ayarlari Kaydet"):
        loaded = load_app_config()
        save_app_config(
            AppConfig(
                source_dir=source_input,
                quarantine_dir=quarantine_input,
                postgres_dsn=db_dsn or loaded.postgres_dsn,
            )
        )
        st.success(f"Ayarlar kaydedildi: {CONFIG_PATH}")
with config_cols[1]:
    if st.button("Ayarlari Yukle"):
        loaded_config = load_app_config()
        st.session_state.video_source_input = loaded_config.source_dir
        st.session_state.video_quarantine_input = loaded_config.quarantine_dir
        st.session_state.video_db_dsn = loaded_config.postgres_dsn
        st.success("Ayarlar yuklendi.")
        st.rerun()
with config_cols[2]:
    st.caption(f"Konfig: {CONFIG_PATH} (acilista otomatik yuklenir)")

if use_db_cache:
    with st.expander("scan_cache klasor ozeti", expanded=False):
        summary_source = Path(source_input).expanduser().resolve()
        try:
            cache_for_summary = PostgresScanCache(db_dsn)
            cache_for_summary.ensure_schema()

            folder_summary = cache_for_summary.get_folder_summary(summary_source)
            recent_summaries = cache_for_summary.list_recent_folder_summaries(limit=20)

            col1, col2, col3, col4 = st.columns(4)
            with col1:
                st.metric("Toplam kayit", folder_summary.total_files)
            with col2:
                st.metric("Basarili", folder_summary.ok_files)
            with col3:
                st.metric("Atlanan", folder_summary.skipped_files)
            with col4:
                st.metric("Tahmini tekrar adayi", folder_summary.duplicate_candidates)

            st.caption(
                f"Secili klasor boyutu: {format_bytes(folder_summary.total_size_bytes)} | Son tarama: {folder_summary.last_scanned_at or '-'}"
            )

            table_rows = [
                {
                    "Klasor": item.folder_root,
                    "Toplam": item.total_files,
                    "Basarili": item.ok_files,
                    "Atlanan": item.skipped_files,
                    "Tekrar adayi": item.duplicate_candidates,
                    "Boyut": format_bytes(item.total_size_bytes),
                    "Son tarama": item.last_scanned_at,
                }
                for item in recent_summaries
            ]

            if table_rows:
                st.dataframe(table_rows, use_container_width=True, hide_index=True)
            else:
                st.info("scan_cache tablosunda henuz kayit yok.")
        except Exception as exc:
            st.error(f"scan_cache ozeti okunamadi: {exc}")

if "video_groups" not in st.session_state:
    st.session_state.video_groups = []
if "video_source_root" not in st.session_state:
    st.session_state.video_source_root = ""
if "video_quarantine_root" not in st.session_state:
    st.session_state.video_quarantine_root = ""
if "video_completed_groups" not in st.session_state:
    st.session_state.video_completed_groups = set()
if "video_last_move_report" not in st.session_state:
    st.session_state.video_last_move_report = []
if "video_bulk_move_notice" not in st.session_state:
    st.session_state.video_bulk_move_notice = ""
if "video_scan_skipped" not in st.session_state:
    st.session_state.video_scan_skipped = []

if st.button("Videolari Tara", type="primary"):
    source_root = Path(source_input).expanduser().resolve()
    quarantine_root = Path(quarantine_input).expanduser().resolve()

    if not source_root.exists() or not source_root.is_dir():
        st.error("Video klasoru gecersiz.")
    else:
        progress = st.progress(0.0, text="Videolar listeleniyor...")
        status_box = st.empty()

        def on_scan_progress(index: int, total: int, file_path: Path | None, action: str, skipped_count: int) -> None:
            if total <= 0:
                progress.progress(0.0, text="Video bulunamadi")
                return
            progress.progress(index / total, text=f"Taraniyor... {index}/{total}")
            path_name = file_path.name if file_path is not None else "-"
            status_box.info(f"{index}/{total} | Islem: {action} | Atlanan: {skipped_count} | Dosya: {path_name}")

        records, skipped = scan_videos(
            source_root,
            sample_frames=sample_frames,
            progress_callback=on_scan_progress,
            excluded_paths=[quarantine_root],
            cache=PostgresScanCache(db_dsn) if use_db_cache and db_dsn.strip() else None,
        )

        exact_groups: List[List[VideoRecord]] = []
        similar_groups: List[List[VideoRecord]] = []

        if include_exact:
            exact_groups = find_exact_duplicate_groups(records)

        if include_similar:
            similar_candidates = records
            if include_exact:
                exact_paths = {record.path for group in exact_groups for record in group}
                similar_candidates = [record for record in records if record.path not in exact_paths]
            similar_groups = find_similar_groups(similar_candidates, threshold=threshold)

        groups = exact_groups + similar_groups
        groups.sort(key=len, reverse=True)

        st.session_state.video_groups = groups
        st.session_state.video_scan_skipped = skipped
        st.session_state.video_completed_groups = set()
        st.session_state.video_source_root = str(source_root)
        st.session_state.video_quarantine_root = str(quarantine_root)

        progress.progress(1.0, text="Tarama tamamlandi")
        st.success(f"Tarama tamamlandi. {len(records)} video incelendi, {len(groups)} grup bulundu, {len(skipped)} video atlandi.")

if st.session_state.video_scan_skipped:
    with st.expander("Atlanan videolar"):
        for skipped_item in st.session_state.video_scan_skipped:
            st.text(skipped_item)

if st.session_state.video_last_move_report:
    st.success(f"{len(st.session_state.video_last_move_report)} video karantinaya tasindi.")
    with st.expander("Son tasinan videolar"):
        for item in st.session_state.video_last_move_report:
            st.text(item)
    st.session_state.video_last_move_report = []

if st.session_state.video_bulk_move_notice:
    notice_cols = st.columns([6, 1])
    with notice_cols[0]:
        st.success(st.session_state.video_bulk_move_notice)
    with notice_cols[1]:
        if st.button("Kapat", key="close_video_bulk_notice"):
            st.session_state.video_bulk_move_notice = ""
            st.rerun()

groups: List[List[VideoRecord]] = st.session_state.video_groups
if groups:
    pruned_groups: List[List[VideoRecord]] = []
    pruned_file_count = 0
    pruned_completed_groups: set[str] = set()
    for group in groups:
        existing_records = [record for record in group if record.path.exists()]
        pruned_file_count += len(group) - len(existing_records)
        if existing_records:
            pruned_groups.append(existing_records)
            signature = group_signature(existing_records)
            if signature in st.session_state.video_completed_groups:
                pruned_completed_groups.add(signature)

    if pruned_file_count > 0 or len(pruned_groups) != len(groups):
        st.session_state.video_groups = pruned_groups
        st.session_state.video_completed_groups = pruned_completed_groups
        groups = pruned_groups
        st.info(f"Tasinmis/silinmis {pruned_file_count} video sonuc listesinden temizlendi.")

if groups:
    st.subheader("Bulunan Video Gruplari")

    if st.button("Kurala gore tum gruplari karantinaya tasi", type="secondary"):
        source_root = Path(st.session_state.video_source_root)
        quarantine_root = Path(st.session_state.video_quarantine_root)
        quarantine_root.mkdir(parents=True, exist_ok=True)

        all_moved: List[tuple[Path, Path]] = []
        updated_groups: List[List[VideoRecord]] = []
        completed_set = set(st.session_state.video_completed_groups)

        for existing_group in st.session_state.video_groups:
            filtered_existing = [record for record in existing_group if record.path.exists()]
            if not filtered_existing:
                continue

            if len(filtered_existing) == 1:
                updated_groups.append(filtered_existing)
                continue

            keep_path = choose_keep_video_path([record.path for record in filtered_existing])
            moved = move_non_kept_video_paths(
                [record.path for record in filtered_existing],
                keep_path,
                source_root,
                quarantine_root,
            )
            all_moved.extend(moved)

            remaining = [record for record in filtered_existing if record.path.exists() and record.path == keep_path]
            if remaining:
                updated_groups.append(remaining)
                completed_set.add(group_signature(remaining))

        st.session_state.video_groups = updated_groups
        st.session_state.video_completed_groups = completed_set
        st.session_state.video_last_move_report = [f"{src} -> {dst}" for src, dst in all_moved]
        update_cache_for_moves(source_root, all_moved, use_db_cache, db_dsn)

        if all_moved:
            st.session_state.video_bulk_move_notice = f"Toplu tasima tamamlandi. {len(all_moved)} video karantinaya tasindi."
        else:
            st.session_state.video_bulk_move_notice = "Toplu tasima tamamlandi. Otomatik tasinacak uygun grup bulunamadi."
        st.rerun()

    for group_index, group in enumerate(groups):
        signature = group_signature(group)
        is_completed = signature in st.session_state.video_completed_groups
        if close_completed_groups and is_completed:
            continue

        st.markdown(f"### Grup {group_index + 1} ({len(group)} video)")
        if is_completed:
            st.caption("Bu grup tamamlandi.")

        cols = st.columns(min(2, len(group)))
        option_indexes = list(range(len(group)))

        def format_option(idx: int) -> str:
            record = group[idx]
            return f"{record.path.name} ({format_bytes(record.file_size)})"

        for i, record in enumerate(group):
            with cols[i % len(cols)]:
                st.video(str(record.path))
                st.caption(str(record.path))
                st.caption(f"Ornek kare: {record.sampled_frames}")

        if len(group) > 1 and not is_completed:
            suggested_keep = choose_keep_video_path([record.path for record in group])
            default_keep_index = next((idx for idx, record in enumerate(group) if record.path == suggested_keep), 0)

            st.caption("Onerilen: en buyuk dosya; esitlikte adinda '#' olmayan dosya.")
            keep_index = st.radio(
                "Hangisi kalsin?",
                options=option_indexes,
                format_func=format_option,
                key=f"video_keep_{group_index}",
                horizontal=False,
                index=default_keep_index,
            )

            keep_record = group[keep_index]

            if st.button("Secilmeyenleri karantinaya tasi", key=f"video_move_{group_index}"):
                source_root = Path(st.session_state.video_source_root)
                quarantine_root = Path(st.session_state.video_quarantine_root)
                quarantine_root.mkdir(parents=True, exist_ok=True)

                moved = move_non_kept_video_paths(
                    [record.path for record in group],
                    keep_record.path,
                    source_root,
                    quarantine_root,
                )

                moved_sources = {src for src, _ in moved}
                completed_set = set(st.session_state.video_completed_groups)

                refreshed_groups: List[List[VideoRecord]] = []
                for existing_group in st.session_state.video_groups:
                    filtered_group = [
                        record
                        for record in existing_group
                        if record.path.exists() and record.path not in moved_sources
                    ]
                    if filtered_group:
                        refreshed_groups.append(filtered_group)

                completed_set.add(group_signature([keep_record]))
                st.session_state.video_completed_groups = completed_set

                st.session_state.video_groups = refreshed_groups
                st.session_state.video_last_move_report = [f"{src} -> {dst}" for src, dst in moved]
                update_cache_for_moves(source_root, moved, use_db_cache, db_dsn)
                st.rerun()
else:
    st.info("Henuz video grubu yok. Once Videolari Tara butonuna basin.")
