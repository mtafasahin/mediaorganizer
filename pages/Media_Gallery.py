from __future__ import annotations

import base64
from io import BytesIO
from dataclasses import dataclass
from pathlib import Path
import re
from typing import Iterable, List

import streamlit as st
from PIL import Image

from time_based_organizer import SUPPORTED_EXTENSIONS as SUPPORTED_IMAGE_EXTENSIONS
from video_time_based_organizer import SUPPORTED_VIDEO_EXTENSIONS

MONTH_PATTERN = re.compile(r"^\d{6}$")


@dataclass
class GalleryItem:
    file_path: Path
    source_folder: str
    yyyymm: str


st.set_page_config(page_title="Media Gallery", page_icon="🖼️", layout="wide")
st.title("Media Gallery")
st.caption("TimeBased klasorlerinde yil/ay bazli gezer, mtime kaynakli dosyalari hedef ay/yila tasimaniza yardimci olur.")

st.markdown(
    """
    <style>
    /* Checkbox label icindeki markdown gorsellerini 1em sinirindan cikar. */
    [data-testid="stCheckbox"] [data-testid="stMarkdownContainer"] p {
        margin: 0;
    }

    [data-testid="stCheckbox"] [data-testid="stMarkdownContainer"] img {
        display: block;
        max-width: 100%;
        max-height: 360px;
        width: 100%;
        height: auto;
        object-fit: contain;
        border-radius: 8px;
        cursor: pointer;
    }
    </style>
    """,
    unsafe_allow_html=True,
)


def _scan_timebased_items(root: Path, extensions: set[str]) -> list[GalleryItem]:
    items: list[GalleryItem] = []
    if not root.exists() or not root.is_dir():
        return items

    for file_path in root.rglob("*"):
        if not file_path.is_file():
            continue
        if file_path.suffix.lower() not in extensions:
            continue

        try:
            rel = file_path.relative_to(root)
        except ValueError:
            continue

        parts = rel.parts
        if len(parts) < 3:
            continue

        month_index = next((idx for idx, part in enumerate(parts) if MONTH_PATTERN.match(part)), -1)
        if month_index <= 0:
            continue

        source_folder = parts[month_index - 1]
        yyyymm = parts[month_index]
        items.append(GalleryItem(file_path=file_path, source_folder=source_folder, yyyymm=yyyymm))

    return items


def _year_month_options(items: list[GalleryItem]) -> tuple[list[int], list[int]]:
    years = sorted({int(item.yyyymm[:4]) for item in items})
    months = sorted({int(item.yyyymm[4:]) for item in items})
    return years, months


def _filter_items(
    items: list[GalleryItem],
    selected_year: int,
    selected_month: int,
    show_metadata: bool,
    show_mtime: bool,
) -> list[GalleryItem]:
    target = f"{selected_year:04d}{selected_month:02d}"
    filtered: list[GalleryItem] = []

    for item in items:
        if item.yyyymm != target:
            continue

        is_mtime = item.source_folder == "filesystem_mtime"
        if is_mtime and not show_mtime:
            continue
        if not is_mtime and not show_metadata:
            continue

        filtered.append(item)

    return sorted(filtered, key=lambda entry: entry.file_path.name.lower())


def _deduplicate_destination(destination: Path) -> Path:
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


def _move_selected_files(
    root: Path,
    selected_paths: list[str],
    target_source_folder: str,
    target_year: int,
    target_month: int,
) -> list[tuple[Path, Path]]:
    moved: list[tuple[Path, Path]] = []
    target_yyyymm = f"{target_year:04d}{target_month:02d}"

    for raw_path in selected_paths:
        src = Path(raw_path)
        if not src.exists() or not src.is_file():
            continue

        destination = root / target_source_folder / target_yyyymm / src.name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination = _deduplicate_destination(destination)

        src.rename(destination)
        moved.append((src, destination))

    return moved


def _image_checkbox_label(file_path: Path, max_side: int = 560) -> str:
    try:
        with Image.open(file_path) as image:
            thumb = image.copy()
            thumb.thumbnail((max_side, max_side))
            buffer = BytesIO()
            thumb.save(buffer, format="JPEG", quality=85)
            encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
        return f"![{file_path.name}](data:image/jpeg;base64,{encoded})"
    except Exception:
        return file_path.name


