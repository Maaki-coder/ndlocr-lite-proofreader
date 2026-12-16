import io
import json
import platform
import queue
import shutil
import statistics
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog
from tkinter import font as tkfont
from typing import Any

import TkEasyGUI as eg
from PIL import Image, ImageDraw, ImageOps

from run_ocr import (
    collect_images,
    get_auto_json_dir,
    natural_key,
    normalize_orientation,
    prepare_oriented_images,
    run_ocr_for_folder,
)

from vertical_preview import VerticalPreview, detect_writing_mode_from_items

# テーマは次から選ぶことが可能：
# 'winnative', 'clam', 'alt', 'default', 'classic', 'vista', 'xpnative'
eg.utils.set_theme("clam")

ROTATE_STEPS: list[int] = [0, 90, 180, 270]
SELECTED_STAGING_DIR_NAME: str = "_selected_images"
DEFAULT_OUTPUT_FILE_NAME: str = "OCR完成版_テキスト.txt"

# 行頭に来たら改行（非連結）としたい記号群
# ※長音記号「ー」は改行しないため、行頭ダッシュ群には含めない
_LINE_BREAK_LEADING_DASHES = ("-", "―", "—", "–", "─", "━", "－")
_LINE_BREAK_LEADING_MARKERS = ("＊", "*", "※")
_LINE_BREAK_OPEN_QUOTES = ("「", "『")
_LINE_BREAK_INDENT_CHARS = (" ", " ", "\t")
_LINE_BREAK_CLOSE_QUOTES = ("」", "』", "”", "’")


def resolve_ui_font_family(preferred: str | None = None) -> str:
    """利用可能なフォントファミリーをOS順に解決する。"""
    if preferred:
        return preferred

    system = platform.system()
    if system == "Windows":
        candidates = ["Meiryo", "Yu Gothic UI", "MS Gothic"]
    elif system == "Darwin":
        candidates = ["Hiragino Sans", "Hiragino Kaku Gothic ProN", "Arial"]
    else:
        candidates = ["Noto Sans CJK JP", "TakaoPGothic", "IPAGothic", "DejaVu Sans"]

    temp_root: tk.Tk | None = None
    try:
        temp_root = tk.Tk()
        temp_root.withdraw()
        available = set(tkfont.families(root=temp_root))
        for name in candidates:
            if name in available:
                return name
    except Exception:
        pass
    finally:
        if temp_root is not None:
            try:
                temp_root.destroy()
            except Exception:
                pass

    return candidates[0]


UI_FONT_FAMILY: str = resolve_ui_font_family()
EDITOR_FONT_FAMILY: str = UI_FONT_FAMILY


def parse_polygon(bbox: Any) -> list[tuple[int, int]] | None:
    """boundingBoxを正しい外周順の頂点リストに変換する。"""
    if not isinstance(bbox, list):
        return None

    # [[x1, y1], [x1, y2], [x2, y1], [x2, y2]] 形式
    if len(bbox) == 4 and all(
        isinstance(pt, (list, tuple)) and len(pt) >= 2
        for pt in bbox
    ):
        points = [
            (int(float(pt[0])), int(float(pt[1])))
            for pt in bbox
        ]

        # NDLOCR-Liteの座標順を外周順に並べ替える
        return [
            points[0],  # 左上
            points[2],  # 右上
            points[3],  # 右下
            points[1],  # 左下
        ]

    # [x1, y1, x2, y2] 形式
    if len(bbox) == 4 and all(
        isinstance(v, (int, float)) for v in bbox
    ):
        x1, y1, x2, y2 = (int(float(v)) for v in bbox)
        return [
            (x1, y1),
            (x2, y1),
            (x2, y2),
            (x1, y2),
        ]

    # [x1, y1, x2, y2, x3, y3, x4, y4] 形式
    if len(bbox) == 8 and all(
        isinstance(v, (int, float)) for v in bbox
    ):
        vals = [int(float(v)) for v in bbox]
        return [
            (vals[i], vals[i + 1])
            for i in range(0, 8, 2)
        ]

    return None


def _bbox_rect(bbox: Any) -> tuple[float, float, float, float] | None:
    """boundingBox から外接矩形 (min_x, min_y, max_x, max_y) を返す。"""
    poly = parse_polygon(bbox)
    if not poly:
        return None
    xs = [float(pt[0]) for pt in poly]
    ys = [float(pt[1]) for pt in poly]
    return (min(xs), min(ys), max(xs), max(ys))


def _compute_page_layout_metrics(
    items: list[dict[str, Any]],
    writing_mode: str,
) -> tuple[float, float] | None:
    """ページ内の行群から (基準行頭座標, 1文字分の目安サイズ) を算出する。"""
    starts: list[float] = []
    char_sizes: list[float] = []

    for item in items:
        text = str(item.get("text", "")).strip()
        if not text:
            continue
        rect = _bbox_rect(item.get("bbox"))
        if rect is None:
            continue
        min_x, min_y, max_x, max_y = rect
        w = max_x - min_x
        h = max_y - min_y
        if w <= 0 or h <= 0:
            continue

        if writing_mode == "horizontal":
            # 横書き：左端 x が行頭、高さ h が1文字サイズの目安
            if len(text) >= 2:
                starts.append(min_x)
                char_sizes.append(h)
        else:
            # 縦書き：上端 y が行頭、幅 w が1文字サイズの目安
            if len(text) >= 2:
                starts.append(min_y)
                char_sizes.append(w)

    if len(starts) < 2 or not char_sizes:
        return None

    sorted_starts = sorted(starts)
    # ノンブルや一字下げ行を除いた「揃っている行頭群」を取るため、上位（小さい側）の代表値を基準にする
    sample_count = max(1, min(len(sorted_starts), max(2, int(round(len(sorted_starts) * 0.45)))))
    base_start = float(statistics.median(sorted_starts[:sample_count]))
    char_unit = float(statistics.median(char_sizes))
    if char_unit <= 1.0:
        return None

    return (base_start, char_unit)


def _is_indented_by_bbox(
    items: list[dict[str, Any]],
    index: int,
    writing_mode: str,
    metrics: tuple[float, float] | None,
) -> bool:
    """boundingBox の行頭座標差から、次行（index + 1）が段落の一字下げかを推定する。"""
    if metrics is None or index < 0 or index >= len(items) - 1:
        return False

    base_start, char_unit = metrics
    next_rect = _bbox_rect(items[index + 1].get("bbox"))
    if next_rect is None:
        return False

    next_start = next_rect[0] if writing_mode == "horizontal" else next_rect[1]
    indent_ratio = (next_start - base_start) / char_unit

    # 基準行頭から約0.55〜1.8文字分だけ内側（下または右）にずれていれば一字下げとみなす
    if not (0.55 <= indent_ratio <= 1.80):
        return False

    # 現在行も同じ水準でずれている場合（段組みや注釈ブロックなど全体がずれている場合）は除外
    cur_rect = _bbox_rect(items[index].get("bbox"))
    if cur_rect is not None:
        cur_start = cur_rect[0] if writing_mode == "horizontal" else cur_rect[1]
        cur_ratio = (cur_start - base_start) / char_unit
        if abs(indent_ratio - cur_ratio) < 0.35:
            return False

    return True


def _is_horizontal_standalone_line(
    items: list[dict[str, Any]],
    index: int,
) -> bool:
    """横書きで、次のOCR行までの空きが通常の行間より大きい場合に改行する。

    行の文字数だけで見出しを推定すると、見出しが複数行にわたる場合や、
    著者名・訳者名などの短くない独立行を見落とす。
    そのため、ページ内の行間分布から通常の行間を推定し、
    文字数に依存せず、行間の差を主な判定材料とする。
    """
    if index < 0 or index >= len(items) - 1:
        return False

    current_text = str(items[index].get("text", "")).strip()
    next_text = str(items[index + 1].get("text", "")).strip()
    if not current_text or not next_text:
        return False

    current_rect = _bbox_rect(items[index].get("bbox"))
    next_rect = _bbox_rect(items[index + 1].get("bbox"))
    if current_rect is None or next_rect is None:
        return False

    current_height = current_rect[3] - current_rect[1]
    next_height = next_rect[3] - next_rect[1]
    vertical_gap = next_rect[1] - current_rect[3]
    if current_height <= 0 or next_height <= 0 or vertical_gap <= 0:
        return False

    line_heights: list[float] = []
    line_gaps: list[float] = []
    previous_rect: tuple[float, float, float, float] | None = None

    for item in items:
        text = str(item.get("text", "")).strip()
        rect = _bbox_rect(item.get("bbox"))
        if not text or rect is None:
            previous_rect = None
            continue

        height = rect[3] - rect[1]
        if height > 0:
            line_heights.append(height)

        if previous_rect is not None:
            gap = rect[1] - previous_rect[3]
            if gap > 0:
                line_gaps.append(gap)
        previous_rect = rect

    if len(line_heights) < 2 or len(line_gaps) < 2:
        return False

    typical_height = float(statistics.median(line_heights))

    # 行間の小さい側から、本文などの通常行間を推定する。
    # 広い行間を持つ見出しブロックがページ内に複数あっても、
    # それらに基準値が引きずられないよう、下位約30%を使う。
    sorted_gaps = sorted(line_gaps)
    compact_gap_count = max(2, int(len(sorted_gaps) * 0.30))
    compact_gap_count = min(compact_gap_count, len(sorted_gaps))
    typical_gap = float(statistics.median(sorted_gaps[:compact_gap_count]))

    # 通常行間の1.8倍、または文字行高の0.55倍のうち大きい方を基準にする。
    # 文字数の長短は条件にしないため、タイトル・著者名・訳者名などの
    # 複数行からなる見出しブロックにも適用できる。
    gap_threshold = max(typical_gap * 1.8, typical_height * 0.55)
    return vertical_gap >= gap_threshold


