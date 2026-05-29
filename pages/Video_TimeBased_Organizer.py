from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import List

import streamlit as st

from config_store import load_app_config
from db_cache import PostgresScanCache
from video_duplicate_finder import compute_exact_hash
from video_time_based_organizer import apply_move_plan, build_move_plan_with_progress

st.set_page_config(page_title="Video TimeBased Organizer", page_icon="🎞️", layout="wide")

st.title("Video TimeBased Organizer")
st.caption("Videolari tarih kaynagina gore TimeBasedVideo/<kaynak>/<YYYYMM> klasorlerine tasir.")


def sync_timebased_videos_in_db(
    source_root: Path,
    time_based_root: Path,
    db_dsn_value: str,
) -> tuple[int, int, int, List[tuple[Path, Path]]]:
    cache = PostgresScanCache(db_dsn_value)
    stale_entries = cache.list_active_entries(source_root)

    missing_entries = []
    for entry in stale_entries:
        source_path = Path(entry.file_path)
        if not source_path.exists():
            missing_entries.append(entry)

    if not missing_entries:
        return 0, 0, 0, []

    hash_to_paths: dict[str, List[Path]] = defaultdict(list)
    name_to_paths: dict[str, List[Path]] = defaultdict(list)

    for candidate in time_based_root.rglob("*"):
        if not candidate.is_file():
            continue
        name_to_paths[candidate.name].append(candidate)
        try:
            candidate_hash = compute_exact_hash(candidate)
        except (OSError, ValueError):
            continue
        hash_to_paths[candidate_hash].append(candidate)

    recovered_moves: List[tuple[Path, Path]] = []
    for entry in missing_entries:
        source_path = Path(entry.file_path)
        selected_candidate: Path | None = None

        if entry.exact_hash:
            hashed_candidates = hash_to_paths.get(entry.exact_hash, [])
            if len(hashed_candidates) == 1:
                selected_candidate = hashed_candidates[0]
            elif len(hashed_candidates) > 1:
                same_name = [path for path in hashed_candidates if path.name == source_path.name]
                if len(same_name) == 1:
                    selected_candidate = same_name[0]

        if selected_candidate is None:
            name_candidates = name_to_paths.get(source_path.name, [])
            if len(name_candidates) == 1:
                selected_candidate = name_candidates[0]

        if selected_candidate is None:
            continue

        recovered_moves.append((source_path, selected_candidate))

    updated_count = cache.remap_paths(source_root, recovered_moves, status="ok")
    return updated_count, len(recovered_moves), len(missing_entries), recovered_moves

source_input = st.text_input("Kaynak video klasoru", value=str(Path.home() / "Movies"))
timebased_input = st.text_input("TimeBasedVideo klasoru", value=str(Path.home() / "Movies" / "TimeBasedVideo"))
config = load_app_config()
update_db_paths = st.checkbox("Tasima sonrasi DB path'lerini guncelle", value=True)
db_dsn = st.text_input("PostgreSQL DSN (opsiyonel)", value=config.postgres_dsn, disabled=not update_db_paths)

preview_limit = st.slider("Onizleme limiti", min_value=20, max_value=500, value=100)
show_only_preview = st.checkbox("Sadece onizleme (tasima yapma)", value=True)

if "video_tb_plan" not in st.session_state:
    st.session_state.video_tb_plan = []
if "video_tb_sync_report" not in st.session_state:
    st.session_state.video_tb_sync_report = []

with st.expander("TimeBasedVideo ile DB'yi senkronize et", expanded=False):
    st.caption("DB kapaliyken tasinan videolar icin eski path -> yeni path eslesmesini sonradan bulup gunceller.")
    if st.button("DB senkronizasyonu yap"):
        source_root = Path(source_input).expanduser().resolve()
        time_based_root = Path(timebased_input).expanduser().resolve()

        if not source_root.exists() or not source_root.is_dir():
            st.error("Kaynak video klasoru gecersiz.")
        elif not time_based_root.exists() or not time_based_root.is_dir():
            st.error("TimeBasedVideo klasoru gecersiz.")
        elif not db_dsn.strip():
            st.error("DB senkronizasyonu icin PostgreSQL DSN gerekli.")
        else:
            with st.spinner("DB senkronizasyonu yapiliyor..."):
                updated_count, matched_count, missing_count, recovered_moves = sync_timebased_videos_in_db(
                    source_root,
                    time_based_root,
                    db_dsn,
                )

            st.session_state.video_tb_sync_report = [f"{src} -> {dst}" for src, dst in recovered_moves]

            if missing_count == 0:
                st.info("Kaynakta eksik aktif kayit bulunamadi; senkronize edilecek kayit yok.")
            elif matched_count == 0:
                st.warning("Eksik kayitlar bulundu ama eslesen hedef path bulunamadi.")
            else:
                st.success(
                    f"Senkronizasyon tamamlandi. {missing_count} eksik kayittan {matched_count} eslesti, {updated_count} DB kaydi guncellendi."
                )

