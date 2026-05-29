from __future__ import annotations

from io import BytesIO
from hashlib import sha256
from pathlib import Path
import time
from typing import List

import imagehash
from PIL import Image
import streamlit as st

from config_store import AppConfig, CONFIG_PATH, load_app_config, save_app_config
from db_cache import PostgresScanCache
from duplicate_finder import (
    ImageRecord,
    ScanWorker,
    compute_exact_hash,
    compute_phash,
    find_exact_duplicate_groups,
    find_similar_groups,
    hamming_distance,
    move_non_kept_files,
    unique_records_from_groups,
)

st.set_page_config(page_title="Foto Tekrar Bulucu", page_icon="🖼️", layout="wide")

st.title("Foto Tekrar Bulucu")
st.caption("Aynı veya çok benzer fotoğrafları bulur, seçtiğiniz dosyayı bırakıp diğerlerini karantinaya taşır.")


def render_quarter_image(image: str | bytes, caption: str) -> None:
    image_col, _ = st.columns([1, 3])
    with image_col:
        st.image(image, caption=caption, use_container_width=True)


def render_image_grid(items: List[tuple[str | bytes, str]], columns: int = 4) -> None:
    if not items:
        return

    cols = st.columns(columns)
    for index, (image, caption) in enumerate(items):
        with cols[index % columns]:
            st.image(image, caption=caption, use_container_width=True)


def format_bytes(size_bytes: int) -> str:
    size = float(size_bytes)
    units = ["B", "KB", "MB", "GB", "TB"]
    for unit in units:
        if size < 1024.0 or unit == units[-1]:
            return f"{size:.1f} {unit}"
        size /= 1024.0


def group_signature(group: List[ImageRecord]) -> str:
    return "|".join(sorted(str(record.path) for record in group))


def choose_keep_record(group: List[ImageRecord]) -> ImageRecord:
    heic_suffixes = {".heic", ".heif"}
    heic_candidates = [record for record in group if record.path.suffix.lower() in heic_suffixes]
    if heic_candidates:
        return sorted(heic_candidates, key=lambda record: record.path.name.lower())[0]

    max_size = max(record.file_size for record in group)
    size_candidates = [record for record in group if record.file_size == max_size]

    no_hash_candidates = [record for record in size_candidates if "#" not in record.path.name]
    preferred_pool = no_hash_candidates if no_hash_candidates else size_candidates

    return sorted(preferred_pool, key=lambda record: record.path.name.lower())[0]


def sync_moved_files_in_db(source_root: Path, quarantine_root: Path, db_dsn_value: str) -> tuple[int, int]:
    cache = PostgresScanCache(db_dsn_value)
    stale_entries = cache.list_active_entries(source_root)
    recovered_moves: List[tuple[Path, Path]] = []

    for entry in stale_entries:
        original_path = Path(entry.file_path)
        if original_path.exists():
            continue

        try:
            relative_path = original_path.relative_to(source_root)
        except ValueError:
            relative_path = Path(original_path.name)

        candidates = [
            candidate
            for candidate in quarantine_root.glob(f"*/{relative_path.as_posix()}")
            if candidate.is_file()
        ]

        if not candidates:
            continue

        selected_candidate: Path | None = None
        if len(candidates) == 1:
            selected_candidate = candidates[0]
        elif entry.exact_hash:
            matching_candidates: List[Path] = []
            for candidate in candidates:
                try:
                    if compute_exact_hash(candidate) == entry.exact_hash:
                        matching_candidates.append(candidate)
                except (OSError, ValueError):
                    continue
            if len(matching_candidates) == 1:
                selected_candidate = matching_candidates[0]
            elif matching_candidates:
                selected_candidate = max(matching_candidates, key=lambda path: path.stat().st_mtime_ns)
        
        if selected_candidate is None:
            selected_candidate = max(candidates, key=lambda path: path.stat().st_mtime_ns)

        recovered_moves.append((original_path, selected_candidate))

    updated_count = cache.mark_paths_quarantined(source_root, recovered_moves)
    return updated_count, len(recovered_moves)