def default_output_file_for_image_dir(image_dir: Path) -> Path:
    """選択した画像フォルダに応じたデフォルトの完成テキスト保存先を返す。"""
    resolved = image_dir.resolve()
    base_dir = resolved.parent if resolved.name in ("1_images", SELECTED_STAGING_DIR_NAME) else resolved
    return base_dir / DEFAULT_OUTPUT_FILE_NAME


def select_image_files_dialog() -> list[Path]:
    """1枚または複数枚の画像ファイルを選択させる。"""
    filetypes = [
        ("画像ファイル", "*.png *.jpg *.jpeg *.tif *.tiff *.bmp *.webp"),
        ("すべてのファイル", "*.*"),
    ]
    paths = filedialog.askopenfilenames(
        title="OCR対象の画像ファイルを選択してください（複数選択可）",
        filetypes=filetypes,
    )
    return [Path(p) for p in paths if p]


def prepare_staging_dir_for_files(selected_files: list[Path], staging_dir: Path) -> Path:
    """選択された画像ファイルをステージング用フォルダに揃える。"""
    staging_dir.mkdir(parents=True, exist_ok=True)

    ordered_files = sorted(selected_files, key=natural_key)
    target_names: list[str] = []
    used_names: set[str] = set()

    for idx, src in enumerate(ordered_files, start=1):
        candidate = src.name
        if candidate in used_names:
            candidate = f"{idx:03d}_{src.name}"
        used_names.add(candidate)
        target_names.append(candidate)

    keep_set = set(target_names)
    for existing in staging_dir.iterdir():
        if existing.is_file() and existing.name not in keep_set:
            existing.unlink()

    for src, dst_name in zip(ordered_files, target_names):
        dst = staging_dir / dst_name
        if not dst.exists() or src.stat().st_mtime_ns != dst.stat().st_mtime_ns:
            shutil.copy2(src, dst)

    return staging_dir


def default_join_next(
    items: list[dict[str, Any]],
    index: int,
    writing_mode: str | None = None,
    layout_metrics: tuple[float, float] | None = None,
) -> bool:
    """隣接するOCR行を初期状態で連結するか判定する（縦書き・横書き共通）。

    以下の場合は改行（False）とし、それ以外は折り返しとして連結（True）する。
    - 次の行が段落の字下げ（全角/半角スペース、タブ）で始まる場合
    - boundingBox の行頭座標差から、次の行が一字下げと推定される場合
    - 次の行が「や『で始まる場合
    - 次の行の行頭が半角ダッシュ（-）やダッシュ類で始まる場合（長音記号「ー」や文中のダッシュは対象外）
    - 次の行の行頭が全角＊または半角*などの区切り記号で始まる場合
    - 現在の行が閉じ括弧で終わる場合
    """
    if index < 0 or index >= len(items) - 1:
        return False

    resolved_mode = writing_mode or detect_writing_mode_from_items(items)
    metrics = layout_metrics if layout_metrics is not None else _compute_page_layout_metrics(items, resolved_mode)

    current_raw = str(items[index].get("text", ""))
    next_raw = str(items[index + 1].get("text", ""))

    current_stripped_end = current_raw.rstrip(" \t\u3000")
    next_stripped_start = next_raw.lstrip(" \t\u3000")

    # 1. 段落一字下げ（テキスト先頭の全角スペース・半角スペース・タブ）
    if next_raw.startswith(_LINE_BREAK_INDENT_CHARS):
        return False

    # 2. boundingBox の座標差から推定される段落一字下げ
    if _is_indented_by_bbox(items, index, resolved_mode, metrics):
        return False

    # 3. 「や『で始まる行
    if next_stripped_start.startswith(_LINE_BREAK_OPEN_QUOTES):
        return False

    # 4. 行頭が半角ダッシュ（-）やダッシュ類で始まる行（長音記号「ー」は改行しない）
    if next_stripped_start.startswith(_LINE_BREAK_LEADING_DASHES):
        return False

    # 5. 全角＊や半角*としてOCR認識される行頭（区切り記号）
    if next_stripped_start.startswith(_LINE_BREAK_LEADING_MARKERS):
        return False

    # 6. 現在行が会話文などの閉じ括弧で終わる場合
    if current_stripped_end.endswith(_LINE_BREAK_CLOSE_QUOTES):
        return False

    # 7. 横書きのみ：短い独立行の後に十分な行間がある場合は改行する。
    # 縦書きの既存判定には影響させない。
    if resolved_mode == "horizontal" and _is_horizontal_standalone_line(items, index):
        return False

    return True


def build_page_text(items: list[dict[str, Any]]) -> str:
    """各OCR行の join_next 設定に従って、ページ単位のテキストを組み立てる。"""
    parts: list[str] = []
    for index, item in enumerate(items):
        parts.append(str(item.get("text", "")))
        if index < len(items) - 1 and not bool(item.get("join_next", False)):
            parts.append("\n")
    return "".join(parts)


def load_pages_data(
    image_dir: Path,
    json_dir: Path,
    work_base_dir: Path,
    rotate_deg: int = 0,
    exif_transpose: bool = True,
    page_rotations: list[int] | None = None,
) -> list[dict[str, Any]]:
    fixed_dir = work_base_dir / "3_fixed_pages"
    fixed_dir.mkdir(parents=True, exist_ok=True)

    image_files = collect_images(image_dir)
    if not image_files:
        raise FileNotFoundError(f"画像フォルダに画像がありません:\n{image_dir}")

    _, image_pairs = prepare_oriented_images(
        image_dir,
        json_dir,
        rotate_deg=rotate_deg,
        exif_transpose=exif_transpose,
        page_rotations=page_rotations,
    )
    pair_map: dict[str, Path] = {orig.name: oriented for orig, oriented in image_pairs}

    pages_data: list[dict[str, Any]] = []
    for img_path in sorted(image_files, key=natural_key):
        json_path = json_dir / f"{img_path.stem}.json"
        if not json_path.exists():
            raise FileNotFoundError(
                f"OCRデータが見つかりません: {img_path.name} に対応する {json_path.name} がありません。\n"
                f"「OCR実行」ボタンを押してOCRを完了させてください。"
            )

        with open(json_path, "r", encoding="utf-8") as f:
            data = json.load(f)

        contents = data.get("contents", [])
        if isinstance(contents, list) and contents and isinstance(contents[0], list):
            lines = [item for sublist in contents for item in sublist if isinstance(item, dict)]
        elif isinstance(contents, list):
            lines = [item for item in contents if isinstance(item, dict)]
        else:
            lines = []

        fixed_page_path = fixed_dir / f"{img_path.stem}.txt"
        work_json_path = fixed_dir / f"{img_path.stem}_work.json"

        if work_json_path.exists():
            with open(work_json_path, "r", encoding="utf-8") as f:
                page_items = json.load(f)
        else:
            page_items = [
                {
                    "text": line.get("text", ""),
                    "bbox": line.get("boundingBox"),
                }
                for line in lines
            ]

        page_mode = detect_writing_mode_from_items(page_items)
        page_metrics = _compute_page_layout_metrics(page_items, page_mode)

        # 既存の校正データに join_next がない場合だけ初期判定を補う。
        # すでに保存されているユーザーの指定は上書きしない。
        for item_index, item in enumerate(page_items):
            if "join_next" not in item:
                item["join_next"] = default_join_next(
                    page_items,
                    item_index,
                    writing_mode=page_mode,
                    layout_metrics=page_metrics,
                )

        display_img_path = pair_map.get(img_path.name, img_path)
        pages_data.append(
            {
                "img_path": img_path,
                "display_img_path": display_img_path,
                "work_json_path": work_json_path,
                "fixed_txt_path": fixed_page_path,
                "items": page_items,
            }
        )

    return pages_data


def create_image_window() -> Any:
    """画像全体を表示する別ウィンドウを生成する。"""
    img_layout = [
        [
            eg.Text(
                "OCR対象ページ（画像全体）",
                key="-IMG_TITLE-",
                font=(UI_FONT_FAMILY, 10, "bold"),
                expand_x=True,
            )
        ],
        [
            eg.Image(
                key="-IMG_VIEW-",
                expand_x=True,
                expand_y=True,
            )
        ],
    ]

    return eg.Window(
        "校正画像ビューア",
        layout=img_layout,
        size=(700, 650),
        finalize=True,
        resizable=True,
    )


