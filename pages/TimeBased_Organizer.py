from __future__ import annotations

from pathlib import Path

import streamlit as st

from config_store import load_app_config
from db_cache import PostgresScanCache
from time_based_organizer import apply_move_plan, build_move_plan_with_progress

st.set_page_config(page_title="TimeBased Organizer", page_icon="🗂️", layout="wide")

st.title("TimeBased Organizer")
st.caption("Resimleri tarih kaynagina gore TimeBased/<kaynak>/<YYYYMM> klasorlerine tasir.")

source_input = st.text_input("Kaynak klasor", value=str(Path.home() / "Pictures"))
timebased_input = st.text_input("TimeBased klasoru", value=str(Path.home() / "Pictures" / "TimeBased"))
config = load_app_config()
update_db_paths = st.checkbox("Tasima sonrasi DB path'lerini guncelle", value=True)
db_dsn = st.text_input("PostgreSQL DSN (opsiyonel)", value=config.postgres_dsn, disabled=not update_db_paths)

preview_limit = st.slider("Onizleme limiti", min_value=20, max_value=500, value=100)
show_only_preview = st.checkbox("Sadece onizleme (tasima yapma)", value=True)

if "tb_plan" not in st.session_state:
    st.session_state.tb_plan = []

if st.button("Plan Olustur", type="primary"):
    source_root = Path(source_input).expanduser().resolve()
    time_based_root = Path(timebased_input).expanduser().resolve()

    if not source_root.exists() or not source_root.is_dir():
        st.error("Kaynak klasor gecersiz.")
    else:
        progress = st.progress(0.0, text="Tarih bilgileri okunuyor...")
        status_box = st.empty()

        def on_plan_progress(index: int, total: int, file_path: Path) -> None:
            if total <= 0:
                progress.progress(0.0, text="Tarih bilgileri okunuyor...")
                return
            progress.progress(index / total, text=f"Plan olusturuluyor... {index}/{total}")
            status_box.info(f"{index}/{total} | {file_path.name}")

        plan = build_move_plan_with_progress(source_root, time_based_root, on_progress=on_plan_progress)
        progress.progress(1.0, text="Plan olusturma tamamlandi.")
        st.session_state.tb_plan = plan

        st.success(f"Plan hazirlandi. {len(plan)} dosya TimeBased altina tasinabilir.")

plan = st.session_state.tb_plan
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
                    st.warning(f"Dosyalar tasindi ama DB guncellemesi basarisiz oldu: {exc}")

            if update_db_paths and db_dsn.strip():
                st.success(f"Tasima tamamlandi. {len(moved)} dosya tasindi, {db_updated_count} DB kaydi guncellendi.")
            else:
                st.success(f"Tasima tamamlandi. {len(moved)} dosya tasindi.")
            if failed_counter[0]:
                st.warning(f"{failed_counter[0]} dosya tasinamadi. Son durum satirinda hata nedeni gorunur.")
            st.session_state.tb_plan = []
    else:
        st.info("Sadece onizleme modu acik. Tasima yapmak icin kutuyu kapatin.")
else:
    st.info("Henuz plan yok. Once Plan Olustur butonuna basin.")