def update_cache_for_moves(source_root: Path, moved: List[tuple[Path, Path]], enabled: bool, dsn_value: str) -> int:
    if not enabled or not dsn_value or not moved:
        return 0
    cache = PostgresScanCache(dsn_value)
    return cache.mark_paths_quarantined(source_root, moved)

if "config_loaded" not in st.session_state:
    loaded_config = load_app_config()
    st.session_state.source_input = loaded_config.source_dir
    st.session_state.quarantine_input = loaded_config.quarantine_dir
    st.session_state.db_dsn = loaded_config.postgres_dsn
    st.session_state.config_loaded = True

source_input = st.text_input("Fotoğraf klasörü", key="source_input")
quarantine_input = st.text_input("Karantina klasörü", key="quarantine_input")
threshold = st.slider("Benzerlik eşiği (düşük = daha sıkı)", min_value=0, max_value=16, value=6)
include_exact = st.checkbox("Birebir aynı dosyaları dahil et", value=True)
include_similar = st.checkbox("Benzer fotoğrafları dahil et", value=True)
performance_mode = st.checkbox("Performans modu (büyük arşivler için)", value=True)
worker_count = st.slider(
    "Paralel tarama işçisi",
    min_value=1,
    max_value=16,
    value=8,
    disabled=not performance_mode,
)
use_db_cache = st.checkbox("PostgreSQL cache kullan (yarım kalan taramayı sürdür)", value=False)
close_completed_groups = st.checkbox("Tamamlanan grupları kapat", value=True)
db_dsn = st.text_input(
    "PostgreSQL DSN",
    key="db_dsn",
    disabled=not use_db_cache,
)

config_cols = st.columns(3)
with config_cols[0]:
    if st.button("Ayarları Kaydet"):
        save_app_config(
            AppConfig(
                source_dir=source_input,
                quarantine_dir=quarantine_input,
                postgres_dsn=db_dsn,
            )
        )
        st.success(f"Ayarlar kaydedildi: {CONFIG_PATH}")
with config_cols[1]:
    if st.button("Ayarları Yükle"):
        loaded_config = load_app_config()
        st.session_state.source_input = loaded_config.source_dir
        st.session_state.quarantine_input = loaded_config.quarantine_dir
        st.session_state.db_dsn = loaded_config.postgres_dsn
        st.success("Ayarlar yuklendi.")
        st.rerun()
with config_cols[2]:
    st.caption(f"Konfig: {CONFIG_PATH} (acilista otomatik yuklenir)")

if use_db_cache:
    with st.expander("scan_cache klasör özeti", expanded=False):
        summary_source = Path(source_input).expanduser().resolve()
        summary_quarantine = Path(quarantine_input).expanduser().resolve()
        try:
            cache_for_summary = PostgresScanCache(db_dsn)
            cache_for_summary.ensure_schema()

            folder_summary = cache_for_summary.get_folder_summary(summary_source)
            recent_summaries = cache_for_summary.list_recent_folder_summaries(limit=20)

            col1, col2, col3, col4 = st.columns(4)
            with col1:
                st.metric("Toplam kayıt", folder_summary.total_files)
            with col2:
                st.metric("Başarılı", folder_summary.ok_files)
            with col3:
                st.metric("Atlanan", folder_summary.skipped_files)
            with col4:
                st.metric("Tahmini tekrar adayı", folder_summary.duplicate_candidates)

            st.caption(
                f"Seçili klasör boyutu: {format_bytes(folder_summary.total_size_bytes)} | Son tarama: {folder_summary.last_scanned_at or '-'}"
            )

            table_rows = [
                {
                    "Klasör": item.folder_root,
                    "Toplam": item.total_files,
                    "Başarılı": item.ok_files,
                    "Atlanan": item.skipped_files,
                    "Tekrar adayı": item.duplicate_candidates,
                    "Boyut": format_bytes(item.total_size_bytes),
                    "Son tarama": item.last_scanned_at,
                }
                for item in recent_summaries
            ]

            if table_rows:
                st.dataframe(table_rows, use_container_width=True, hide_index=True)
            else:
                st.info("scan_cache tablosunda henüz kayıt yok.")

            if st.button("Karantina ile DB'yi senkronize et"):
                updated_count, matched_count = sync_moved_files_in_db(summary_source, summary_quarantine, db_dsn)
                if matched_count:
                    st.success(f"DB senkronizasyonu tamamlandı. {updated_count} kayıt karantina path'i ile güncellendi.")
                else:
                    st.info("Senkronize edilecek eski karantina kaydı bulunamadı.")
        except Exception as exc:
            st.error(f"scan_cache özeti okunamadı: {exc}")

