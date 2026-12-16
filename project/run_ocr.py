import hashlib
import json
import re
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path

from PIL import Image, ImageOps

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".tif", ".tiff"}


def natural_key(path: Path) -> list[int | str]:
    return [int(text) if text.isdigit() else text.lower() for text in re.split(r"(\d+)", path.name)]


def collect_images(image_dir: Path) -> list[Path]:
    if not image_dir.exists() or not image_dir.is_dir():
        return []
    return sorted(
        [p for p in image_dir.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS],
        key=natural_key,
    )


def get_auto_json_dir(image_dir: Path, cache_root: Path | None = None) -> Path:
    """画像フォルダごとに一意な裏側用JSONフォルダパスを返す。"""
    resolved = image_dir.resolve()
    root = (cache_root or (Path(__file__).resolve().parent / ".ocr_json_cache")).resolve()
    digest = hashlib.md5(str(resolved).encode("utf-8")).hexdigest()[:10]
    safe_name = re.sub(r'[\\/:*?"<>|]+', "_", resolved.name) or "images"
    return root / f"{safe_name}_{digest}"


def normalize_orientation(img: Image.Image, rotate_deg: int = 0, exif_transpose: bool = True) -> Image.Image:
    """EXIFの向きを反映し、時計回りの追加回転（0/90/180/270度）を適用する。"""
    oriented = ImageOps.exif_transpose(img) if exif_transpose else img
    deg = rotate_deg % 360
    if deg == 90:
        return oriented.rotate(-90, expand=True)
    if deg == 180:
        return oriented.rotate(180, expand=True)
    if deg == 270:
        return oriented.rotate(-270, expand=True)
    return oriented


def prepare_oriented_images(
    image_dir: Path,
    json_dir: Path,
    rotate_deg: int = 0,
    exif_transpose: bool = True,
    page_rotations: list[int] | None = None,
    on_progress: Callable[[str], None] | None = None,
) -> tuple[Path, list[tuple[Path, Path]]]:
    """元画像を正立・回転補正してキャッシュに保存し、(元画像パス, 正立画像パス) のリストを返す。"""

    def log(msg: str) -> None:
        if on_progress:
            on_progress(msg)

    image_files = collect_images(image_dir)
    if not image_files:
        raise FileNotFoundError(f"画像フォルダに対象画像がありません:\n{image_dir}")

    oriented_dir = json_dir / "oriented_images"
    oriented_dir.mkdir(parents=True, exist_ok=True)

    state_file = oriented_dir / ".orient_state.json"
    prev_state: dict[str, object] = {}
    if state_file.exists():
        try:
            prev_state = json.loads(state_file.read_text(encoding="utf-8"))
        except Exception:
            prev_state = {}

    effective_rotations = [
        int(page_rotations[i]) % 360
        if page_rotations is not None and i < len(page_rotations)
        else int(rotate_deg) % 360
        for i in range(len(image_files))
    ]
    prev_rotations = prev_state.get("page_rotations")
    prev_exif = prev_state.get("exif_transpose")
    setting_changed = (prev_rotations != effective_rotations) or (prev_exif != bool(exif_transpose))

    pairs: list[tuple[Path, Path]] = []
    for idx, src_path in enumerate(image_files):
        deg = effective_rotations[idx]
        out_path = oriented_dir / f"{src_path.stem}.png"
        needs_build = (
            (not out_path.exists())
            or setting_changed
            or (src_path.stat().st_mtime > out_path.stat().st_mtime)
        )
        if needs_build:
            log(f"[{idx + 1}/{len(image_files)}] 画像の向きを補正中 ({deg}°): {src_path.name}")
            with Image.open(src_path) as raw_img:
                fixed_img = normalize_orientation(
                    raw_img,
                    rotate_deg=deg,
                    exif_transpose=exif_transpose,
                )
                fixed_img.save(out_path, format="PNG")
        pairs.append((src_path, out_path))

    state_file.write_text(
        json.dumps(
            {
                "exif_transpose": bool(exif_transpose),
                "page_rotations": effective_rotations,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    return oriented_dir, pairs


def resolve_ndlocr_command() -> str:
    """現在のPython環境またはPATHから ndlocr-lite 実行コマンドを解決する。"""
    py_dir = Path(sys.executable).parent
    candidates = [
        py_dir / "ndlocr-lite.exe",
        py_dir / "ndlocr-lite",
        py_dir / "Scripts" / "ndlocr-lite.exe",
        py_dir / "bin" / "ndlocr-lite",
    ]
    for cand in candidates:
        if cand.exists() and cand.is_file():
            return str(cand)

    which_cmd = shutil.which("ndlocr-lite")
    if which_cmd:
        return which_cmd

    raise FileNotFoundError(
        "ndlocr-lite コマンドが見つかりません。\n"
        "仮想環境（venv）内に ndlocr-lite がインストールされているか確認してください。"
    )


def run_ocr_for_folder(
    image_dir: Path,
    json_dir: Path | None = None,
    skip_existing: bool = True,
    rotate_deg: int = 0,
    exif_transpose: bool = True,
    page_rotations: list[int] | None = None,
    on_progress: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[Path, list[Path]]:
    """指定した画像フォルダの画像を正立補正してから OCR し、自動管理JSONフォルダへ保存する。"""

    def log(msg: str) -> None:
        if on_progress:
            on_progress(msg)
        else:
            print(msg)

    resolved_img_dir = image_dir.resolve()
    image_files = collect_images(resolved_img_dir)
    if not image_files:
        raise FileNotFoundError(f"画像フォルダに対象画像がありません:\n{resolved_img_dir}")

    target_json_dir = (json_dir or get_auto_json_dir(resolved_img_dir)).resolve()
    target_json_dir.mkdir(parents=True, exist_ok=True)

    ndlocr_cmd = resolve_ndlocr_command()

    _, image_pairs = prepare_oriented_images(
        resolved_img_dir,
        target_json_dir,
        rotate_deg=rotate_deg,
        exif_transpose=exif_transpose,
        page_rotations=page_rotations,
        on_progress=log,
    )

    log(f"合計 {len(image_pairs)} ページのOCR処理を開始します...")
    generated_jsons: list[Path] = []
    was_cancelled = False

    for idx, (orig_path, ocr_img_path) in enumerate(image_pairs, 1):
        if cancel_event is not None and cancel_event.is_set():
            log("OCR処理が中断されました。")
            was_cancelled = True
            break

        expected_json = target_json_dir / f"{orig_path.stem}.json"
        if skip_existing and expected_json.exists():
            log(f"[{idx}/{len(image_pairs)}] スキップ（処理済み）: {orig_path.name}")
            generated_jsons.append(expected_json)
            continue

        log(f"[{idx}/{len(image_pairs)}] OCR実行中: {orig_path.name}")
        cmd = [
            ndlocr_cmd,
            "--sourceimg",
            str(ocr_img_path),
            "--output",
            str(target_json_dir),
            "--json-only",
        ]
        subprocess.run(cmd, check=True)
        generated_jsons.append(expected_json)

    if not was_cancelled:
        log("全ページのOCR処理が完了しました！")
    return target_json_dir, generated_jsons


if __name__ == "__main__":
    import TkEasyGUI as eg

    img_sel = eg.popup_get_folder("OCR対象の画像フォルダを選択してください")
    if not img_sel:
        sys.exit(0)

    try:
        out_json_dir, _ = run_ocr_for_folder(Path(img_sel))
        eg.popup_info(f"OCR処理が完了しました。\n（内部JSON保存先: {out_json_dir}）")
    except Exception as e:
        eg.popup_error(f"OCRエラー:\n{e}")
        sys.exit(1)