def _delete_selected_files(selected_paths: list[str]) -> tuple[int, list[str]]:
    deleted_count = 0
    failed: list[str] = []

    for raw_path in selected_paths:
        path = Path(raw_path)
        if not path.exists():
            continue
        if not path.is_file():
            failed.append(f"Dosya degil: {path}")
            continue

        try:
            path.unlink()
            deleted_count += 1
        except OSError as exc:
            failed.append(f"{path}: {exc}")

    return deleted_count, failed


def _render_images(items: list[GalleryItem], max_preview: int) -> None:
    selected_paths: list[str] = []
    if not items:
        st.info("Filtreye uygun gorsel bulunamadi.")
        return selected_paths

    st.caption(f"Toplam {len(items)} gorsel")
    cols = st.columns(3)
    for index, item in enumerate(items[:max_preview]):
        with cols[index % 3]:
            checkbox_key = f"image_pick_{item.yyyymm}_{str(item.file_path)}"
            selected_now = bool(st.session_state.get(checkbox_key, False))
            with st.container(border=selected_now):
                label = _image_checkbox_label(item.file_path)
                selected_now = st.checkbox(label, key=checkbox_key)
                if selected_now:
                    selected_paths.append(str(item.file_path))
                st.caption(f"{item.file_path.name} | {item.source_folder} | {item.yyyymm}")

    if len(items) > max_preview:
        st.info(f"Ilk {max_preview} gosteriliyor. Toplam: {len(items)}")

    return selected_paths


def _render_videos(items: list[GalleryItem], max_preview: int) -> None:
    selected_paths: list[str] = []
    if not items:
        st.info("Filtreye uygun video bulunamadi.")
        return selected_paths

    st.caption(f"Toplam {len(items)} video")
    cols = st.columns(2)
    for index, item in enumerate(items[:max_preview]):
        with cols[index % 2]:
            st.video(str(item.file_path))
            st.caption(f"{item.file_path.name} | {item.source_folder} | {item.yyyymm}")
            checkbox_key = f"video_pick_{index}_{item.yyyymm}_{item.file_path.name}"
            if st.checkbox("Sec", key=checkbox_key):
                selected_paths.append(str(item.file_path))

    if len(items) > max_preview:
        st.info(f"Ilk {max_preview} gosteriliyor. Toplam: {len(items)}")

    return selected_paths


def _render_move_section(
    section_key: str,
    root: Path,
    filtered_items: list[GalleryItem],
    default_year: int,
    default_month: int,
    selected_from_cards: list[str],
) -> None:
    mtime_items = [item for item in filtered_items if item.source_folder == "filesystem_mtime"]
    if not mtime_items:
        st.info("Bu filtrede mtime kaynakli dosya yok.")
        return

    st.subheader("mtime Kaynaklilari Hedef Ay/Yila Tasi")
    st.caption("Buradan tasidiginiz dosyalar filesystem_mtime yerine metadata_manual klasorunde toplanir.")

    options = [str(item.file_path) for item in mtime_items]
    selected_key = f"{section_key}_selected_paths"
    if selected_key not in st.session_state:
        st.session_state[selected_key] = [path for path in selected_from_cards if path in options]
    elif selected_from_cards:
        selected_set = set(st.session_state.get(selected_key, []))
        selected_set.update(path for path in selected_from_cards if path in options)
        st.session_state[selected_key] = [path for path in options if path in selected_set]

    selected = st.multiselect(
        "Tasinacak dosyalari sec",
        options=options,
        key=selected_key,
    )

    col1, col2, col3 = st.columns(3)
    with col1:
        target_year = st.number_input(
            "Hedef yil",
            min_value=1990,
            max_value=2100,
            value=default_year,
            step=1,
            key=f"{section_key}_target_year",
        )
    with col2:
        target_month = st.number_input(
            "Hedef ay",
            min_value=1,
            max_value=12,
            value=default_month,
            step=1,
            key=f"{section_key}_target_month",
        )
    with col3:
        target_source_folder = st.text_input(
            "Hedef kaynak klasoru",
            value="metadata_manual",
            key=f"{section_key}_target_source",
        ).strip() or "metadata_manual"

    if st.button("Secilenleri tasi", key=f"{section_key}_move_button"):
        if not selected:
            st.warning("Once en az bir dosya secin.")
            return

        moved = _move_selected_files(
            root=root,
            selected_paths=selected,
            target_source_folder=target_source_folder,
            target_year=int(target_year),
            target_month=int(target_month),
        )
        if moved:
            st.success(f"{len(moved)} dosya tasindi.")
            with st.expander("Tasinan dosyalar"):
                for src, dst in moved:
                    st.text(f"{src} -> {dst}")
            st.rerun()
        else:
            st.warning("Tasinan dosya olmadi.")