with st.expander("Karantinadaki dosyadan kalan kopyayı bul", expanded=False):
    uploaded_quarantine_file = st.file_uploader(
        "Karantinadaki dosyayı seçin",
        type=["jpg", "jpeg", "png", "webp", "bmp", "tif", "tiff", "heic", "heif"],
    )
    if uploaded_quarantine_file is not None:
        st.caption(f"Seçilen dosya: {uploaded_quarantine_file.name}")
        render_quarter_image(uploaded_quarantine_file.getvalue(), "Karantinadaki seçili görsel")

    lookup_path = st.text_input("Dosya yolu ile bul (opsiyonel)")
    if lookup_path.strip():
        path_preview = Path(lookup_path).expanduser().resolve()
        if path_preview.exists() and path_preview.is_file():
            try:
                render_quarter_image(str(path_preview), f"Path ile seçili görsel: {path_preview.name}")
            except Exception:
                st.warning("Path ile seçilen dosya görsel olarak okunamadı.")

    if st.button("Kalan kopyayı bul"):
        source_root_for_lookup = Path(source_input).expanduser().resolve()
        quarantine_root_for_lookup = Path(quarantine_input).expanduser().resolve()
        target_hash = ""
        target_phash_int: int | None = None
        target_path: Path | None = None

        if uploaded_quarantine_file is not None:
            file_bytes = uploaded_quarantine_file.getvalue()
            target_hash = sha256(file_bytes).hexdigest()
            with Image.open(BytesIO(file_bytes)) as image:
                image = image.convert("RGB")
                target_phash_int = int(str(imagehash.phash(image, hash_size=16)), 16)
        elif lookup_path.strip():
            target_path = Path(lookup_path).expanduser().resolve()
            if not target_path.exists() or not target_path.is_file():
                st.error("Karantina dosya yolu geçersiz.")
                st.stop()
            target_hash = compute_exact_hash(target_path)
            target_phash_int = int(str(compute_phash(target_path, hash_size=16)), 16)
        else:
            st.error("Lütfen dosya seçin veya dosya yolu girin.")
            st.stop()

        try:
            matches: List[Path] = []

            if not use_db_cache or not db_dsn:
                st.warning("Bu arama sadece DB cache ile çalışır. PostgreSQL cache seçeneğini açın.")
                st.stop()

            cache_lookup = PostgresScanCache(db_dsn)
            candidate_set: set[Path] = set()

            if include_exact:
                exact_candidates = cache_lookup.find_paths_by_exact_hash(source_root_for_lookup, target_hash)
                for candidate in exact_candidates:
                    candidate_set.add(Path(candidate))

            if include_similar and target_phash_int is not None:
                phash_candidates = cache_lookup.list_ok_paths_with_phash(source_root_for_lookup)
                for candidate_path_str, candidate_phash_hex in phash_candidates:
                    try:
                        candidate_phash_int = int(candidate_phash_hex, 16)
                    except ValueError:
                        continue
                    if hamming_distance(target_phash_int, candidate_phash_int) <= threshold:
                        candidate_set.add(Path(candidate_path_str))

            for candidate_path in candidate_set:
                if not candidate_path.exists() or (target_path is not None and candidate_path == target_path):
                    continue
                try:
                    candidate_path.relative_to(quarantine_root_for_lookup)
                    continue
                except ValueError:
                    matches.append(candidate_path)

            if matches:
                unique_kept_matches = sorted(set(matches))
                st.success(f"{len(unique_kept_matches)} adet kalan aday bulundu.")
                kept_grid_items: List[tuple[str | bytes, str]] = []
                for match in unique_kept_matches:
                    try:
                        kept_grid_items.append((str(match), str(match)))
                    except Exception:
                        st.warning(f"Görsel okunamadı: {match}")
                render_image_grid(kept_grid_items, columns=4)

                quarantined_related: set[Path] = set()

                quarantined_phash_pairs: List[tuple[Path, int]] = []
                if include_similar:
                    raw_quarantined_phash = cache_lookup.list_quarantined_paths_with_phash(source_root_for_lookup)
                    for q_path_str, q_phash_hex in raw_quarantined_phash:
                        try:
                            quarantined_phash_pairs.append((Path(q_path_str), int(q_phash_hex, 16)))
                        except ValueError:
                            continue

                for kept_path in unique_kept_matches:
                    if include_exact:
                        try:
                            kept_hash = compute_exact_hash(kept_path)
                            q_exact = cache_lookup.find_quarantined_paths_by_exact_hash(source_root_for_lookup, kept_hash)
                            for q_path_str in q_exact:
                                quarantined_related.add(Path(q_path_str))
                        except (OSError, ValueError):
                            pass

                    if include_similar:
                        try:
                            kept_phash_int = int(str(compute_phash(kept_path, hash_size=16)), 16)
                        except (OSError, ValueError):
                            kept_phash_int = None

                        if kept_phash_int is not None:
                            for q_path, q_phash_int in quarantined_phash_pairs:
                                if hamming_distance(kept_phash_int, q_phash_int) <= threshold:
                                    quarantined_related.add(q_path)

                filtered_quarantined = []
                for q_path in sorted(quarantined_related):
                    if not q_path.exists():
                        continue
                    if target_path is not None and q_path == target_path:
                        continue
                    try:
                        q_path.relative_to(quarantine_root_for_lookup)
                        filtered_quarantined.append(q_path)
                    except ValueError:
                        continue

                if filtered_quarantined:
                    st.info(f"Bu kalan adaylara bağlı {len(filtered_quarantined)} adet karantina benzeri bulundu.")
                    quarantine_grid_items: List[tuple[str | bytes, str]] = []
                    for q_match in filtered_quarantined:
                        try:
                            quarantine_grid_items.append((str(q_match), str(q_match)))
                        except Exception:
                            st.warning(f"Karantina görseli okunamadı: {q_match}")
                    render_image_grid(quarantine_grid_items, columns=4)
            else:
                st.warning("DB'de aktif ayarlara gore aday bulunamadı. Disk taraması yapılmadı.")
        except (OSError, ValueError) as exc:
            st.error(f"Arama sırasında hata oluştu: {exc}")