def get_tk_window_size(win: Any) -> tuple[int, int] | None:
    """TkEasyGUIウィンドウの現在の幅・高さを取得する。"""
    for attr in ("root", "TKFrame", "window"):
        tk_obj = getattr(win, attr, None)
        if tk_obj is not None and hasattr(tk_obj, "winfo_width") and hasattr(tk_obj, "winfo_height"):
            try:
                w = int(tk_obj.winfo_width())
                h = int(tk_obj.winfo_height())
                if w > 50 and h > 50:
                    return (w, h)
            except Exception:
                pass
    return None


def fit_image_window_to_aspect(win: Any, pil_img: Image.Image | None) -> None:
    """画像の縦横比に合わせて校正画像ビューアのウィンドウサイズを調整する。"""
    if win is None or pil_img is None:
        return
    img_w, img_h = pil_img.size
    if img_w <= 0 or img_h <= 0:
        return

    ratio = img_w / img_h
    padding_w = 40
    padding_h = 110
    target_h = 780

    for attr in ("root", "TKFrame", "window"):
        tk_obj = getattr(win, attr, None)
        if tk_obj is not None and hasattr(tk_obj, "geometry"):
            try:
                if hasattr(tk_obj, "winfo_screenheight"):
                    screen_h = int(tk_obj.winfo_screenheight())
                    if screen_h > 300:
                        target_h = min(target_h, int(screen_h * 0.82))
                target_h = max(420, min(920, target_h))

                avail_h = max(220, target_h - padding_h)
                target_w = int(avail_h * ratio) + padding_w
                target_w = max(320, min(1400, target_w))

                if hasattr(tk_obj, "winfo_screenwidth"):
                    screen_w = int(tk_obj.winfo_screenwidth())
                    if screen_w > 400:
                        target_w = min(target_w, int(screen_w * 0.85))

                tk_obj.geometry(f"{target_w}x{target_h}")
                if hasattr(tk_obj, "update_idletasks"):
                    tk_obj.update_idletasks()
                break
            except Exception:
                pass


def reset_input_scroll_to_top(widget: Any) -> None:
    """入力欄の表示位置を先頭側へ戻す。"""
    if widget is None:
        return
    try:
        widget.see("1.0")
        widget.yview_moveto(0.0)
    except Exception:
        pass