def _render_delete_section(section_key: str, filtered_items: list[GalleryItem], selected_from_cards: list[str]) -> None:
    if not filtered_items:
        return

    st.subheader("Secili Dosyalari Sil")
    st.caption("Silinen dosyalar geri alinamaz. Dikkatli kullanin.")

    options = [str(item.file_path) for item in filtered_items]
    selected_delete_key = f"{section_key}_selected_delete_paths"

    if selected_delete_key not in st.session_state:
        st.session_state[selected_delete_key] = [path for path in selected_from_cards if path in options]
    elif selected_from_cards:
        selected_set = set(st.session_state.get(selected_delete_key, []))
        selected_set.update(path for path in selected_from_cards if path in options)
        st.session_state[selected_delete_key] = [path for path in options if path in selected_set]

    selected_for_delete = st.multiselect(
        "Silinecek dosyalari sec",
        options=options,
        key=selected_delete_key,
    )

    confirm = st.checkbox("Silme islemini onayliyorum", key=f"{section_key}_delete_confirm")
    if st.button("Secilenleri sil", key=f"{section_key}_delete_button"):
        if not selected_for_delete:
            st.warning("Once en az bir dosya secin.")
            return
        if not confirm:
            st.warning("Silme icin onay kutusunu isaretleyin.")
            return

        deleted_count, failed = _delete_selected_files(selected_for_delete)
        if deleted_count > 0:
            st.success(f"{deleted_count} dosya silindi.")
        if failed:
            with st.expander("Silinemeyen dosyalar"):
                for item in failed:
                    st.text(item)
        st.rerun()


def _render_media_tab(
    tab_key: str,
    title: str,
    root_default: Path,
    extensions: set[str],
    renderer,
) -> None:
    st.markdown(f"### {title}")
    root_input = st.text_input(
        "TimeBased klasoru",
        value=str(root_default),
        key=f"{tab_key}_root_input",
    )
    max_preview = st.slider(
        "Onizleme limiti",
        min_value=20,
        max_value=400,
        value=80,
        key=f"{tab_key}_preview_limit",
    )

    root = Path(root_input).expanduser().resolve()
    if not root.exists() or not root.is_dir():
        st.warning("TimeBased klasoru gecersiz.")
        return

    items = _scan_timebased_items(root, extensions)
    if not items:
        st.info("Klasorde gosterilecek dosya bulunamadi.")
        return

    years, months = _year_month_options(items)
    filter_col1, filter_col2 = st.columns(2)
    with filter_col1:
        selected_year = st.selectbox("Yil", options=years, index=len(years) - 1, key=f"{tab_key}_year")
    with filter_col2:
        selected_month = st.selectbox("Ay", options=months, index=max(0, len(months) - 1), key=f"{tab_key}_month")

    toggles = st.columns(2)
    with toggles[0]:
        show_metadata = st.checkbox("Metadata kaynaklilari goster", value=True, key=f"{tab_key}_show_metadata")
    with toggles[1]:
        show_mtime = st.checkbox("Mtime kaynaklilari goster", value=True, key=f"{tab_key}_show_mtime")

    filtered = _filter_items(
        items,
        selected_year=selected_year,
        selected_month=selected_month,
        show_metadata=show_metadata,
        show_mtime=show_mtime,
    )

    selected_from_cards = renderer(filtered, max_preview)
    _render_move_section(
        section_key=tab_key,
        root=root,
        filtered_items=filtered,
        default_year=selected_year,
        default_month=selected_month,
        selected_from_cards=selected_from_cards,
    )
    _render_delete_section(
        section_key=tab_key,
        filtered_items=filtered,
        selected_from_cards=selected_from_cards,
    )


images_tab, videos_tab = st.tabs(["Resim Galerisi", "Video Galerisi"])

with images_tab:
    _render_media_tab(
        tab_key="gallery_images",
        title="Resim TimeBased Galeri",
        root_default=Path("/Volumes/Mustafas HDD/TimeBased"),
        extensions=set(SUPPORTED_IMAGE_EXTENSIONS),
        renderer=_render_images,
    )

with videos_tab:
    _render_media_tab(
        tab_key="gallery_videos",
        title="Video TimeBased Galeri",
        root_default=Path("/Volumes/Mustafas HDD/TimeBasedVideo"),
        extensions=set(SUPPORTED_VIDEO_EXTENSIONS),
        renderer=_render_videos,
    )