with st.expander("Kalan dosyadan karantinadaki silinenleri bul", expanded=False):
    uploaded_kept_file = st.file_uploader(
        "Kalan dosyayı seçin",
        type=["jpg", "jpeg", "png", "webp", "bmp", "tif", "tiff", "heic", "heif"],
        key="kept_file_uploader",
    )
    if uploaded_kept_file is not None:
        st.caption(f"Seçilen kalan dosya: {uploaded_kept_file.name}")
        render_quarter_image(uploaded_kept_file.getvalue(), "Kalan seçili görsel")

    kept_lookup_path = st.text_input("Kalan dosya yolu ile bul (opsiyonel)", key="kept_lookup_path")
    if kept_lookup_path.strip():
        kept_path_preview = Path(kept_lookup_path).expanduser().resolve()
        if kept_path_preview.exists() and kept_path_preview.is_file():
            try:
                render_quarter_image(str(kept_path_preview), f"Path ile seçili kalan görsel: {kept_path_preview.name}")
            except Exception:
                st.warning("Path ile seçilen kalan dosya görsel olarak okunamadı.")

    if st.button("Karantinadaki silinenleri bul", key="find_quarantined_from_kept"):
        source_root_for_lookup = Path(source_input).expanduser().resolve()
        quarantine_root_for_lookup = Path(quarantine_input).expanduser().resolve()
        target_hash = ""
        target_phash_int: int | None = None
        target_path: Path | None = None

        if uploaded_kept_file is not None:
            file_bytes = uploaded_kept_file.getvalue()
            target_hash = sha256(file_bytes).hexdigest()
            with Image.open(BytesIO(file_bytes)) as image:
                image = image.convert("RGB")
                target_phash_int = int(str(imagehash.phash(image, hash_size=16)), 16)
        elif kept_lookup_path.strip():
            target_path = Path(kept_lookup_path).expanduser().resolve()
            if not target_path.exists() or not target_path.is_file():
                st.error("Kalan dosya yolu geçersiz.")
                st.stop()
            target_hash = compute_exact_hash(target_path)
            target_phash_int = int(str(compute_phash(target_path, hash_size=16)), 16)
        else:
            st.error("Lütfen kalan dosyayı seçin veya dosya yolu girin.")
            st.stop()

        try:
            matches: List[Path] = []

            if not use_db_cache or not db_dsn:
                st.warning("Bu arama sadece DB cache ile çalışır. PostgreSQL cache seçeneğini açın.")
                st.stop()

            try:
                cache_lookup = PostgresScanCache(db_dsn)
                candidate_set: set[Path] = set()

                if include_exact:
                    exact_candidates = cache_lookup.find_quarantined_paths_by_exact_hash(source_root_for_lookup, target_hash)
                    for candidate in exact_candidates:
                        candidate_set.add(Path(candidate))

                if include_similar and target_phash_int is not None:
                    phash_candidates = cache_lookup.list_quarantined_paths_with_phash(source_root_for_lookup)
                    for candidate_path_str, candidate_phash_hex in phash_candidates:
                        try:
                            candidate_phash_int = int(candidate_phash_hex, 16)
                        except ValueError:
                            continue
                        if hamming_distance(target_phash_int, candidate_phash_int) <= threshold:
                            candidate_set.add(Path(candidate_path_str))

                for candidate_path in candidate_set:
                    if not candidate_path.exists() or (target_path is not None and candidate_path == target_path):
                        continue
                    try:
                        candidate_path.relative_to(quarantine_root_for_lookup)
                        matches.append(candidate_path)
                    except ValueError:
                        continue
            except Exception:
                pass

            if matches:
                st.success(f"{len(matches)} adet karantina adayı bulundu.")
                reverse_grid_items: List[tuple[str | bytes, str]] = []
                for match in sorted(set(matches)):
                    try:
                        reverse_grid_items.append((str(match), str(match)))
                    except Exception:
                        st.warning(f"Görsel okunamadı: {match}")
                render_image_grid(reverse_grid_items, columns=4)
            else:
                st.warning("DB'de aktif ayarlara göre karantinada aday bulunamadı. Disk taraması yapılmadı.")
        except (OSError, ValueError) as exc:
            st.error(f"Arama sırasında hata oluştu: {exc}")