if st.session_state.video_tb_sync_report:
    with st.expander("Son DB senkronizasyonunda eslesen kayitlar"):
        for item in st.session_state.video_tb_sync_report:
            st.text(item)

if st.button("Plan Olustur", type="primary"):
    source_root = Path(source_input).expanduser().resolve()
    time_based_root = Path(timebased_input).expanduser().resolve()

    if not source_root.exists() or not source_root.is_dir():
        st.error("Kaynak klasor gecersiz.")
    else:
        progress = st.progress(0.0, text="Video tarih bilgileri okunuyor...")
        status_box = st.empty()

        def on_plan_progress(index: int, total: int, file_path: Path) -> None:
            if total <= 0:
                progress.progress(0.0, text="Video tarih bilgileri okunuyor...")
                return
            progress.progress(index / total, text=f"Plan olusturuluyor... {index}/{total}")
            status_box.info(f"{index}/{total} | {file_path.name}")

        plan = build_move_plan_with_progress(source_root, time_based_root, on_progress=on_plan_progress)
        progress.progress(1.0, text="Plan olusturma tamamlandi.")
        st.session_state.video_tb_plan = plan

        st.success(f"Plan hazirlandi. {len(plan)} video TimeBasedVideo altina tasinabilir.")

plan = st.session_state.video_tb_plan
if plan:
    st.subheader("Plan Onizleme")
    rows = [
        {
            "Kaynak": str(item.src),
            "Hedef": str(item.dst),
            "YYYYMM": item.detected_at.strftime("%Y%m"),
            "Tarih Kaynagi": item.source,
        }
        for item in plan[:preview_limit]
    ]
    st.dataframe(rows, use_container_width=True, hide_index=True)

    if len(plan) > preview_limit:
        st.info(f"Ilk {preview_limit} kayit gosteriliyor. Toplam: {len(plan)}")

    if not show_only_preview:
        if st.button("Plani Uygula (Tasima)", type="secondary"):
            total_count = len(plan)
            progress = st.progress(0.0, text=f"Tasima basliyor... 0/{total_count}")
            status_box = st.empty()
            failed_counter = [0]

            def on_progress(index: int, total: int, item, moved_current: bool, error_message: str | None) -> None:
                state = "tasindi" if moved_current else f"atlandi ({error_message or 'tasima hatasi'})"
                if not moved_current:
                    failed_counter[0] += 1
                progress.progress(index / total, text=f"Tasiniyor... {index}/{total}")
                status_box.info(f"{index}/{total} | {item.src.name} | {state}")

            moved = apply_move_plan(plan, on_progress=on_progress)
            progress.progress(1.0, text=f"Tamamlandi. {total_count}/{total_count}")

            db_updated_count = 0
            if update_db_paths and db_dsn.strip() and moved:
                try:
                    cache = PostgresScanCache(db_dsn)
                    source_root = Path(source_input).expanduser().resolve()
                    db_updated_count = cache.remap_paths(source_root, moved, status="ok")
                except Exception as exc:
                    st.warning(f"Videolar tasindi ama DB guncellemesi basarisiz oldu: {exc}")

            if update_db_paths and db_dsn.strip():
                st.success(
                    f"Tasima tamamlandi. {len(moved)} video tasindi, {db_updated_count} DB kaydi guncellendi."
                )
            else:
                st.success(f"Tasima tamamlandi. {len(moved)} video tasindi.")

            if failed_counter[0]:
                st.warning(f"{failed_counter[0]} video tasinamadi. Son durum satirinda hata nedeni gorunur.")

            st.session_state.video_tb_plan = []
    else:
        st.info("Sadece onizleme modu acik. Tasima yapmak icin kutuyu kapatin.")
else:
    st.info("Henuz plan yok. Once Plan Olustur butonuna basin.")
