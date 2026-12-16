"""プレビュー（読み取り専用）。

Tkinter の Canvas に文字を一字ずつ配置する簡易縦組み・横組み表示。
外部ライブラリには依存せず、既存の Tk/TkEasyGUI と共存する。
"""

from __future__ import annotations

from pathlib import Path
import tkinter as tk
from tkinter import font as tkfont
from typing import Any


# 縦書き用の約物字形が Unicode に用意されているものは、
# 対応する縦書き字形へ置き換えて表示する（縦書きモード時のみ使用）。
_VERTICAL_FORMS = {
    "，": "︐",
    "、": "︑",
    "．": "︒",
    "。": "︒",
    "：": "︓",
    "；": "︔",
    "！": "︕",
    "？": "︖",
    "（": "︵",
    "）": "︶",
    "［": "﹇",
    "］": "﹈",
    "｛": "︷",
    "｝": "︸",
    "〈": "︿",
    "〉": "﹀",
    "《": "︽",
    "》": "︾",
    "「": "﹁",
    "」": "﹂",
    "『": "﹃",
    "』": "﹄",
    "【": "︻",
    "】": "︼",
    "〔": "︹",
    "〕": "︺",
    "〖": "︗",
    "〗": "︘",
    "ー": "︱",
    "〜": "︴",
    "～": "︴",
    "…": "︙",
}

_DASH_CHARS = frozenset({
    "-",  # U+002D HYPHEN-MINUS（OCRでダッシュ誤認識される半角）
    "―",  # U+2015 HORIZONTAL BAR
    "—",  # U+2014 EM DASH
    "–",  # U+2013 EN DASH
    "─",  # U+2500 BOX DRAWINGS LIGHT HORIZONTAL
    "━",  # U+2501 BOX DRAWINGS HEAVY HORIZONTAL
    "－",  # U+FF0D FULLWIDTH HYPHEN-MINUS
})

_PROLONGED_AND_WAVE_CHARS = frozenset({
    "ー",  # U+30FC KATAKANA-HIRAGANA PROLONGED SOUND MARK（長音記号）
    "〜",  # U+301C WAVE DASH
    "～",  # U+FF5E FULLWIDTH TILDE
})

_PREVIEW_BUTTON_BG = "#AED6F1"

# 半角のみを対象とする記号・半角スペース・タブ（全角の！や？、ダッシュ類は含めない）
_PUNCT_FILE_NAME = "halfwidth_punct_chars.txt"

# ファイルが存在しない、または読み込めない場合のフォールバック
_DEFAULT_HALFWIDTH_PUNCT_CHARS = frozenset(
    ".,:;!?()[]{}<>/\\|`~@#$%^&*+=_\"' \t"
)


def _load_halfwidth_punct_chars(
    file_path: Path | None = None,
) -> frozenset[str]:
    """同じディレクトリのテキストファイルから半角記号セットを読み込む。"""
    target = file_path or (Path(__file__).resolve().parent / _PUNCT_FILE_NAME)
    try:
        content = target.read_text(encoding="utf-8")
    except OSError:
        return _DEFAULT_HALFWIDTH_PUNCT_CHARS

    chars: set[str] = set()
    for raw_line in content.splitlines():
        if raw_line.lstrip().startswith("##"):
            continue
        if not raw_line.strip():
            continue
        chars.update(raw_line)

    # ダッシュ類（_DASH_CHARS）は半角記号セットから除外し、ダッシュ色（エメラルド）を優先する
    chars -= set(_DASH_CHARS)
    return frozenset(chars) if chars else _DEFAULT_HALFWIDTH_PUNCT_CHARS


_HALFWIDTH_PUNCT_CHARS = _load_halfwidth_punct_chars()