if "groups" not in st.session_state:
    st.session_state.groups = []
if "source_root" not in st.session_state:
    st.session_state.source_root = ""
if "quarantine_root" not in st.session_state:
    st.session_state.quarantine_root = ""
if "scan_worker" not in st.session_state:
    st.session_state.scan_worker = None
if "scan_processed" not in st.session_state:
    st.session_state.scan_processed = False
if "last_move_report" not in st.session_state:
    st.session_state.last_move_report = []
if "completed_groups" not in st.session_state:
    st.session_state.completed_groups = set()
if "bulk_move_notice" not in st.session_state:
    st.session_state.bulk_move_notice = ""

if st.button("Taramayı Başlat", type="primary"):
    save_app_config(
        AppConfig(
            source_dir=source_input,
            quarantine_dir=quarantine_input,
            postgres_dsn=db_dsn,
        )
    )

    source_root = Path(source_input).expanduser().resolve()
    quarantine_root = Path(quarantine_input).expanduser().resolve()

    if not source_root.exists() or not source_root.is_dir():
        st.error("Fotoğraf klasörü geçersiz.")
    else:
        existing_worker = st.session_state.scan_worker
        if existing_worker is not None:
            existing_snapshot = existing_worker.snapshot()
            if existing_snapshot["status"] in {"running", "paused"}:
                st.warning("Aktif bir tarama var. Önce durdurun veya tamamlanmasını bekleyin.")
            else:
                cache = PostgresScanCache(db_dsn) if use_db_cache else None
                worker = ScanWorker(
                    source_root,
                    cache=cache,
                    performance_mode=performance_mode,
                    max_workers=worker_count,
                    excluded_paths=[quarantine_root],
                )
                worker.start()
                st.session_state.scan_worker = worker
                st.session_state.scan_processed = False
                st.session_state.groups = []
                st.session_state.completed_groups = set()
                st.session_state.source_root = str(source_root)
                st.session_state.quarantine_root = str(quarantine_root)
        else:
            cache = PostgresScanCache(db_dsn) if use_db_cache else None
            worker = ScanWorker(
                source_root,
                cache=cache,
                performance_mode=performance_mode,
                max_workers=worker_count,
                excluded_paths=[quarantine_root],
            )
            worker.start()
            st.session_state.scan_worker = worker
            st.session_state.scan_processed = False
            st.session_state.groups = []
            st.session_state.completed_groups = set()
            st.session_state.source_root = str(source_root)
            st.session_state.quarantine_root = str(quarantine_root)