def main() -> None:
    pages_data: list[dict[str, Any]] = []
    current_page_idx = 0
    current_line_idx = 0
    loaded_img_key: tuple[int, int, bool] | None = None
    current_pil_img: Image.Image | None = None
    work_base_dir: Path | None = None
    output_txt_path: Path | None = None

    # OCR前の枚数別回転確認用状態（draft = 編集中 / saved = 保存済み）
    pre_image_files: list[Path] = []
    draft_rotations: list[int] = []
    saved_rotations: list[int] = []
    pre_page_idx = 0
    pre_preview_key: tuple[str, int, bool] | None = None
    pre_preview_pil: Image.Image | None = None

    current_rotate_deg = 0
    current_exif_transpose = True

    progress_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
    ocr_thread: threading.Thread | None = None
    cancel_event = threading.Event()
    img_window: Any = None
    vertical_preview: VerticalPreview | None = None

    last_img_win_size: tuple[int, int] | None = None
    pending_resize_since: float | None = None

    def close_image_window_safely() -> None:
        nonlocal img_window, last_img_win_size, pending_resize_since
        if img_window is not None:
            try:
                img_window.close()
            except Exception:
                pass
            img_window = None
        last_img_win_size = None
        pending_resize_since = None

    def get_active_exif() -> bool:
        try:
            if values is not None and "-EXIF_AUTO-" in values:
                return bool(values["-EXIF_AUTO-"])
        except Exception:
            pass
        return bool(window["-EXIF_AUTO-"].get())

    def has_unsaved_rotations() -> bool:
        return bool(pre_image_files) and (draft_rotations != saved_rotations)

    def get_draft_rotation_for_idx(idx: int) -> int:
        if 0 <= idx < len(draft_rotations):
            return int(draft_rotations[idx]) % 360
        return int(current_rotate_deg) % 360

    def get_saved_rotation_for_idx(idx: int) -> int:
        if 0 <= idx < len(saved_rotations):
            return int(saved_rotations[idx]) % 360
        return int(current_rotate_deg) % 360

    def save_draft_rotations() -> None:
        nonlocal saved_rotations
        saved_rotations = [int(d) % 360 for d in draft_rotations]

    def sync_pre_ocr_images(img_dir_str: str, reset_angles: bool = True) -> None:
        nonlocal pre_image_files, draft_rotations, saved_rotations, pre_page_idx, pre_preview_key, pre_preview_pil
        clean = (img_dir_str or "").strip()
        if not clean:
            pre_image_files = []
            draft_rotations = []
            saved_rotations = []
            pre_page_idx = 0
            pre_preview_key = None
            pre_preview_pil = None
            update_pre_controls_label()
            return

        p = Path(clean)
        files = collect_images(p) if p.exists() and p.is_dir() else []
        if reset_angles or len(files) != len(draft_rotations) or len(files) != len(saved_rotations):
            draft_rotations = [0] * len(files)
            saved_rotations = [0] * len(files)
        pre_image_files = files
        if not pre_image_files:
            pre_page_idx = 0
        elif pre_page_idx >= len(pre_image_files):
            pre_page_idx = len(pre_image_files) - 1
        pre_preview_key = None
        pre_preview_pil = None
        update_pre_controls_label()

    def reset_loaded_session_state(clear_output: bool = True) -> None:
        """別の画像フォルダ／ファイルへ切り替える際に、読み込み済み校正セッションを安全に初期化する。"""
        nonlocal pages_data, current_page_idx, current_line_idx
        nonlocal loaded_img_key, current_pil_img, work_base_dir, output_txt_path
        nonlocal current_rotate_deg

        pages_data = []
        current_page_idx = 0
        current_line_idx = 0
        loaded_img_key = None
        current_pil_img = None
        work_base_dir = None
        current_rotate_deg = 0
        if clear_output:
            output_txt_path = None

    def confirm_switch_if_session_active(values_dict: dict[Any, Any] | None) -> bool:
        """校正セッションが開いている状態で別の画像へ切り替える前に保存確認を行う。
        戻り値: True = 切り替え続行 / False = キャンセル
        """
        if not pages_data:
            return True

        choice = eg.popup_yes_no_cancel(
            "現在開いている校正データがあります。\n"
            "切り替える前に現在の修正内容を保存しますか？\n\n"
            "「はい」: 保存してから新しい画像へ切り替え\n"
            "「いいえ」: 保存せずに切り替え\n"
            "「キャンセル」: 切り替えを中止",
            title="校正データの切り替え確認",
        )
        ans = str(choice or "").lower()
        if ans in ("yes", "y", "true", "1", "はい"):
            page = pages_data[current_page_idx]
            if page["items"] and values_dict is not None:
                page["items"][current_line_idx]["text"] = values_dict.get("-INPUT-", "")
                page["items"][current_line_idx]["join_next"] = bool(values_dict.get("-JOIN_NEXT-", False))
            save_current_page_and_progress(output_txt_path)
            return True
        if ans in ("no", "n", "false", "0", "いいえ"):
            return True
        return False

    def update_pre_controls_label() -> None:
        is_running = ocr_thread is not None and ocr_thread.is_alive()
        if not pre_image_files:
            window["-PRE_LABEL-"].update("確認画像: 0/0 (0°)")
            window["-PRE_PREV-"].update(disabled=True)
            window["-PRE_NEXT-"].update(disabled=True)
            window["-RESET_ROT-"].update(disabled=True)
            window["-SAVE_ROT-"].update(disabled=True)
            return

        draft_deg = get_draft_rotation_for_idx(pre_page_idx)
        saved_deg = get_saved_rotation_for_idx(pre_page_idx)
        dirty = has_unsaved_rotations()
        page_dirty = draft_deg != saved_deg
        dirty_mark = " *未保存あり" if dirty else " [保存済み]"
        page_note = f" (保存済:{saved_deg}°)" if page_dirty else ""

        window["-PRE_LABEL-"].update(
            f"確認画像: {pre_page_idx + 1}/{len(pre_image_files)} ({draft_deg}°{page_note}) [{pre_image_files[pre_page_idx].name}]{dirty_mark}"
        )
        window["-PRE_PREV-"].update(disabled=is_running or pre_page_idx <= 0)
        window["-PRE_NEXT-"].update(disabled=is_running or pre_page_idx >= len(pre_image_files) - 1)
        window["-RESET_ROT-"].update(disabled=is_running or draft_deg == 0)
        window["-SAVE_ROT-"].update(disabled=is_running or not dirty)

    def resolve_targets(values: dict[Any, Any] | None) -> tuple[Path, Path, Path, Path]:
        img_str = ((values or {}).get("-IMG_DIR-") or "").strip()
        if not img_str:
            raise ValueError("OCR対象の画像フォルダまたは画像ファイルを選択してください。")

        img_dir = Path(img_str).resolve()
        if not img_dir.exists() or not img_dir.is_dir():
            raise FileNotFoundError(f"画像フォルダが見つかりません:\n{img_dir}")

        out_str = ((values or {}).get("-OUT_FILE-") or "").strip()
        out_file = Path(out_str).resolve() if out_str else default_output_file_for_image_dir(img_dir)
        if out_file.is_dir():
            out_file = out_file / DEFAULT_OUTPUT_FILE_NAME
        elif not out_file.suffix:
            out_file = out_file.with_suffix(".txt")

        base_dir = out_file.parent
        json_dir = get_auto_json_dir(img_dir)
        return img_dir, json_dir, base_dir, out_file

    def collect_protected_files(final_out_file: Path | None, values_dict: dict[Any, Any] | None) -> set[Path]:
        """削除から必ず守る完成テキストファイルのパス集合を返す。"""
        protected: set[Path] = set()
        for candidate in (final_out_file, output_txt_path):
            if candidate is not None:
                try:
                    protected.add(candidate.resolve())
                except Exception:
                    pass

        try:
            out_str = ((values_dict or {}).get("-OUT_FILE-") or "").strip()
        except Exception:
            out_str = ""
        if out_str:
            try:
                p = Path(out_str).resolve()
                if p.is_dir():
                    protected.add((p / DEFAULT_OUTPUT_FILE_NAME).resolve())
                else:
                    protected.add((p if p.suffix else p.with_suffix(".txt")).resolve())
            except Exception:
                pass

        try:
            img_str = ((values_dict or {}).get("-IMG_DIR-") or "").strip()
        except Exception:
            img_str = ""
        if img_str:
            try:
                img_p = Path(img_str).resolve()
                protected.add(default_output_file_for_image_dir(img_p).resolve())
                if img_p.exists() and img_p.is_dir():
                    protected.add((img_p / DEFAULT_OUTPUT_FILE_NAME).resolve())
                    protected.add((img_p.parent / DEFAULT_OUTPUT_FILE_NAME).resolve())
            except Exception:
                pass

        if work_base_dir is not None:
            try:
                protected.add((work_base_dir / DEFAULT_OUTPUT_FILE_NAME).resolve())
            except Exception:
                pass

        return protected

    def _safe_rmtree_preserving(target_dir: Path, protected_files: set[Path]) -> bool:
        """対象ディレクトリを削除する。万一、守るべきファイルが含まれる場合はそのファイルだけ退避して残す。"""
        if not target_dir.exists() or not target_dir.is_dir():
            return False

        target_resolved = target_dir.resolve()
        preserved_backups: list[tuple[Path, bytes]] = []
        for p_file in protected_files:
            try:
                if p_file.exists() and p_file.is_file() and p_file.resolve().is_relative_to(target_resolved):
                    preserved_backups.append((p_file.resolve(), p_file.read_bytes()))
            except Exception:
                pass

        shutil.rmtree(target_dir, ignore_errors=True)

        for dst_path, raw_bytes in preserved_backups:
            try:
                dst_path.parent.mkdir(parents=True, exist_ok=True)
                dst_path.write_bytes(raw_bytes)
            except Exception:
                pass

        return not target_dir.exists()

    def cleanup_session_work_files(
        final_out_file: Path | None = None,
        values_dict: dict[Any, Any] | None = None,
    ) -> list[str]:
        """作業用データ（OCRのJSON出力フォルダ、3_fixed_pages、progress.json、ステージングフォルダ）を削除する。"""
        removed: list[str] = []
        protected = collect_protected_files(final_out_file, values_dict)

        img_str = ""
        try:
            img_str = ((values_dict or {}).get("-IMG_DIR-") or "").strip()
        except Exception:
            img_str = ""

        # 1. OCRのJSONキャッシュフォルダ全体を削除
        cache_root = None

        if img_str:
            try:
                img_path = Path(img_str).resolve()
                cache_root = get_auto_json_dir(img_path).parent.resolve()
            except Exception:
                pass

        # -IMG_DIR- が取得できない場合は、校正中のページ情報から取得
        if cache_root is None:
            for page in pages_data:
                try:
                    img_p = Path(page["img_path"]).resolve()
                    cache_root = get_auto_json_dir(img_p.parent).parent.resolve()
                    break
                except Exception:
                    pass

        if cache_root is not None:
            if cache_root not in protected and _safe_rmtree_preserving(cache_root, protected):
                removed.append(str(cache_root))

        # 2. 3_fixed_pages と progress.json の削除
        if work_base_dir is not None and work_base_dir.exists():
            fixed_dir = (work_base_dir / "3_fixed_pages").resolve()
            if fixed_dir not in protected and _safe_rmtree_preserving(fixed_dir, protected):
                removed.append(str(fixed_dir))

            progress_file = (work_base_dir / "progress.json").resolve()
            if progress_file.exists() and progress_file not in protected:
                try:
                    progress_file.unlink()
                    removed.append(str(progress_file))
                except OSError:
                    pass

        # 3. ファイル選択時の一時ステージングフォルダ（_selected_images）の削除
        if img_str:
            try:
                img_path = Path(img_str).resolve()
                staging_dir = (
                    img_path
                    if img_path.name == SELECTED_STAGING_DIR_NAME
                    else (img_path / SELECTED_STAGING_DIR_NAME).resolve()
                )
                if staging_dir not in protected and _safe_rmtree_preserving(staging_dir, protected):
                    removed.append(str(staging_dir))
            except Exception:
                pass

        return removed

    def has_any_cleanup_target(
        final_out_file: Path | None = None,
        values_dict: dict[Any, Any] | None = None,
    ) -> bool:
        """削除対象となる作業用フォルダ・ファイルが存在するか確認する。"""
        protected = collect_protected_files(final_out_file, values_dict)
        if work_base_dir is not None:
            if (work_base_dir / "3_fixed_pages").exists():
                return True
            p_file = (work_base_dir / "progress.json").resolve()
            if p_file.exists() and p_file not in protected:
                return True

        try:
            img_str = ((values_dict or {}).get("-IMG_DIR-") or "").strip()
        except Exception:
            img_str = ""
        if img_str:
            try:
                img_path = Path(img_str).resolve()
                cache_root = get_auto_json_dir(img_path).parent
                if cache_root.exists():
                    return True
                staging_dir = (
                    img_path
                    if img_path.name == SELECTED_STAGING_DIR_NAME
                    else (img_path / SELECTED_STAGING_DIR_NAME)
                )
                if staging_dir.exists():
                    return True
            except Exception:
                pass

        return False

    def confirm_and_cleanup_on_finish(
        final_out_file: Path | None = None,
        values_dict: dict[Any, Any] | None = None,
    ) -> None:
        """終了時に作業用ファイル・フォルダ削除をYES/NOで確認し、はいなら削除する。"""
        if not has_any_cleanup_target(final_out_file, values_dict):
            return

        choice = eg.popup_yes_no(
            "作業データを削除します。削除後は、このOCR作業を再開できなくなります。\n"
            "校正結果を保存したことを確認してください。\n\n"
            "作業用ファイル・フォルダを削除しますか？",
            title="作業ファイルの削除確認",
        )
        ans = str(choice or "").lower()
        if ans in ("yes", "y", "true", "1", "はい"):
            removed = cleanup_session_work_files(final_out_file, values_dict)
            if removed:
                window["-SAVE_STATUS-"].update("作業用ファイル・フォルダを削除しました（完成テキストは保持済み）。")
            else:
                window["-SAVE_STATUS-"].update("削除対象の作業用ファイルはありませんでした。")
        else:
            window["-SAVE_STATUS-"].update("作業用ファイル・フォルダを残しました（再開可能です）。")

    def save_current_page_and_progress(custom_out_file: Path | None = None) -> Path | None:
        if not pages_data or work_base_dir is None:
            return None
        page = pages_data[current_page_idx]

        with open(page["work_json_path"], "w", encoding="utf-8") as f:
            json.dump(page["items"], f, ensure_ascii=False, indent=2)

        with open(page["fixed_txt_path"], "w", encoding="utf-8") as f:
            f.write(build_page_text(page["items"]))

        progress_file = work_base_dir / "progress.json"
        final_output_file = custom_out_file or output_txt_path or (work_base_dir / DEFAULT_OUTPUT_FILE_NAME)
        final_output_file.parent.mkdir(parents=True, exist_ok=True)

        with open(progress_file, "w", encoding="utf-8") as f:
            json.dump({"page_idx": current_page_idx, "line_idx": current_line_idx}, f, ensure_ascii=False)

        # ページ内は join_next の指定に従い、ページ間には必ず改行を入れる。
        page_texts = [build_page_text(p["items"]) for p in pages_data]
        with open(final_output_file, "w", encoding="utf-8") as f:
            f.write("\n".join(page_texts))

        return final_output_file

    def build_full_page_pil_image(page: dict[str, Any]) -> Image.Image:
        """ページ画像全体を読み込み、必要に応じて回転を適用して返す。"""
        src_path = Path(page.get("display_img_path") or page["img_path"])
        with Image.open(src_path) as raw_img:
            if page.get("display_img_path") and Path(page["display_img_path"]).exists():
                base = raw_img.convert("RGBA")
            else:
                oriented = normalize_orientation(
                    raw_img,
                    rotate_deg=current_rotate_deg,
                    exif_transpose=current_exif_transpose,
                )
                base = oriented.convert("RGBA")
        return base

    def build_pre_ocr_pil_image(src_path: Path, deg: int, exif_flag: bool) -> Image.Image:
        """OCR前確認用の画像を回転・EXIF補正して返す。"""
        with Image.open(src_path) as raw_img:
            oriented = normalize_orientation(raw_img, rotate_deg=deg, exif_transpose=exif_flag)
            return oriented.convert("RGBA")

    def get_image_max_box(win: Any) -> tuple[int, int]:
        """現在のウィンドウサイズから画像に使える最大幅・高さを算出する。"""
        win_size = get_tk_window_size(win)

        if win_size is None:
            return (920, 900)

        win_w, win_h = win_size

        max_w = max(220, win_w - 40)
        max_h = max(220, win_h - 110)

        return (max_w, max_h)

    def prepare_viewer_pil_and_fit(win: Any) -> tuple[Image.Image | None, bool]:
        """現在の表示対象PIL画像を準備し、新規読み込み時のみビューア比率を合わせる。"""
        nonlocal loaded_img_key, current_pil_img, pre_preview_key, pre_preview_pil
        if not pages_data:
            if pre_image_files and 0 <= pre_page_idx < len(pre_image_files):
                src_path = pre_image_files[pre_page_idx]
                deg = get_draft_rotation_for_idx(pre_page_idx)
                exif_flag = get_active_exif()
                cache_key = (str(src_path), deg, exif_flag)
                image_changed = pre_preview_key != cache_key or pre_preview_pil is None
                if image_changed:
                    pre_preview_pil = build_pre_ocr_pil_image(src_path, deg, exif_flag)
                    pre_preview_key = cache_key
                    fit_image_window_to_aspect(win, pre_preview_pil)
                return pre_preview_pil, image_changed
            return None, False

        page = pages_data[current_page_idx]
        cache_key = (current_page_idx, current_rotate_deg, current_exif_transpose)
        image_changed = loaded_img_key != cache_key or current_pil_img is None
        if image_changed:
            current_pil_img = build_full_page_pil_image(page)
            loaded_img_key = cache_key
            fit_image_window_to_aspect(win, current_pil_img)
        return current_pil_img, image_changed

    def get_full_highlighted_png_bytes(
        win: Any,
        max_box: tuple[int, int] = (720, 840),
    ) -> bytes:
        base_pil, _ = prepare_viewer_pil_and_fit(win)
        actual_max_box = get_image_max_box(win) if win is not None else max_box

        if not pages_data:
            if base_pil is not None:
                display_img = ImageOps.contain(
                    base_pil.copy(),
                    actual_max_box,
                    method=Image.Resampling.LANCZOS,
                )
                bio = io.BytesIO()
                display_img.save(bio, format="PNG")
                return bio.getvalue()

            blank = Image.new("RGBA", (actual_max_box[0], actual_max_box[1]), (245, 245, 245, 255))
            blank.thumbnail(actual_max_box)
            bio = io.BytesIO()
            blank.save(bio, format="PNG")
            return bio.getvalue()

        page = pages_data[current_page_idx]
        items = page["items"]
        display_img = base_pil.copy() if base_pil is not None else Image.new("RGBA", actual_max_box, (245, 245, 245, 255))

        # 現在選択中の「1行」をハイライト表示
        if items and 0 <= current_line_idx < len(items):
            item = items[current_line_idx]
            polygon = parse_polygon(item.get("bbox"))
            if polygon:
                overlay = Image.new("RGBA", display_img.size, (255, 255, 255, 0))
                draw = ImageDraw.Draw(overlay)
                draw.polygon(polygon, fill=(255, 230, 0, 110))
                draw.line(polygon + [polygon[0]], fill=(230, 20, 20, 255), width=2)
                display_img = Image.alpha_composite(display_img, overlay)

        display_img = ImageOps.contain(
            display_img,
            actual_max_box,
            method=Image.Resampling.LANCZOS,
        )
        bio = io.BytesIO()
        display_img.save(bio, format="PNG")
        return bio.getvalue()

    def ensure_image_window(open_if_missing: bool = True) -> Any:
        nonlocal img_window, last_img_win_size
        if img_window is not None:
            try:
                if not img_window.is_alive():
                    close_image_window_safely()
            except Exception:
                close_image_window_safely()
        if img_window is None and open_if_missing:
            img_window = create_image_window()
            last_img_win_size = get_tk_window_size(img_window)
        return img_window

    def refresh_image_window(open_if_missing: bool = False) -> None:
        nonlocal last_img_win_size, pending_resize_since
        win = ensure_image_window(open_if_missing=open_if_missing)
        if win is None:
            return
        try:
            if not win.is_alive():
                close_image_window_safely()
                return
            max_box = get_image_max_box(win)
            png_bytes = get_full_highlighted_png_bytes(win, max_box=max_box)
            if pages_data:
                page = pages_data[current_page_idx]
                total_lines = len(page["items"])
                line_info = f"行 {current_line_idx + 1} / {total_lines}" if total_lines else "行なし"
                rot_note = f"  [回転: {current_rotate_deg}°]" if current_rotate_deg else ""
                win["-IMG_TITLE-"].update(
                    f"【ページ {current_page_idx + 1} / {len(pages_data)}】 {page['img_path'].name}  （{line_info}）{rot_note}"
                )
            elif pre_image_files and 0 <= pre_page_idx < len(pre_image_files):
                draft_deg = get_draft_rotation_for_idx(pre_page_idx)
                saved_deg = get_saved_rotation_for_idx(pre_page_idx)
                dirty_note = f" / 未保存(保存済:{saved_deg}°)" if draft_deg != saved_deg else ""
                win["-IMG_TITLE-"].update(
                    f"【OCR前確認 {pre_page_idx + 1} / {len(pre_image_files)}】 {pre_image_files[pre_page_idx].name}  [回転: {draft_deg}°{dirty_note}]"
                )
            else:
                win["-IMG_TITLE-"].update("OCR対象ページ（画像全体）")
            win["-IMG_VIEW-"].update(data=png_bytes)
            win.refresh()
            current_sz = get_tk_window_size(win)
            if current_sz is not None:
                last_img_win_size = current_sz
            pending_resize_since = None
        except Exception:
            close_image_window_safely()

    def get_tk_parent() -> tk.Misc:
        """TkEasyGUIウィンドウからToplevelの親にできるTkウィジェットを取得する。"""
        for attr in ("root", "TKFrame", "window"):
            candidate = getattr(window, attr, None)
            if isinstance(candidate, tk.Misc):
                return candidate
        raise RuntimeError("プレビューの親ウィンドウを取得できません。")

    def refresh_vertical_preview() -> None:
        """編集中の文字列・連結設定を含めてプレビューを更新する。"""
        if vertical_preview is None or not vertical_preview.is_open:
            return

        if not pages_data:
            vertical_preview.update([], -1, page_label="ページ未読み込み")
            return

        page = pages_data[current_page_idx]
        live_text: str | None = None
        live_join: bool | None = None

        if page["items"] and 0 <= current_line_idx < len(page["items"]):
            try:
                live_text = window["-INPUT-"].widget.get("1.0", "end-1c")
            except Exception:
                live_text = str(page["items"][current_line_idx].get("text", ""))

            try:
                live_join = bool(window["-JOIN_NEXT-"].get())
            except Exception:
                live_join = bool(page["items"][current_line_idx].get("join_next", False))

        page_label = (
            f"ページ {current_page_idx + 1}/{len(pages_data)}"
            f" — {page['img_path'].name}"
        )
        vertical_preview.update(
            page["items"],
            current_line_idx,
            current_text=live_text,
            current_join_next=live_join,
            page_label=page_label,
        )

    def open_vertical_preview() -> None:
        nonlocal vertical_preview
        if vertical_preview is None or not vertical_preview.is_open:
            vertical_preview = VerticalPreview(
                get_tk_parent(),
                font_family=EDITOR_FONT_FAMILY,
                font_size=11,
            )
        refresh_vertical_preview()
        if vertical_preview.is_open:
            preview_window = vertical_preview.window
            if preview_window is not None:
                try:
                    preview_window.lift()
                except Exception:
                    pass

    def load_session(
        img_dir: Path,
        json_dir: Path,
        base_dir: Path,
        out_file: Path,
        rotate_deg: int = 0,
        exif_transpose: bool = True,
        page_rotations: list[int] | None = None,
    ) -> None:
        nonlocal pages_data, current_page_idx, current_line_idx, loaded_img_key, current_pil_img, work_base_dir, output_txt_path
        work_base_dir = base_dir
        output_txt_path = out_file
        pages_data = load_pages_data(
            img_dir,
            json_dir,
            base_dir,
            rotate_deg=rotate_deg,
            exif_transpose=exif_transpose,
            page_rotations=page_rotations,
        )
        current_page_idx = 0
        current_line_idx = 0
        loaded_img_key = None
        current_pil_img = None

        progress_file = base_dir / "progress.json"
        if progress_file.exists():
            with open(progress_file, "r", encoding="utf-8") as f:
                prog = json.load(f)
                p_idx = prog.get("page_idx", 0)
                l_idx = prog.get("line_idx", 0)
                if isinstance(p_idx, int) and 0 <= p_idx < len(pages_data):
                    current_page_idx = p_idx
                    items_count = len(pages_data[p_idx]["items"])
                    if isinstance(l_idx, int) and 0 <= l_idx < items_count:
                        current_line_idx = l_idx

    def focus_input_safely() -> None:
        try:
            input_elem = window["-INPUT-"]
            if hasattr(input_elem, "widget") and hasattr(input_elem.widget, "focus_set"):
                input_elem.widget.focus_set()
        except Exception:
            pass

    def update_rotate_label() -> None:
        deg = get_draft_rotation_for_idx(pre_page_idx) if pre_image_files else current_rotate_deg
        window["-ROTATE_LABEL-"].update(f"回転: {deg}°")
        update_pre_controls_label()

    def update_view(open_img_win: bool = False) -> None:
        nonlocal current_line_idx
        window["-SAVE_STATUS-"].update("")
        update_rotate_label()
        if not pages_data:
            if pre_image_files:
                window["-STATUS-"].update(
                    f"OCR前確認（{len(pre_image_files)}枚）: 向きを確認し、「回転を保存」後に「OCR実行」を押してください。"
                )
            else:
                window["-STATUS-"].update("画像フォルダまたは画像ファイルを選び、「OCR実行」を押してください。")
            window["-INPUT-"].update("")
            refresh_image_window(open_if_missing=open_img_win)
            return

        page = pages_data[current_page_idx]
        items = page["items"]
        if items:
            current_line_idx = max(0, min(current_line_idx, len(items) - 1))
            item = items[current_line_idx]
            window["-STATUS-"].update(
                f"【ページ {current_page_idx + 1} / {len(pages_data)}】 ファイル: {page['img_path'].name}  ｜  行: {current_line_idx + 1} / {len(items)}"
            )
            window["-INPUT-"].update(str(item.get("text", "")))
            can_join_next = current_line_idx < len(items) - 1
            window["-JOIN_NEXT-"].update(
                value=bool(item.get("join_next", False)),
                disabled=not can_join_next,
            )
        else:
            current_line_idx = 0
            window["-STATUS-"].update(
                f"【ページ {current_page_idx + 1} / {len(pages_data)}】 {page['img_path'].name} （行なし）"
            )
            window["-INPUT-"].update("")
            window["-JOIN_NEXT-"].update(value=False, disabled=True)

        refresh_image_window(open_if_missing=open_img_win)
        refresh_vertical_preview()
        focus_input_safely()

    def set_ocr_running_state(is_running: bool) -> None:
        window["-RUN_OCR-"].update(disabled=is_running)
        window["-LOAD_ONLY-"].update(disabled=is_running)
        window["-BROWSE_FOLDER-"].update(disabled=is_running)
        window["-BROWSE_FILES-"].update(disabled=is_running)
        window["-BROWSE_OUT-"].update(disabled=is_running)
        window["-ROTATE_BTN-"].update(disabled=is_running)
        window["-RESET_ROT-"].update(
            disabled=is_running or not pre_image_files or get_draft_rotation_for_idx(pre_page_idx) == 0
        )
        window["-SAVE_ROT-"].update(disabled=is_running or not has_unsaved_rotations())
        window["-PRE_PREV-"].update(disabled=is_running or not pre_image_files or pre_page_idx <= 0)
        window["-PRE_NEXT-"].update(disabled=is_running or not pre_image_files or pre_page_idx >= len(pre_image_files) - 1)
        window["-EXIF_AUTO-"].update(disabled=is_running)
        window["-CANCEL_OCR-"].update(disabled=not is_running)
        window["-EXIT-"].update(disabled=is_running)
        window["-DELETE_WORK-"].update(disabled=is_running)

    def ocr_worker(
        img_dir: Path,
        json_dir: Path,
        base_dir: Path,
        out_file: Path,
        rotate_deg: int,
        exif_transpose: bool,
        page_rotations: list[int] | None,
        stop_event: threading.Event,
    ) -> None:
        try:
            def on_progress(msg: str) -> None:
                progress_queue.put(("log", msg))

            actual_json_dir, _ = run_ocr_for_folder(
                img_dir,
                json_dir=json_dir,
                skip_existing=True,
                rotate_deg=rotate_deg,
                exif_transpose=exif_transpose,
                page_rotations=page_rotations,
                on_progress=on_progress,
                cancel_event=stop_event,
            )

            if stop_event.is_set():
                progress_queue.put(("cancelled", actual_json_dir))
            else:
                progress_queue.put(
                    (
                        "done",
                        (img_dir, actual_json_dir, base_dir, out_file, rotate_deg, exif_transpose, page_rotations),
                    )
                )
        except Exception as exc:
            progress_queue.put(("error", str(exc)))

    layout = [
        [eg.Text("", key="-STATUS-", font=(UI_FONT_FAMILY, 10, "bold"), text_color="#1A5276")],
        [
            eg.Text("画像:", font=(UI_FONT_FAMILY, 10)),
            eg.Input("", key="-IMG_DIR-", font=(UI_FONT_FAMILY, 10), size=(24, 1)),
            eg.Button("フォルダ選択", key="-BROWSE_FOLDER-", font=(UI_FONT_FAMILY, 10)),
            eg.Button("ファイル選択", key="-BROWSE_FILES-", font=(UI_FONT_FAMILY, 10)),
        ],
        [
            eg.Text("保存:", font=(UI_FONT_FAMILY, 10)),
            eg.Input("", key="-OUT_FILE-", font=(UI_FONT_FAMILY, 10), size=(34, 1)),
            eg.Button("保存先変更", key="-BROWSE_OUT-", font=(UI_FONT_FAMILY, 10)),
        ],
        [
            eg.Checkbox("EXIF自動正立", key="-EXIF_AUTO-", default=True, font=(UI_FONT_FAMILY, 10)),
            eg.Button("◀ 前画像", key="-PRE_PREV-", font=(UI_FONT_FAMILY, 10), disabled=True),
            eg.Button("次画像 ▶", key="-PRE_NEXT-", font=(UI_FONT_FAMILY, 10), disabled=True),
            eg.Button("↻ 90°回転", key="-ROTATE_BTN-", font=(UI_FONT_FAMILY, 10)),
            eg.Button("0°に戻す", key="-RESET_ROT-", font=(UI_FONT_FAMILY, 10), disabled=True),
            eg.Button("回転を保存", key="-SAVE_ROT-", font=(UI_FONT_FAMILY, 10, "bold"), background_color="#FCF3CF", disabled=True),
            eg.Text("回転: 0°", key="-ROTATE_LABEL-", font=(UI_FONT_FAMILY, 10, "bold"), text_color="#1F618D"),
        ],
        [
            eg.Text("確認画像: 0/0 (0°)", key="-PRE_LABEL-", font=(UI_FONT_FAMILY, 9), text_color="#1F618D", expand_x=True),
        ],
        [
            eg.Button("OCR実行", key="-RUN_OCR-", font=(UI_FONT_FAMILY, 10, "bold"), background_color="#AED6F1"),
            eg.Button("OCR中断", key="-CANCEL_OCR-", font=(UI_FONT_FAMILY, 10), disabled=True, text_color="#C0392B"),
            eg.Button("再開", key="-LOAD_ONLY-", font=(UI_FONT_FAMILY, 10)),
        ],
        [
            eg.Text(
                "プレビュー・表示",
                font=(UI_FONT_FAMILY, 10, "bold"),
                text_color="#1A5276",
            )
        ],
        [
            eg.Button("画像表示", key="-SHOW_IMG_WIN-", font=(UI_FONT_FAMILY, 10)),
            eg.Button("プレビュー", key="-SHOW_VERTICAL-", font=(UI_FONT_FAMILY, 10)),
        ],
        [eg.Text("", key="-OCR_LOG-", font=(UI_FONT_FAMILY, 9), text_color="#2E4053", size=(48, 1))],
        [eg.HSeparator()],
        [
            eg.Text(
                "テキスト校正",
                font=(UI_FONT_FAMILY, 10, "bold"),
                text_color="#1A5276",
            )
        ],
        [
            eg.Text(
                "一行ずつ表示（該当行を画像と比較できます／折り返し表示は改行ではありません／改行等はプレビューで確認してください）",
                font=(UI_FONT_FAMILY, 9, "bold"),
                text_color="#5D6D7E",
            )
        ],
        [
            eg.Multiline(
                "",
                key="-INPUT-",
                font=(EDITOR_FONT_FAMILY, 12),
                size=(50, 3),
                background_color="#FFFDF0",
                expand_x=True,
                expand_y=False,
            )
        ],
        [
            eg.Text(
                "※スペース入力などで表示がズレたり折り返して見えたりした場合は、「次へ →」→「← 前」で戻すと表示が整います。",
                font=(UI_FONT_FAMILY, 9),
                text_color="#5D6D7E",
            )
        ],
        [
            eg.Button("← 前", key="-PREV-", font=(UI_FONT_FAMILY, 10)),
            eg.Button("次へ →", key="-NEXT-", font=(UI_FONT_FAMILY, 10, "bold"), background_color="#D4EFDF"),
            eg.Button("修正を保存", key="-SAVE-", font=(UI_FONT_FAMILY, 10, "bold"), background_color="#D6EAF8"),
            eg.Button("行削除", key="-DEL-", font=(UI_FONT_FAMILY, 10), text_color="#C0392B"),
        ],
        [
            eg.Checkbox(
                "次の行と連結する（チェックすると、現在の行と次の行を改行せずに連結します）",
                default=False,
                key="-JOIN_NEXT-",
                font=(UI_FONT_FAMILY, 10),
            )
        ],
        
        [
            eg.Push(),
            eg.Button("保存", key="-EXIT-", font=(UI_FONT_FAMILY, 10, "bold"),
                background_color="#D6EAF8"),
            eg.Button("作業データ削除", key="-DELETE_WORK-", font=(UI_FONT_FAMILY, 10),
                text_color="#C0392B"),
        ],
        [
            eg.Push(),
            eg.Text(
                "＊OCRを中断する場合も「保存」ボタンを押してください。",
                font=(UI_FONT_FAMILY, 9),
                text_color="#5D6D7E",
            )
        ],
        [
            eg.Text("", key="-SAVE_STATUS-", font=(UI_FONT_FAMILY, 9),
                    text_color="#2471A3", expand_x=True),
        ],
    ]

    window = eg.Window(
        "NDLOCR-Lite＆テキスト校正支援ツール",
        layout=layout,
        finalize=True,
        resizable=True,
    )
    try:
        input_tk = window["-INPUT-"].widget

        # 校正欄の配色を固定し、macOSの外観設定に左右されないようにする。
        input_tk.configure(
            wrap="char",
            background="#FFFDF0",       # 背景：クリーム色
            foreground="#222222",      # 文字：濃いグレー
            insertbackground="#222222",  # 入力カーソル
            selectbackground="#356A9A",  # 選択範囲
            selectforeground="#FFFFFF",  # 選択中の文字
        )

        def _on_key_release(_event: Any = None) -> None:
            try:
                input_tk.after(15, lambda: reset_input_scroll_to_top(input_tk))
            except Exception:
                reset_input_scroll_to_top(input_tk)

        input_tk.bind("<KeyRelease>", _on_key_release, add="+")
        input_tk.bind(
            "<KeyRelease>",
            lambda _event=None: input_tk.after(35, refresh_vertical_preview),
            add="+",
        )
        join_widget = window["-JOIN_NEXT-"].widget
        join_widget.bind(
            "<ButtonRelease-1>",
            lambda _event=None: input_tk.after(35, refresh_vertical_preview),
            add="+",
        )
        join_widget.bind(
            "<KeyRelease-space>",
            lambda _event=None: input_tk.after(35, refresh_vertical_preview),
            add="+",
        )
    except Exception:
        pass
    update_view(open_img_win=False)

    while window.is_alive():
        event, values = window.read(timeout=100)

        # サブウィンドウ（画像ビューア）のイベント確認とマウスリサイズ追従
        if img_window is not None:
            try:
                if not img_window.is_alive():
                    close_image_window_safely()
                else:
                    sub_event, _ = img_window.read(timeout=1)
                    if sub_event in (None, eg.WIN_CLOSED) or not img_window.is_alive():
                        close_image_window_safely()
                    else:
                        now_sz = get_tk_window_size(img_window)
                        if now_sz is not None and now_sz != last_img_win_size:
                            last_img_win_size = now_sz
                            pending_resize_since = time.monotonic()

                        if pending_resize_since is not None and (time.monotonic() - pending_resize_since) >= 0.08:
                            refresh_image_window(open_if_missing=False)
            except Exception:
                close_image_window_safely()

        while not progress_queue.empty():
            kind, payload = progress_queue.get_nowait()
            if kind == "log":
                window["-OCR_LOG-"].update(str(payload))
            elif kind == "done":
                set_ocr_running_state(False)
                window["-OCR_LOG-"].update("OCR完了")
                done_img_dir, done_json_dir, done_base_dir, done_out_file, done_rot, done_exif, done_page_rots = payload
                try:
                    load_session(
                        done_img_dir,
                        done_json_dir,
                        done_base_dir,
                        done_out_file,
                        rotate_deg=done_rot,
                        exif_transpose=done_exif,
                        page_rotations=done_page_rots,
                    )
                    update_view(open_img_win=True)
                    eg.popup_info(f"OCRが完了し、校正画面に読み込みました。\n保存先: {done_out_file}")
                except Exception as exc:
                    eg.popup_error(f"OCR後の読み込みエラー:\n{exc}")
            elif kind == "cancelled":
                set_ocr_running_state(False)
                window["-OCR_LOG-"].update("OCRを中断しました（完了分は保持されています）")
                eg.popup_info("OCR処理を中断しました。\n処理済みのページは次回実行時にスキップされます。")
            elif kind == "error":
                set_ocr_running_state(False)
                window["-OCR_LOG-"].update("OCRエラー")
                eg.popup_error(f"OCR処理中にエラーが発生しました:\n{payload}")

        if event is None or "TIMEOUT" in str(event):
            continue

        if event == "-BROWSE_FOLDER-":
            folder = eg.popup_get_folder("OCR対象の画像フォルダを選択してください")
            if folder:
                if not confirm_switch_if_session_active(values):
                    continue
                folder_path = Path(folder).resolve()
                if folder_path.name == SELECTED_STAGING_DIR_NAME:
                    eg.popup_info(
                        f"「{SELECTED_STAGING_DIR_NAME}」はファイル選択時の一時作業フォルダです。\n"
                        "この中の画像を対象として読み込みます。"
                    )
                reset_loaded_session_state(clear_output=True)
                window["-IMG_DIR-"].update(str(folder_path))
                window["-OUT_FILE-"].update(str(default_output_file_for_image_dir(folder_path)))
                sync_pre_ocr_images(str(folder_path), reset_angles=True)
                pre_page_idx = 0
                update_view(open_img_win=True)
                if vertical_preview is not None and vertical_preview.is_open:
                    refresh_vertical_preview()

        elif event == "-BROWSE_FILES-":
            selected_files = select_image_files_dialog()
            if selected_files:
                if not confirm_switch_if_session_active(values):
                    continue
                reset_loaded_session_state(clear_output=True)
                base_parent = selected_files[0].resolve().parent
                staging_dir = base_parent / SELECTED_STAGING_DIR_NAME
                prepare_staging_dir_for_files(selected_files, staging_dir)

                window["-IMG_DIR-"].update(str(staging_dir))
                window["-OUT_FILE-"].update(str(base_parent / DEFAULT_OUTPUT_FILE_NAME))
                sync_pre_ocr_images(str(staging_dir), reset_angles=True)
                pre_page_idx = 0
                update_view(open_img_win=True)
                if vertical_preview is not None and vertical_preview.is_open:
                    refresh_vertical_preview()

        elif event == "-BROWSE_OUT-":
            initial_path = ((values or {}).get("-OUT_FILE-") or "").strip()
            selected_save = eg.popup_get_file(
                "校正結果テキストの保存先を指定してください",
                save_as=True,
                default_path=initial_path or DEFAULT_OUTPUT_FILE_NAME,
                file_types=[("テキストファイル", "*.txt"), ("すべてのファイル", "*.*")],
            )
            if selected_save:
                window["-OUT_FILE-"].update(selected_save)

        elif event == "-EXIF_AUTO-":
            pre_preview_key = None
            pre_preview_pil = None
            loaded_img_key = None
            current_pil_img = None
            update_rotate_label()
            if img_window is not None:
                refresh_image_window(open_if_missing=False)

        elif event == "-PRE_PREV-":
            if pre_image_files and pre_page_idx > 0:
                pre_page_idx -= 1
                pre_preview_key = None
                pre_preview_pil = None
                update_rotate_label()
                refresh_image_window(open_if_missing=True)

        elif event == "-PRE_NEXT-":
            if pre_image_files and pre_page_idx < len(pre_image_files) - 1:
                pre_page_idx += 1
                pre_preview_key = None
                pre_preview_pil = None
                update_rotate_label()
                refresh_image_window(open_if_missing=True)

        elif event == "-ROTATE_BTN-":
            if not pages_data and pre_image_files and 0 <= pre_page_idx < len(pre_image_files):
                cur_deg = get_draft_rotation_for_idx(pre_page_idx)
                next_idx = (ROTATE_STEPS.index(cur_deg) + 1) % len(ROTATE_STEPS) if cur_deg in ROTATE_STEPS else 1
                draft_rotations[pre_page_idx] = ROTATE_STEPS[next_idx]
                pre_preview_key = None
                pre_preview_pil = None
                update_rotate_label()
                refresh_image_window(open_if_missing=True)
            else:
                next_idx = (ROTATE_STEPS.index(current_rotate_deg) + 1) % len(ROTATE_STEPS) if current_rotate_deg in ROTATE_STEPS else 1
                current_rotate_deg = ROTATE_STEPS[next_idx]
                loaded_img_key = None
                current_pil_img = None
                update_rotate_label()
                if pages_data:
                    for p in pages_data:
                        p["display_img_path"] = None
                refresh_image_window(open_if_missing=True)

        elif event == "-RESET_ROT-":
            if not pages_data and pre_image_files and 0 <= pre_page_idx < len(pre_image_files):
                draft_rotations[pre_page_idx] = 0
                pre_preview_key = None
                pre_preview_pil = None
                update_rotate_label()
                refresh_image_window(open_if_missing=True)

        elif event == "-SAVE_ROT-":
            if pre_image_files:
                save_draft_rotations()
                update_rotate_label()
                refresh_image_window(open_if_missing=False)
                window["-OCR_LOG-"].update("回転角度を保存しました。")

        elif event == "-SHOW_VERTICAL-":
            try:
                open_vertical_preview()
            except Exception as exc:
                eg.popup_error(f"プレビューを開けませんでした。\n{exc}")

        elif event == "-SHOW_IMG_WIN-":
            if not pages_data and not pre_image_files:
                cur_img_dir = ((values or {}).get("-IMG_DIR-") or "").strip()
                if cur_img_dir:
                    sync_pre_ocr_images(cur_img_dir, reset_angles=False)
            update_rotate_label()
            refresh_image_window(open_if_missing=True)

        elif event == "-RUN_OCR-" and (ocr_thread is None or not ocr_thread.is_alive()):
            try:
                img_dir, json_dir, base_dir, out_file = resolve_targets(values)
                if not pre_image_files or len(pre_image_files) != len(collect_images(img_dir)):
                    sync_pre_ocr_images(str(img_dir), reset_angles=False)

                if has_unsaved_rotations():
                    choice = eg.popup_yes_no(
                        "未保存の回転変更があります。\n変更した回転角度を保存してからOCRを実行しますか？\n\n"
                        "「はい」: 回転を保存してOCR実行\n「いいえ」: 保存済みの回転角度のままOCR実行",
                        title="未保存の回転確認",
                    )
                    ans = str(choice or "").lower()
                    if ans in ("yes", "y", "true", "1", "はい"):
                        save_draft_rotations()
                        update_rotate_label()
                    elif ans not in ("no", "n", "false", "0", "いいえ"):
                        window["-OCR_LOG-"].update("OCR実行をキャンセルしました。")
                        continue

                page_rots = list(saved_rotations) if saved_rotations else None
                exif_transpose = bool((values or {}).get("-EXIF_AUTO-", True))
                current_exif_transpose = exif_transpose
                window["-OUT_FILE-"].update(str(out_file))
                cancel_event.clear()
                set_ocr_running_state(True)
                window["-OCR_LOG-"].update("OCRを開始しています...")

                ocr_thread = threading.Thread(
                    target=ocr_worker,
                    args=(
                        img_dir,
                        json_dir,
                        base_dir,
                        out_file,
                        current_rotate_deg,
                        exif_transpose,
                        page_rots,
                        cancel_event,
                    ),
                    daemon=True,
                )
                ocr_thread.start()
            except Exception as e:
                set_ocr_running_state(False)
                window["-OCR_LOG-"].update("OCRエラー")
                eg.popup_error(f"処理中にエラーが発生しました:\n{e}")

        elif event == "-CANCEL_OCR-" and (ocr_thread is not None and ocr_thread.is_alive()):
            cancel_event.set()
            window["-CANCEL_OCR-"].update(disabled=True)
            window["-OCR_LOG-"].update("現在のページ完了後に中断します...")

        elif event == "-LOAD_ONLY-":
            try:
                img_dir, json_dir, base_dir, out_file = resolve_targets(values)
                if not pre_image_files or len(pre_image_files) != len(collect_images(img_dir)):
                    sync_pre_ocr_images(str(img_dir), reset_angles=False)
                page_rots = list(saved_rotations) if saved_rotations else None
                exif_transpose = bool((values or {}).get("-EXIF_AUTO-", True))
                current_exif_transpose = exif_transpose
                window["-OUT_FILE-"].update(str(out_file))
                load_session(
                    img_dir,
                    json_dir,
                    base_dir,
                    out_file,
                    rotate_deg=current_rotate_deg,
                    exif_transpose=exif_transpose,
                    page_rotations=page_rots,
                )
                update_view(open_img_win=True)
            except Exception as e:
                eg.popup_error(f"読み込みエラー:\n{e}")

        
        elif event == "-EXIT-":
            # 保存：校正内容と進捗を保存する。作業データは削除しない。
            if pages_data and values is not None:
                page = pages_data[current_page_idx]

                if page["items"]:
                    page["items"][current_line_idx]["text"] = values.get("-INPUT-", "")
                    page["items"][current_line_idx]["join_next"] = bool(
                        values.get("-JOIN_NEXT-", False)
                    )

                out_file_opt: Path | None = None
                if ((values or {}).get("-IMG_DIR-") or "").strip():
                    try:
                        _, _, _, out_file_opt = resolve_targets(values)
                    except Exception:
                        out_file_opt = output_txt_path

                saved_file = save_current_page_and_progress(out_file_opt)

                if saved_file:
                    window["-SAVE_STATUS-"].update(
                        "保存しました。作業データは保持されています。"
                    )
                else:
                    window["-SAVE_STATUS-"].update("保存できませんでした。")
            else:
                window["-SAVE_STATUS-"].update("保存する校正データがありません。")

        elif event == "-DELETE_WORK-":
            # 作業データ削除：保存は自動実行せず、確認後に削除する。
            if not has_any_cleanup_target(output_txt_path, values):
                window["-SAVE_STATUS-"].update(
                    "削除対象の作業用ファイルはありませんでした。"
                )
                continue

            choice = eg.popup_yes_no(
                "作業データを削除します。削除後は、このOCR作業を再開できなくなります。\n"
                "校正結果を先に保存ボタンで保存してください。\n\n"
                "作業用ファイル・フォルダを削除しますか？",
                title="作業ファイルの削除確認",
            )
            ans = str(choice or "").lower()

            if ans in ("yes", "y", "true", "1", "はい"):
                removed = cleanup_session_work_files(output_txt_path, values)

                if removed:
                    window["-SAVE_STATUS-"].update(
                        "作業用ファイル・フォルダを削除しました（完成テキストは保持済み）。"
                    )
                else:
                    window["-SAVE_STATUS-"].update(
                        "作業用ファイル・フォルダを削除できませんでした。"
                    )
            else:
                window["-SAVE_STATUS-"].update(
                    "作業用ファイル・フォルダを残しました（再開可能です）。"
                )


        elif event == eg.WIN_CLOSED:
            # 右上の ×：最後の修正を保存し、作業用データ削除を確認して終了
            if ocr_thread is not None and ocr_thread.is_alive():
                cancel_event.set()

            out_file_opt: Path | None = None
            if pages_data and values is not None:
                page = pages_data[current_page_idx]

                if page["items"]:
                    page["items"][current_line_idx]["text"] = values.get("-INPUT-", "")
                    page["items"][current_line_idx]["join_next"] = bool(values.get("-JOIN_NEXT-", False))

                if ((values or {}).get("-IMG_DIR-") or "").strip():
                    try:
                        _, _, _, out_file_opt = resolve_targets(values)
                    except Exception:
                        out_file_opt = output_txt_path

                save_current_page_and_progress(out_file_opt)

            #confirm_and_cleanup_on_finish(out_file_opt, values)

            if vertical_preview is not None:
                vertical_preview.close()
            break

        elif event == "-NEXT-":
            if not pages_data:
                continue
            page = pages_data[current_page_idx]
            if page["items"] and values is not None:
                page["items"][current_line_idx]["text"] = values.get("-INPUT-", "")
                page["items"][current_line_idx]["join_next"] = bool(values.get("-JOIN_NEXT-", False))
            saved_file = save_current_page_and_progress()

            if current_line_idx + 1 < len(page["items"]):
                current_line_idx += 1
                update_view(open_img_win=False)
            elif current_page_idx + 1 < len(pages_data):
                current_page_idx += 1
                current_line_idx = 0
                update_view(open_img_win=False)
            else:
                eg.popup_info(f"全 {len(pages_data)} ページの確認が完了しました！\n保存先: {saved_file}")

        elif event == "-SAVE-":
            if not pages_data:
                continue

            page = pages_data[current_page_idx]

            if page["items"] and values is not None:
                page["items"][current_line_idx]["text"] = values.get("-INPUT-", "")
                page["items"][current_line_idx]["join_next"] = bool(values.get("-JOIN_NEXT-", False))

            saved_file = save_current_page_and_progress()

            if saved_file:
                window["-SAVE_STATUS-"].update("保存しました")
            refresh_vertical_preview()

        elif event == "-PREV-":
            if not pages_data:
                continue
            page = pages_data[current_page_idx]
            if page["items"] and values is not None:
                page["items"][current_line_idx]["text"] = values.get("-INPUT-", "")
                page["items"][current_line_idx]["join_next"] = bool(values.get("-JOIN_NEXT-", False))
            save_current_page_and_progress()

            if current_line_idx > 0:
                current_line_idx -= 1
                update_view(open_img_win=False)
            elif current_page_idx > 0:
                current_page_idx -= 1
                current_line_idx = max(0, len(pages_data[current_page_idx]["items"]) - 1)
                update_view(open_img_win=False)

        elif event == "-DEL-":
            if not pages_data:
                continue
            page = pages_data[current_page_idx]
            if page["items"]:
                del page["items"][current_line_idx]
                if not page["items"]:
                    current_line_idx = 0
                elif current_line_idx >= len(page["items"]):
                    current_line_idx = len(page["items"]) - 1
                save_current_page_and_progress()
                update_view(open_img_win=False)

    close_image_window_safely()
    if vertical_preview is not None:
        vertical_preview.close()
    window.close()


if __name__ == "__main__":
    main()