def detect_writing_mode_from_items(items: list[dict[str, Any]]) -> str:
    """OCR行データの boundingBox 比率から縦書き('vertical')か横書き('horizontal')かを推定する。"""
    horizontal_score = 0
    vertical_score = 0

    for item in items:
        bbox = item.get("bbox")
        if not isinstance(bbox, list) or not bbox:
            continue

        xs: list[float] = []
        ys: list[float] = []

        if all(isinstance(pt, (list, tuple)) and len(pt) >= 2 for pt in bbox):
            for pt in bbox:
                try:
                    xs.append(float(pt[0]))
                    ys.append(float(pt[1]))
                except (TypeError, ValueError):
                    pass
        elif all(isinstance(v, (int, float)) for v in bbox) and len(bbox) >= 4:
            vals = [float(v) for v in bbox]
            xs = vals[0::2]
            ys = vals[1::2]

        if len(xs) >= 2 and len(ys) >= 2:
            w = max(xs) - min(xs)
            h = max(ys) - min(ys)
            if w > h * 1.15:
                horizontal_score += 1
            elif h > w * 1.15:
                vertical_score += 1

    if horizontal_score > vertical_score:
        return "horizontal"
    return "vertical"


class VerticalPreview:
    """ページ全体を右から左へ読む：縦書き（および横書き）で表示する Toplevel。"""

    def __init__(
        self,
        parent: tk.Misc,
        font_family: str = "TkDefaultFont",
        font_size: int = 11,
        writing_mode: str = "auto",
    ) -> None:
        self.parent = parent
        self.font_family = font_family or "TkDefaultFont"
        self.font_size = max(10, int(font_size))
        self._mode_preference: str = (
            writing_mode if writing_mode in ("auto", "vertical", "horizontal") else "auto"
        )
        self._resolved_mode: str = (
            self._mode_preference if self._mode_preference != "auto" else "vertical"
        )

        self.window: tk.Toplevel | None = tk.Toplevel(parent)
        self.window.title("プレビュー")
        self.window.geometry("760x680")
        self.window.minsize(360, 300)
        self.window.protocol("WM_DELETE_WINDOW", self.close)

        # 上部：表示方向切り替え（自動 / 縦書き / 横書き）
        self.toolbar = tk.Frame(self.window, background="#F4F6F7", padx=8, pady=4)
        self.toolbar.grid(row=0, column=0, columnspan=2, sticky="ew")

        tk.Label(
            self.toolbar,
            text="表示方向:",
            background="#F4F6F7",
            foreground="#2C3E50",
            font=(self.font_family, 9, "bold"),
        ).pack(side="left", padx=(0, 6))

        self._btn_auto = tk.Button(
            self.toolbar,
            text="自動",
            command=lambda: self.set_mode_preference("auto"),
            background=_PREVIEW_BUTTON_BG,
            activebackground=_PREVIEW_BUTTON_BG,
            font=(self.font_family, 9),
            padx=8,
            pady=1,
        )
        self._btn_auto.pack(side="left", padx=2)

        self._btn_vertical = tk.Button(
            self.toolbar,
            text="縦書き",
            command=lambda: self.set_mode_preference("vertical"),
            background=_PREVIEW_BUTTON_BG,
            activebackground=_PREVIEW_BUTTON_BG,
            font=(self.font_family, 9),
            padx=8,
            pady=1,
        )
        self._btn_vertical.pack(side="left", padx=2)

        self._btn_horizontal = tk.Button(
            self.toolbar,
            text="横書き",
            command=lambda: self.set_mode_preference("horizontal"),
            background=_PREVIEW_BUTTON_BG,
            activebackground=_PREVIEW_BUTTON_BG,
            font=(self.font_family, 9),
            padx=8,
            pady=1,
        )
        self._btn_horizontal.pack(side="left", padx=2)

        self._mode_status_var = tk.StringVar(value="")
        tk.Label(
            self.toolbar,
            textvariable=self._mode_status_var,
            background="#F4F6F7",
            foreground="#5D6D7E",
            font=(self.font_family, 9),
        ).pack(side="left", padx=(10, 0))

        self.canvas = tk.Canvas(
            self.window,
            background="#FFFEFA",
            highlightthickness=0,
            borderwidth=0,
        )
        self.h_scroll = tk.Scrollbar(
            self.window, orient="horizontal", command=self.canvas.xview
        )
        self.v_scroll = tk.Scrollbar(
            self.window, orient="vertical", command=self.canvas.yview
        )
        self.canvas.configure(
            xscrollcommand=self.h_scroll.set,
            yscrollcommand=self.v_scroll.set,
        )
        self.canvas.grid(row=1, column=0, sticky="nsew")
        self.v_scroll.grid(row=1, column=1, sticky="ns")
        self.h_scroll.grid(row=2, column=0, sticky="ew")
        self.window.rowconfigure(1, weight=1)
        self.window.columnconfigure(0, weight=1)

        self._font = tkfont.Font(
            root=self.window,
            family=self.font_family,
            size=self.font_size,
        )
        # 縦方向（文字間）は少し詰め、横方向（列間）はわずかに広げる。
        # 縦組みでは文字送りと列送りを別々に調整する。
        em_width = max(self._font.measure("国"), self.font_size)
        self._cell_w = em_width + 10
        self._cell_h = max(self.font_size + 4, int(round(self.font_size * 1.35)))

        self._items: list[dict[str, Any]] = []
        self._current_line_idx = -1
        self._current_text: str | None = None
        self._current_join_next: bool | None = None
        self._page_label = ""
        self._redraw_job: str | None = None
        self._last_canvas_size: tuple[int, int] = (0, 0)
        self._force_right_align = True

        self._update_mode_button_styles()
        self.canvas.bind("<Configure>", self._on_canvas_configure)
        self.window.lift()

    @property
    def is_open(self) -> bool:
        try:
            return self.window is not None and bool(self.window.winfo_exists())
        except tk.TclError:
            return False

    @property
    def writing_mode(self) -> str:
        """現在適用中の表示方向（'vertical' または 'horizontal'）。"""
        return self._resolved_mode

    def _update_mode_button_styles(self) -> None:
        buttons = {
            "auto": self._btn_auto,
            "vertical": self._btn_vertical,
            "horizontal": self._btn_horizontal,
        }
        for mode_key, btn in buttons.items():
            relief = "sunken" if mode_key == self._mode_preference else "raised"
            btn.configure(
                relief=relief,
                background=_PREVIEW_BUTTON_BG,
                activebackground=_PREVIEW_BUTTON_BG,
            )

        mode_jp = "横書き" if self._resolved_mode == "horizontal" else "縦書き"
        if self._mode_preference == "auto":
            self._mode_status_var.set(f"（自動判定: {mode_jp}）")
        else:
            self._mode_status_var.set(f"（手動指定: {mode_jp}）")

    def set_mode_preference(self, preference: str) -> None:
        """'auto' / 'vertical' / 'horizontal' を設定して再描画する。"""
        if preference not in ("auto", "vertical", "horizontal"):
            return
        self._mode_preference = preference
        self._resolve_writing_mode()
        self._update_mode_button_styles()
        self._force_right_align = True
        self._schedule_redraw()

    def _resolve_writing_mode(self) -> None:
        if self._mode_preference in ("vertical", "horizontal"):
            self._resolved_mode = self._mode_preference
        else:
            self._resolved_mode = detect_writing_mode_from_items(self._items)

    def update(
        self,
        items: list[dict[str, Any]],
        current_line_idx: int,
        current_text: str | None = None,
        current_join_next: bool | None = None,
        page_label: str = "",
    ) -> None:
        """表示内容を更新する。current_text は編集中の未保存文字列。"""
        if page_label != self._page_label:
            self._force_right_align = True
        self._items = items
        self._current_line_idx = current_line_idx
        self._current_text = current_text
        self._current_join_next = current_join_next
        self._page_label = page_label
        self._resolve_writing_mode()
        self._update_mode_button_styles()
        self._schedule_redraw()

    def close(self) -> None:
        win = self.window
        self.window = None
        if win is not None:
            try:
                win.destroy()
            except tk.TclError:
                pass

    def _on_canvas_configure(self, _event: tk.Event) -> None:
        self._schedule_redraw()

    def _schedule_redraw(self) -> None:
        if not self.is_open:
            return
        if self._redraw_job is not None:
            try:
                self.window.after_cancel(self._redraw_job)  # type: ignore[union-attr]
            except tk.TclError:
                pass
        try:
            self._redraw_job = self.window.after_idle(self._redraw)  # type: ignore[union-attr]
        except tk.TclError:
            self._redraw_job = None

    def _make_columns(self, max_rows: int) -> list[list[tuple[str, int]]]:
        """文字と元OCR行番号の対応を保ったまま縦列へ分割する。"""
        columns: list[list[tuple[str, int]]] = [[]]
        row_count = 0

        for item_idx, item in enumerate(self._items):
            if item_idx == self._current_line_idx and self._current_text is not None:
                text = self._current_text
            else:
                text = str(item.get("text", ""))

            for char in text:
                if char in ("\n", "\r"):
                    if char == "\r":
                        continue
                    columns.append([])
                    row_count = 0
                    continue

                if row_count >= max_rows:
                    columns.append([])
                    row_count = 0

                columns[-1].append((char, item_idx))
                row_count += 1

            if item_idx < len(self._items) - 1:
                if item_idx == self._current_line_idx and self._current_join_next is not None:
                    join_next = self._current_join_next
                else:
                    join_next = bool(item.get("join_next", False))
                if not join_next:
                    columns.append([])
                    row_count = 0

        return columns

    def _make_horizontal_lines(self, max_line_width: int) -> list[list[tuple[str, int]]]:
        """横書き用に、表示幅・改行・join_next を反映して折り返し行リストを作成する。"""
        lines: list[list[tuple[str, int]]] = [[]]
        current_w = 0.0
        avail_w = float(max(self._cell_w, max_line_width))

        for item_idx, item in enumerate(self._items):
            if item_idx == self._current_line_idx and self._current_text is not None:
                text = self._current_text
            else:
                text = str(item.get("text", ""))

            for char in text:
                if char == "\r":
                    continue
                if char == "\n":
                    lines.append([])
                    current_w = 0.0
                    continue

                glyph_w = float(max(self._font.measure(char), 6))
                if lines[-1] and (current_w + glyph_w > avail_w):
                    lines.append([])
                    current_w = 0.0

                lines[-1].append((char, item_idx))
                current_w += glyph_w

            if item_idx < len(self._items) - 1:
                if item_idx == self._current_line_idx and self._current_join_next is not None:
                    join_next = self._current_join_next
                else:
                    join_next = bool(item.get("join_next", False))
                if not join_next:
                    lines.append([])
                    current_w = 0.0

        return lines

    def _redraw_vertical(self, width: int, height: int, old_xview: float) -> None:
        """縦書き（右→左へ読む）の元の描画ロジック。"""
        margin_x = 30
        margin_y = 24
        max_rows = max(1, (height - margin_y * 2) // self._cell_h)
        columns = self._make_columns(max_rows)
        if not columns:
            columns = [[]]

        total_width = max(width, margin_x * 2 + len(columns) * self._cell_w)
        total_height = max(height, margin_y * 2 + max_rows * self._cell_h)
        self.canvas.delete("all")
        self.canvas.configure(
            scrollregion=(0, 0, total_width, total_height)
        )

        for col_idx, column in enumerate(columns):
            x = total_width - margin_x - self._cell_w / 2 - col_idx * self._cell_w
            for row_idx, (char, source_idx) in enumerate(column):
                y = margin_y + self._cell_h * row_idx + self._cell_h / 2
                display_char = _VERTICAL_FORMS.get(char, char)

                # 色の優先順位：
                # 1. ダッシュ：エメラルド色
                # 2. 波ダッシュ・半角チルダ：オレンジ色
                # 3. 半角スペース：ピンク色の点で表示
                # 4. その他の半角記号：赤色
                # 5. 現在編集中の行：青色
                if char in _DASH_CHARS:
                    fill = "#388E3C"
                elif char in ("〜", "～", "~"):
                    fill = "#E67E22"
                elif char == " ":
                    fill = "#FF4081"
                elif char in _HALFWIDTH_PUNCT_CHARS:
                    fill = "#C0392B"
                elif source_idx == self._current_line_idx:
                    fill = "#1565C0"
                else:
                    fill = "#111111"

                # 縦書き互換形やフォント字形の偏りを補正する横方向オフセット
                # （macOS 等で ！・？ は右寄り、〜・～ は左寄りになりやすいため調整）
                if char in ("！", "？"):
                    x_offset = -5
                elif char in ("〜", "～"):
                    x_offset = 5.5
                else:
                    x_offset = 0

                if char == " ":
                    # 半角スペースは文字の代わりに位置を示す小さな点を描く
                    r = 1.8
                    self.canvas.create_oval(
                        x - r, y - r, x + r, y + r,
                        fill="#FF4081",
                        outline="#FF4081",
                    )
                else:
                    self.canvas.create_text(
                        x + x_offset,
                        y,
                        text=display_char,
                        anchor="center",
                        font=self._font,
                        fill=fill,
                    )

        # ページ切替時は右端（先頭列）へ。編集中の再描画では閲覧位置を保つ。
        if self._force_right_align:
            self.canvas.xview_moveto(1.0)
            self._force_right_align = False
        else:
            self.canvas.xview_moveto(old_xview)

    def _redraw_horizontal(self, width: int, height: int, old_yview: float) -> None:
        """横書き（左→右、上→下、画面幅に応じて自動折り返し）の描画ロジック。"""
        margin_x = 24
        margin_y = 24
        line_height = max(self.font_size + 10, int(round(self.font_size * 1.65)))
        lines = self._make_horizontal_lines(width - margin_x * 2)
        if not lines:
            lines = [[]]

        total_width = max(width, margin_x * 2)
        total_height = max(height, margin_y * 2 + len(lines) * line_height)
        self.canvas.delete("all")
        self.canvas.configure(
            scrollregion=(0, 0, total_width, total_height)
        )

        for row_idx, line in enumerate(lines):
            x = float(margin_x)
            y = margin_y + line_height * row_idx + line_height / 2
            for char, source_idx in line:
                glyph_w = float(max(self._font.measure(char), 6))

                # 色の優先順位：
                # 1. ダッシュ：エメラルド色
                # 2. 波ダッシュ・半角チルダ：オレンジ色
                # 3. 半角スペース：ピンク色の点で表示
                # 4. その他の半角記号：赤色
                # 5. 現在編集中の行：青色
                if char in _DASH_CHARS:
                    fill = "#388E3C"
                elif char in ("〜", "～", "~"):
                    fill = "#E67E22"
                elif char == " ":
                    fill = "#FF4081"
                elif char in _HALFWIDTH_PUNCT_CHARS:
                    fill = "#C0392B"
                elif source_idx == self._current_line_idx:
                    fill = "#1565C0"
                else:
                    fill = "#111111"

                # 横書き時は _VERTICAL_FORMS や縦書き用オフセットを使わず通常の横組み字形で描画
                if char == " ":
                    # 半角スペースは文字の代わりに位置を示す小さな点を描く
                    dot_x = x + glyph_w / 2
                    r = 1.8
                    self.canvas.create_oval(
                        dot_x - r, y - r, dot_x + r, y + r,
                        fill="#FF4081",
                        outline="#FF4081",
                    )
                else:
                    self.canvas.create_text(
                        x,
                        y,
                        text=char,
                        anchor="w",
                        font=self._font,
                        fill=fill,
                    )
                x += glyph_w

        if self._force_right_align:
            self.canvas.xview_moveto(0.0)
            self.canvas.yview_moveto(0.0)
            self._force_right_align = False
        else:
            self.canvas.xview_moveto(0.0)
            self.canvas.yview_moveto(old_yview)

    def _redraw(self) -> None:
        self._redraw_job = None
        if not self.is_open:
            return

        width = max(100, self.canvas.winfo_width())
        height = max(100, self.canvas.winfo_height())
        self._last_canvas_size = (width, height)
        try:
            old_xview = self.canvas.xview()[0]
        except (tk.TclError, IndexError):
            old_xview = 1.0
        try:
            old_yview = self.canvas.yview()[0]
        except (tk.TclError, IndexError):
            old_yview = 0.0

        if self._resolved_mode == "horizontal":
            self._redraw_horizontal(width, height, old_yview)
        else:
            self._redraw_vertical(width, height, old_xview)

        preview_window = self.window
        if preview_window is not None:
            mode_tag = "横書き" if self._resolved_mode == "horizontal" else "縦書き"
            if self._page_label:
                preview_window.title(f"プレビュー（{mode_tag}）— {self._page_label}")
            else:
                preview_window.title(f"プレビュー（{mode_tag}）")