worker = st.session_state.scan_worker
if worker is not None:
    snapshot = worker.snapshot()
    total = int(snapshot["total"])
    current = int(snapshot["current"])
    skipped_count = int(snapshot["skipped_count"])
    cache_hit_count = int(snapshot["cache_hit_count"])
    status = str(snapshot["status"])
    current_action = str(snapshot["current_action"])
    current_path = str(snapshot["current_path"])

    if total == 0 and status in {"running", "paused"}:
        st.info("Desteklenen fotoğraflar listeleniyor...")
    elif total == 0 and status == "completed":
        st.warning("Taranacak desteklenen fotoğraf bulunamadı.")
    else:
        percent = int((current / total) * 100)
        st.progress(percent)
        action_labels = {
            "prepare": "hazırlanıyor",
            "hash": "hash hesaplanıyor",
            "ok": "işlendi",
            "skipped": "atlandı",
            "cache_hit": "önbellekten okundu",
            "done": "tamamlandı",
            "stopped": "durduruldu",
            "error": "hata",
        }
        st.info(
            f"{current}/{total} tarandı | Durum: {status} | İşlem: {action_labels.get(current_action, current_action)} | Atlanan: {skipped_count} | Cache hit: {cache_hit_count} | Dosya: {Path(current_path).name if current_path else '-'}"
        )

    control_cols = st.columns(3)
    with control_cols[0]:
        if st.button("Duraklat", disabled=status != "running"):
            worker.pause()
            st.rerun()
    with control_cols[1]:
        if st.button("Devam Et", disabled=status != "paused"):
            worker.resume()
            st.rerun()
    with control_cols[2]:
        if st.button("Taramayı Durdur", disabled=status not in {"running", "paused"}):
            worker.stop()
            st.rerun()

    if status == "completed" and not st.session_state.scan_processed:
        records = snapshot["records"]
        skipped = snapshot["skipped"]

        exact_groups: List[List[ImageRecord]] = []
        similar_groups: List[List[ImageRecord]] = []

        if include_exact:
            exact_groups = find_exact_duplicate_groups(records)

        if include_similar:
            similar_candidates = records
            if include_exact:
                exact_records = unique_records_from_groups(exact_groups)
                exact_set = {record.path for record in exact_records}
                similar_candidates = [r for r in records if r.path not in exact_set]
            similar_groups = find_similar_groups(similar_candidates, threshold=threshold)

        groups = exact_groups + similar_groups
        groups.sort(key=len, reverse=True)

        st.session_state.groups = groups
        st.session_state.completed_groups = set()
        st.session_state.scan_processed = True

        st.success(
            f"Tarama tamamlandı. {len(records)} dosya incelendi, {len(groups)} grup bulundu, {len(skipped)} dosya atlandı, {cache_hit_count} dosya PostgreSQL cache'den okundu."
        )

        if skipped:
            with st.expander("Atlanan dosyalar"):
                for item in skipped:
                    st.text(item)

    if status == "stopped":
        st.warning("Tarama kullanıcı tarafından durduruldu.")
    if status == "error":
        st.error(f"Tarama hatası: {snapshot['error_message']}")

    if status in {"running", "paused"}:
        time.sleep(0.6)
        st.rerun()


groups: List[List[ImageRecord]] = st.session_state.groups
if groups:
    pruned_groups: List[List[ImageRecord]] = []
    pruned_file_count = 0
    pruned_completed_groups: set[str] = set()
    for group in groups:
        existing_records = [record for record in group if record.path.exists()]
        pruned_file_count += len(group) - len(existing_records)
        if len(existing_records) > 0:
            pruned_groups.append(existing_records)
            signature = group_signature(existing_records)
            if signature in st.session_state.completed_groups:
                pruned_completed_groups.add(signature)

    if pruned_file_count > 0 or len(pruned_groups) != len(groups) or len(pruned_completed_groups) != len(st.session_state.completed_groups):
        st.session_state.groups = pruned_groups
        st.session_state.completed_groups = pruned_completed_groups
        groups = pruned_groups
        st.info(f"Taşınmış/silinmiş {pruned_file_count} dosya sonuç listesinden temizlendi.")

if st.session_state.last_move_report:
    st.success(f"{len(st.session_state.last_move_report)} dosya karantinaya taşındı.")
    with st.expander("Son taşınan dosyalar"):
        for item in st.session_state.last_move_report:
            st.text(item)
    st.session_state.last_move_report = []

if st.session_state.bulk_move_notice:
    notice_cols = st.columns([6, 1])
    with notice_cols[0]:
        st.success(st.session_state.bulk_move_notice)
    with notice_cols[1]:
        if st.button("Kapat", key="close_bulk_notice"):
            st.session_state.bulk_move_notice = ""
            st.rerun()

if groups:
    st.subheader("Bulunan Gruplar")

    if st.button("Kurala göre tüm grupları karantinaya taşı", type="secondary"):
        source_root = Path(st.session_state.source_root)
        quarantine_root = Path(st.session_state.quarantine_root)
        quarantine_root.mkdir(parents=True, exist_ok=True)

        all_moved: List[tuple[Path, Path]] = []
        updated_groups: List[List[ImageRecord]] = []
        completed_set = set(st.session_state.completed_groups)

        for existing_group in st.session_state.groups:
            filtered_existing = [record for record in existing_group if record.path.exists()]
            if not filtered_existing:
                continue

            if len(filtered_existing) == 1:
                updated_groups.append(filtered_existing)
                continue

            keep_record = choose_keep_record(filtered_existing)
            moved = move_non_kept_files(filtered_existing, keep_record.path, source_root, quarantine_root)
            all_moved.extend(moved)

            remaining = [record for record in filtered_existing if record.path.exists() and record.path == keep_record.path]
            if remaining:
                updated_groups.append(remaining)
                completed_set.add(group_signature(remaining))

        st.session_state.groups = updated_groups
        st.session_state.completed_groups = completed_set
        st.session_state.last_move_report = [f"{src} -> {dst}" for src, dst in all_moved]
        update_cache_for_moves(source_root, all_moved, use_db_cache, db_dsn)

        if all_moved:
            st.session_state.bulk_move_notice = f"Toplu taşıma tamamlandı. Otomatik kural ile {len(all_moved)} dosya karantinaya taşındı."
        else:
            st.session_state.bulk_move_notice = "Toplu taşıma tamamlandı. Otomatik taşınacak uygun grup bulunamadı."
        st.rerun()

    for group_index, group in enumerate(groups):
        signature = group_signature(group)
        is_completed = signature in st.session_state.completed_groups
        if close_completed_groups and is_completed:
            continue

        st.markdown(f"### Grup {group_index + 1} ({len(group)} dosya)")
        if is_completed:
            st.caption("Bu grup tamamlandi.")

        cols = st.columns(min(4, len(group)))
        option_indexes = list(range(len(group)))

        def format_option(idx: int) -> str:
            record = group[idx]
            return f"{record.path.name} ({record.file_size / 1024:.1f} KB)"

        for i, record in enumerate(group):
            with cols[i % len(cols)]:
                try:
                    st.image(str(record.path), caption=record.path.name, use_container_width=True)
                except Exception:
                    st.warning(f"Gorsel okunamadi: {record.path.name}")
                st.caption(str(record.path))

        if len(group) > 1 and not is_completed:
            suggested_keep = choose_keep_record(group)
            default_keep_index = next(
                (idx for idx, record in enumerate(group) if record.path == suggested_keep.path),
                0,
            )
            st.caption(
                f"Onerilen: {suggested_keep.path.name} (kural: HEIC oncelik, sonra en buyuk boyut, esitlikte '#' icermeyen ad)"
            )

            keep_index = st.radio(
                "Hangisi kalsın?",
                options=option_indexes,
                format_func=format_option,
                key=f"keep_{group_index}",
                horizontal=False,
                index=default_keep_index,
            )

            keep_record = group[keep_index]

            if st.button("Seçilmeyenleri karantinaya taşı", key=f"move_{group_index}"):
                source_root = Path(st.session_state.source_root)
                quarantine_root = Path(st.session_state.quarantine_root)
                quarantine_root.mkdir(parents=True, exist_ok=True)

                moved = move_non_kept_files(group, keep_record.path, source_root, quarantine_root)
                moved_sources = {src for src, _ in moved}
                updated_groups: List[List[ImageRecord]] = []
                completed_set = set(st.session_state.completed_groups)

                for existing_group in st.session_state.groups:
                    filtered = [
                        record
                        for record in existing_group
                        if record.path.exists() and record.path not in moved_sources
                    ]
                    if not filtered:
                        continue
                    updated_groups.append(filtered)

                completed_set.add(group_signature([keep_record]))
                st.session_state.completed_groups = completed_set
                st.session_state.groups = updated_groups
                st.session_state.last_move_report = [f"{src} -> {dst}" for src, dst in moved]
                update_cache_for_moves(source_root, moved, use_db_cache, db_dsn)
                st.rerun()
        elif len(group) <= 1:
            st.caption("Bu grupta sadece bir dosya kaldi.")

        st.divider()
else:
    st.info("Henüz sonuç yok. Klasör seçip taramayı başlatın.")
