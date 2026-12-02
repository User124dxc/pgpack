"""Форма пакетов в SQLite: поля в шапке → заполнение значений → очередь.

Как устроено:
  1. «Новый пакет…» — имя, версия, автор, описание и СПИСОК ПОЛЕЙ.
     У каждого поля сразу задаётся имя и размер в байтах; поля можно
     удалять и переставлять местами. Создаётся шапка (статус draft).
  2. «Заполнить…» — отдельное окно: для каждого поля задаётся, что в нём
     находится; поля можно переставлять. Кнопка «Данные…» открывает окно
     выбора способа ввода: «Пакет» (байты из файла), «Руками» (hex-текст)
     или «Редактор» (hex-сетка с ASCII). Внизу — hex-дамп собираемого пакета.
  3. «Собрать и поставить в очередь» — значения дополняются нулями до размера
     поля, собирается PGPK-пакет, статус меняется на queued.
  4. «Отправить» / «Отправить все» — статус sent.

Внешние библиотеки не нужны: sqlite3 и tkinter входят в Python.

Запуск:
    python sqlite/sqlite_packages.py
"""

import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter import font as tkfont

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pgpack import PackageError, build_package, format_size, parse_package

DB_PATH = Path(__file__).with_name("packages.db")
MAX_FIELD_SIZE = 4096

STATUS_LABELS = {
    "draft": "шапка",
    "queued": "в очереди",
    "sent": "отправлен",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS packages (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT    NOT NULL,
    version       TEXT    NOT NULL,
    author        TEXT    NOT NULL DEFAULT '',
    description   TEXT    NOT NULL DEFAULT '',
    fields        TEXT    NOT NULL DEFAULT '[]',
    status        TEXT    NOT NULL DEFAULT 'draft',
    size_bytes    INTEGER NOT NULL DEFAULT 0,
    sha256        TEXT    NOT NULL DEFAULT '',
    entries_count INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT    NOT NULL,
    queued_at     TEXT,
    sent_at       TEXT,
    data          BLOB,
    UNIQUE (name, version)
)
"""

EXTRA_COLUMNS = {
    "author": "TEXT NOT NULL DEFAULT ''",
    "description": "TEXT NOT NULL DEFAULT ''",
    "fields": "TEXT NOT NULL DEFAULT '[]'",
    "status": "TEXT NOT NULL DEFAULT 'draft'",
    "entries_count": "INTEGER NOT NULL DEFAULT 0",
    "queued_at": "TEXT",
    "sent_at": "TEXT",
}


# --------------------------------------------------------------------------
# hex-помощники
# --------------------------------------------------------------------------


def timestamp() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def hex_to_bytes(text: str, size: int) -> bytes:
    cleaned = "".join(text.split())
    if not cleaned:
        return bytes(size)
    if len(cleaned) % 2:
        raise ValueError("нечётное число hex-цифр")
    try:
        data = bytes.fromhex(cleaned)
    except ValueError as exc:
        raise ValueError(f"не hex: {exc}") from exc
    if len(data) > size:
        raise ValueError(
            f"значение {len(data)} байт не влезает в поле {size} байт"
        )
    return data.ljust(size, b"\x00")


def hex_sequence_to_bytes(text: str) -> bytes:
    """Разобрать hex-последовательность байтов (без дополнения до размера)."""
    cleaned = "".join(text.split())
    if not cleaned:
        raise ValueError("последовательность байтов пуста")
    if len(cleaned) % 2:
        raise ValueError("нечётное число hex-цифр")
    try:
        data = bytes.fromhex(cleaned)
    except ValueError as exc:
        raise ValueError(f"не hex: {exc}") from exc
    return data


def format_hex(data: bytes) -> str:
    return " ".join(f"{byte:02X}" for byte in data)


def hex_dump(data: bytes) -> str:
    lines = []
    for offset in range(0, len(data), 16):
        chunk = data[offset:offset + 16]
        hex_part = " ".join(f"{byte:02X}" for byte in chunk).ljust(47)
        ascii_part = "".join(
            chr(byte) if 32 <= byte < 127 else "." for byte in chunk
        )
        lines.append(f"{offset:08X}  {hex_part}  |{ascii_part}|")
    return "\n".join(lines) or "(пусто)"


def parse_fields(raw: str | None) -> list[dict]:
    try:
        fields = json.loads(raw or "[]")
    except json.JSONDecodeError:
        return []
    if not isinstance(fields, list):
        return []
    result = []
    for item in fields:
        if not isinstance(item, dict):
            continue
        try:
            size = int(item.get("size", 0))
        except (TypeError, ValueError):
            continue
        if size <= 0:
            continue
        result.append(
            {
                "name": str(item.get("name", "field")),
                "size": size,
                "value": str(item.get("value", "")),
            }
        )
    return result


def zero_value(size: int) -> str:
    return bytes(size).hex().upper()


def move_item(items: list, index: int, delta: int) -> bool:
    new_index = index + delta
    if not (0 <= new_index < len(items)):
        return False
    items[index], items[new_index] = items[new_index], items[index]
    return True


# --------------------------------------------------------------------------
# ввод данных: «Пакет», «Руками», «Редактор»
# --------------------------------------------------------------------------


def parse_hex_text(text: str) -> bytes:
    """Разобрать hex из свободного текста: пробелы, запятые, «0x», переносы."""
    parts = []
    for token in text.replace(",", " ").replace(";", " ").split():
        token = token.strip()
        if token[:2].lower() == "0x":
            token = token[2:]
        if token:
            parts.append(token)
    joined = "".join(parts)
    if not joined:
        raise ValueError("hex-данные не заданы")
    if len(joined) % 2:
        raise ValueError("нечётное число hex-цифр")
    try:
        return bytes.fromhex(joined)
    except ValueError as exc:
        raise ValueError(f"не hex: {exc}") from exc


def format_hex_lines(data: bytes, per_line: int = 16) -> str:
    lines = []
    for start in range(0, len(data), per_line):
        lines.append(
            " ".join(f"{byte:02X}" for byte in data[start:start + per_line])
        )
    return "\n".join(lines)


class HexEditorFrame(ttk.Frame):
    """Hex-редактор: 16 байт в строке, hex-колонка и ASCII, ввод с клавиатуры."""

    BYTES_PER_ROW = 16

    def __init__(
        self,
        master,
        data: bytes = b"",
        max_size: int | None = None,
        on_change=None,
    ) -> None:
        super().__init__(master)
        self.max_size = max_size
        self.on_change = on_change
        self._data = bytearray(data)
        self._cursor = 0
        self._high = True
        self._content_h = 1
        self._font = tkfont.Font(family="Consolas", size=11)
        self._char = max(self._font.measure("0"), 1)
        self._line = self._font.metrics("linespace") + 4
        self._pad_top = 4
        self._x_offset = 6
        self._x_hex = self._x_offset + 9 * self._char
        self._x_ascii = self._x_hex + 49 * self._char

        self.canvas = tk.Canvas(
            self,
            background="#ffffff",
            highlightthickness=0,
            takefocus=True,
            width=self._x_ascii + 18 * self._char,
        )
        scroll = ttk.Scrollbar(
            self, orient="vertical", command=self.canvas.yview
        )
        self.canvas.configure(yscrollcommand=scroll.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

        self.canvas.bind("<Button-1>", self._on_click)
        self.canvas.bind("<Key>", self._on_key)
        self.canvas.bind("<MouseWheel>", self._on_wheel)
        self.canvas.bind("<Control-v>", self._on_paste)
        self.canvas.bind("<Control-V>", self._on_paste)

        self.redraw()

    # ------------------------------------------------------------- данные
    def get_bytes(self) -> bytes:
        return bytes(self._data)

    def set_bytes(self, data: bytes) -> None:
        self._data = bytearray(data)
        self._cursor = min(self._cursor, len(self._data))
        self._high = True
        self.redraw()

    # ------------------------------------------------------------- отрисовка
    def redraw(self) -> None:
        rows = max(1, (len(self._data) + self.BYTES_PER_ROW - 1) // self.BYTES_PER_ROW)
        self.canvas.delete("all")
        for row in range(rows):
            y = self._pad_top + row * self._line
            start = row * self.BYTES_PER_ROW
            chunk = self._data[start:start + self.BYTES_PER_ROW]
            hex_text = " ".join(f"{byte:02X}" for byte in chunk)
            ascii_text = "".join(
                chr(byte) if 32 <= byte < 127 else "." for byte in chunk
            )
            self.canvas.create_text(
                self._x_offset,
                y,
                anchor="nw",
                text=f"{start:08X}",
                font=self._font,
                fill="#8a949e",
            )
            self.canvas.create_text(
                self._x_hex,
                y,
                anchor="nw",
                text=hex_text,
                font=self._font,
                fill="#111111",
            )
            self.canvas.create_text(
                self._x_ascii,
                y,
                anchor="nw",
                text=ascii_text,
                font=self._font,
                fill="#555f68",
            )
        self._content_h = self._pad_top * 2 + rows * self._line
        self.canvas.configure(
            scrollregion=(0, 0, self._x_ascii + 18 * self._char, self._content_h)
        )
        self._rect = self.canvas.create_rectangle(
            0, 0, 0, 0, outline="", fill="#cfe4ff"
        )
        self.canvas.tag_lower(self._rect)
        self._place_cursor()

    def _place_cursor(self) -> None:
        row, col = divmod(self._cursor, self.BYTES_PER_ROW)
        x = self._x_hex + col * 3 * self._char
        y = self._pad_top + row * self._line
        self.canvas.coords(
            self._rect,
            x - 2,
            y - 1,
            x + 2 * self._char + 2,
            y + self._line - 2,
        )
        self._ensure_visible(row)

    def _ensure_visible(self, row: int) -> None:
        self.canvas.update_idletasks()
        height = max(self.canvas.winfo_height(), 1)
        y = self._pad_top + row * self._line
        top = self.canvas.canvasy(0)
        if y < top:
            self.canvas.yview_moveto(max(0.0, (y - self._line) / self._content_h))
        elif y + self._line > top + height:
            self.canvas.yview_moveto(
                min(1.0, (y + 2 * self._line - height) / self._content_h)
            )

    # ------------------------------------------------------------- события
    def _on_click(self, event) -> None:
        self.canvas.focus_set()
        y = self.canvas.canvasy(event.y) - self._pad_top
        x = self.canvas.canvasx(event.x)
        rows = max(1, (len(self._data) + self.BYTES_PER_ROW - 1) // self.BYTES_PER_ROW)
        row = min(max(int(y // self._line), 0), rows - 1)
        if x >= self._x_ascii:
            col = int((x - self._x_ascii) // self._char)
        elif x >= self._x_hex:
            col = int((x - self._x_hex) // (3 * self._char))
        else:
            col = 0
        col = min(max(col, 0), self.BYTES_PER_ROW - 1)
        self._cursor = min(row * self.BYTES_PER_ROW + col, len(self._data))
        self._high = True
        self._place_cursor()

    def _on_wheel(self, event) -> None:
        self.canvas.yview_scroll(-int(event.delta / 120), "units")

    def _on_key(self, event):
        if event.char and event.char in "0123456789abcdefABCDEF":
            self._type_digit(int(event.char, 16))
            return "break"
        if event.keysym == "BackSpace":
            if self._cursor > 0:
                self._cursor -= 1
                if self._cursor < len(self._data):
                    self._data[self._cursor] = 0
                self._high = True
                self._after_change()
            return "break"
        if event.keysym == "Delete":
            if self._cursor < len(self._data):
                self._data[self._cursor] = 0
                self._high = True
                self._after_change()
            return "break"
        step = 0
        if event.keysym == "Left":
            step = -1
        elif event.keysym == "Right":
            step = 1
        elif event.keysym == "Up":
            step = -self.BYTES_PER_ROW
        elif event.keysym == "Down":
            step = self.BYTES_PER_ROW
        elif event.keysym == "Home":
            step = -self._cursor
        elif event.keysym == "End":
            step = len(self._data) - self._cursor
        if step:
            self._cursor = min(max(self._cursor + step, 0), len(self._data))
            self._high = True
            self._place_cursor()
            return "break"
        return None

    def _type_digit(self, value: int) -> None:
        if self._cursor >= len(self._data):
            if self.max_size is not None and len(self._data) >= self.max_size:
                return
            self._data.append(value << 4)
            self._cursor = len(self._data) - 1
            self._high = False
            self._after_change()
            return
        byte = self._data[self._cursor]
        if self._high:
            self._data[self._cursor] = (value << 4) | (byte & 0x0F)
            self._high = False
        else:
            self._data[self._cursor] = (byte & 0xF0) | value
            self._high = True
            self._cursor += 1
        self._after_change()

    def _on_paste(self, _event=None):
        try:
            text = self.clipboard_get()
        except tk.TclError:
            return "break"
        try:
            data = parse_hex_text(text)
        except ValueError:
            return "break"
        if self.max_size is not None:
            data = data[: max(0, self.max_size - self._cursor)]
        if not data:
            return "break"
        if self._cursor >= len(self._data):
            self._data.extend(data)
        else:
            end = min(len(self._data), self._cursor + len(data))
            self._data[self._cursor:end] = data[: end - self._cursor]
            if end == len(self._data) and len(data) > end - self._cursor:
                self._data.extend(data[end - self._cursor:])
        self._cursor = min(self._cursor + len(data), len(self._data))
        self._high = True
        self._after_change()
        return "break"

    def _after_change(self) -> None:
        self.redraw()
        if self.on_change is not None:
            self.on_change()


class DataDialog(tk.Toplevel):
    """Отдельное окно: как добавить данные — пакет, руками или в редакторе."""

    def __init__(
        self,
        master,
        *,
        title: str,
        size: int,
        initial: bytes = b"",
        pad: bool = True,
    ) -> None:
        super().__init__(master)
        self.size = size
        self.pad = pad
        self.result: bytes | None = None
        self._file_bytes: bytes | None = None
        self._value = initial[:size] if pad else initial
        if pad:
            self._value = self._value.ljust(size, b"\x00")

        self.withdraw()
        self.title(title)
        self.geometry("820x640")
        self.minsize(720, 560)
        self.transient(master.winfo_toplevel())
        self.protocol("WM_DELETE_WINDOW", self._cancel)
        self.bind("<Escape>", lambda _event: self._cancel())

        head = ttk.Frame(self, padding=(10, 8, 10, 4))
        head.pack(fill="x")
        ttk.Label(head, text=title, font=("Segoe UI", 10, "bold")).pack(
            anchor="w"
        )
        if pad:
            hint = f"Поле: {size} байт. Выберите, как добавить данные."
        else:
            hint = f"До {size} байт. Выберите, как добавить данные."
        ttk.Label(head, text=hint, foreground="#666666").pack(anchor="w")

        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill="both", expand=True, padx=10, pady=6)
        self.packet_tab = ttk.Frame(self.notebook, padding=8)
        self.manual_tab = ttk.Frame(self.notebook, padding=8)
        self.editor_tab = ttk.Frame(self.notebook, padding=8)
        self.notebook.add(self.packet_tab, text="  Пакет  ")
        self.notebook.add(self.manual_tab, text="  Руками  ")
        self.notebook.add(self.editor_tab, text="  Редактор  ")

        self._build_packet_tab()
        self._build_manual_tab()
        self._build_editor_tab()

        footer = ttk.Frame(self, padding=(10, 4, 10, 10))
        footer.pack(fill="x")
        self.status_var = tk.StringVar(
            value="«Пакет» — взять байты из файла, «Руками» — ввести hex, "
            "«Редактор» — править байты в сетке."
        )
        ttk.Label(
            footer,
            textvariable=self.status_var,
            foreground="#8a4b00",
            wraplength=520,
            justify="left",
        ).pack(side="left", fill="x", expand=True)
        ttk.Button(footer, text="Готово", command=self._accept).pack(
            side="right"
        )
        ttk.Button(footer, text="Отмена", command=self._cancel).pack(
            side="right", padx=6
        )

        self._tab = 0
        self.notebook.bind("<<NotebookTabChanged>>", self._on_tab_changed)
        self._ready = True
        self._place_over_parent()
        self.deiconify()
        self.update_idletasks()
        self.grab_set()

    def _place_over_parent(self, width: int = 820, height: int = 640) -> None:
        parent = self.master.winfo_toplevel()
        parent.update_idletasks()
        x = parent.winfo_rootx() + (parent.winfo_width() - width) // 2
        y = parent.winfo_rooty() + (parent.winfo_height() - height) // 2
        x = max(8, min(x, self.winfo_screenwidth() - width - 8))
        y = max(8, min(y, self.winfo_screenheight() - height - 48))
        self.geometry(f"{width}x{height}+{x}+{y}")

    # ------------------------------------------------------------- вкладки
    def _build_packet_tab(self) -> None:
        row = ttk.Frame(self.packet_tab)
        row.pack(fill="x")
        ttk.Label(row, text="Файл:").pack(side="left")
        self.file_var = tk.StringVar()
        ttk.Entry(row, textvariable=self.file_var, state="readonly").pack(
            side="left", fill="x", expand=True, padx=6
        )
        ttk.Button(row, text="Выбрать…", command=self._choose_file).pack(
            side="left"
        )

        self.file_info = ttk.Label(
            self.packet_tab, text="Файл не выбран", foreground="#666666"
        )
        self.file_info.pack(fill="x", pady=(4, 2))

        ttk.Label(
            self.packet_tab,
            text="Байты файла попадут в поле; лишние обрежутся по размеру поля.",
            foreground="#666666",
        ).pack(fill="x", pady=(0, 4))

        wrap = ttk.Frame(self.packet_tab)
        wrap.pack(fill="both", expand=True)
        self.packet_preview = tk.Text(
            wrap, wrap="none", font=("Consolas", 9), state="disabled"
        )
        self.packet_preview.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(
            wrap, orient="vertical", command=self.packet_preview.yview
        )
        scroll.pack(side="right", fill="y")
        self.packet_preview.configure(yscrollcommand=scroll.set)
        self.packet_preview.config(state="normal")
        self.packet_preview.insert("1.0", "(файл не выбран)")
        self.packet_preview.config(state="disabled")
        self.packet_preview.configure(foreground="#8a949e")

    def _build_manual_tab(self) -> None:
        ttk.Label(
            self.manual_tab,
            text="Введите hex: допускаются пробелы, запятые, «0x» и переводы строк.",
            foreground="#666666",
        ).pack(fill="x", pady=(0, 4))
        wrap = ttk.Frame(self.manual_tab)
        wrap.pack(fill="both", expand=True)
        self.manual_text = tk.Text(
            wrap, wrap="char", font=("Consolas", 10), undo=True
        )
        self.manual_text.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(
            wrap, orient="vertical", command=self.manual_text.yview
        )
        scroll.pack(side="right", fill="y")
        self.manual_text.configure(yscrollcommand=scroll.set)
        self.manual_text.bind("<KeyRelease>", self._manual_changed)
        self.manual_text.insert("1.0", format_hex_lines(self._value))
        self.manual_status = ttk.Label(self.manual_tab, text="")
        self.manual_status.pack(fill="x", pady=(4, 0))
        self._manual_changed()

    def _build_editor_tab(self) -> None:
        ttk.Label(
            self.editor_tab,
            text="Кликните по байту и вводите hex-цифры; стрелки — навигация, "
            "Backspace/Delete — обнулить, Ctrl+V — вставить hex.",
            foreground="#666666",
        ).pack(fill="x", pady=(0, 4))
        self.editor = HexEditorFrame(
            self.editor_tab,
            data=self._value,
            max_size=self.size if self.pad else MAX_FIELD_SIZE,
            on_change=self._editor_changed,
        )
        self.editor.pack(fill="both", expand=True)
        self.editor_status = ttk.Label(self.editor_tab, text="")
        self.editor_status.pack(fill="x", pady=(4, 0))
        self._editor_changed()

    # ------------------------------------------------------------- данные
    def _manual_changed(self, _event=None) -> None:
        try:
            data = parse_hex_text(self.manual_text.get("1.0", "end"))
        except ValueError as exc:
            self.manual_status.config(text=str(exc), foreground="#b00020")
            return
        if self.pad and len(data) > self.size:
            self.manual_status.config(
                text=f"{len(data)} байт — больше поля ({self.size} Б)",
                foreground="#b00020",
            )
            return
        tail = f" из {self.size}" if self.pad else f" (макс. {self.size})"
        self.manual_status.config(
            text=f"Байт: {len(data)}{tail}", foreground="#2e7d32"
        )

    def _editor_changed(self) -> None:
        length = len(self.editor.get_bytes())
        color = "#b00020" if self.pad and length > self.size else "#2e7d32"
        tail = f" из {self.size}" if self.pad else f" (макс. {self.size})"
        self.editor_status.config(
            text=f"Байт: {length}{tail}", foreground=color
        )

    def _on_tab_changed(self, _event=None) -> None:
        if not getattr(self, "_ready", False):
            return
        index = self.notebook.index(self.notebook.select())
        if index == self._tab:
            return
        self._commit(self._tab)
        self._tab = index
        if index == 1:
            self.manual_text.delete("1.0", "end")
            self.manual_text.insert("1.0", format_hex_lines(self._value))
            self._manual_changed()
            self.manual_text.focus_set()
        elif index == 2:
            self.editor.set_bytes(self._value)
            self._editor_changed()
            self.editor.canvas.focus_set()

    def _commit(self, index: int) -> None:
        if index == 1:
            try:
                self._value = parse_hex_text(self.manual_text.get("1.0", "end"))
            except ValueError:
                pass
        elif index == 2:
            self._value = self.editor.get_bytes()

    # ------------------------------------------------------------- действия
    def _choose_file(self) -> None:
        path = filedialog.askopenfilename(
            parent=self, title="Выберите файл-пакет"
        )
        if not path:
            return
        try:
            total = Path(path).stat().st_size
        except OSError as exc:
            messagebox.showerror("Файл", str(exc), parent=self)
            return
        limit = self.size
        if total > limit:
            if not messagebox.askyesno(
                "Файл больше поля",
                f"Файл {format_size(total)}, а поле — {limit} Б.\n"
                f"Взять первые {limit} байт?",
                parent=self,
            ):
                return
        try:
            with open(path, "rb") as stream:
                data = stream.read(limit)
        except OSError as exc:
            messagebox.showerror("Файл", str(exc), parent=self)
            return
        self._file_bytes = data
        self.file_var.set(path)
        self.file_info.config(
            text=f"{Path(path).name} · {format_size(total)} · "
            f"в поле — {len(data)} Б"
        )
        preview = hex_dump(data[:1024])
        if len(data) > 1024:
            preview += f"\n… ещё {len(data) - 1024} байт"
        self.packet_preview.config(state="normal")
        self.packet_preview.delete("1.0", "end")
        self.packet_preview.insert("1.0", preview)
        self.packet_preview.configure(foreground="#111111")
        self.packet_preview.config(state="disabled")
        self.status_var.set(
            "Пакет выбран: нажмите «Готово», чтобы записать байты в поле."
        )

    def _collect(self) -> bytes | None:
        index = self.notebook.index(self.notebook.select())
        if index == 0:
            if self._file_bytes is None:
                messagebox.showwarning(
                    "Данные", "Сначала выберите файл-пакет.", parent=self
                )
                return None
            return self._file_bytes
        if index == 1:
            try:
                return parse_hex_text(self.manual_text.get("1.0", "end"))
            except ValueError as exc:
                messagebox.showwarning("Данные", str(exc), parent=self)
                return None
        return self.editor.get_bytes()

    def _accept(self) -> None:
        data = self._collect()
        if data is None:
            return
        if not data:
            messagebox.showwarning(
                "Данные", "Данные пусты — введите хотя бы один байт.", parent=self
            )
            return
        if len(data) > self.size:
            messagebox.showwarning(
                "Данные",
                f"{len(data)} байт не влезают в поле {self.size} Б.",
                parent=self,
            )
            return
        if self.pad:
            data = data.ljust(self.size, b"\x00")
        self.result = data
        self.grab_release()
        self.destroy()

    def _cancel(self) -> None:
        self.result = None
        self.grab_release()
        self.destroy()

    @classmethod
    def ask(
        cls,
        master,
        *,
        title: str,
        size: int,
        initial: bytes = b"",
        pad: bool = True,
    ) -> bytes | None:
        dialog = cls(
            master, title=title, size=size, initial=initial, pad=pad
        )
        master.wait_window(dialog)
        return dialog.result


# --------------------------------------------------------------------------
# SQLite
# --------------------------------------------------------------------------


def connect_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute(SCHEMA)
    _migrate(conn)
    conn.commit()
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(packages)")}
    for name, ddl in EXTRA_COLUMNS.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE packages ADD COLUMN {name} {ddl}")
    conn.execute(
        "UPDATE packages SET status = 'queued' "
        "WHERE status = 'draft' AND length(data) > 0"
    )
    conn.commit()


def insert_package(conn: sqlite3.Connection, blob: bytes) -> int:
    """Добавить уже собранный пакет (демо-данные)."""
    pkg = parse_package(blob)
    created = timestamp()
    cursor = conn.execute(
        "INSERT OR REPLACE INTO packages "
        "(name, version, author, description, fields, status, size_bytes, "
        " sha256, entries_count, created_at, queued_at, data) "
        "VALUES (?, ?, ?, ?, '[]', 'queued', ?, ?, ?, ?, ?, ?)",
        (
            pkg.name,
            pkg.version,
            str(pkg.meta.get("author", "")),
            str(pkg.meta.get("description", "")),
            len(blob),
            pkg.sha256,
            len(pkg.entries),
            created,
            created,
            blob,
        ),
    )
    conn.commit()
    return int(cursor.lastrowid)


def create_header(
    conn: sqlite3.Connection,
    name: str,
    version: str,
    author: str,
    description: str,
    fields: list[dict],
) -> int:
    cursor = conn.execute(
        "INSERT INTO packages "
        "(name, version, author, description, fields, status, size_bytes, "
        " sha256, entries_count, created_at, data) "
        "VALUES (?, ?, ?, ?, ?, 'draft', 0, '', 0, ?, ?)",
        (
            name,
            version,
            author,
            description,
            json.dumps(fields, ensure_ascii=False),
            timestamp(),
            b"",
        ),
    )
    conn.commit()
    return int(cursor.lastrowid)


def fill_package(
    conn: sqlite3.Connection,
    package_id: int,
    blob: bytes,
    fields: list[dict],
) -> None:
    pkg = parse_package(blob)
    conn.execute(
        "UPDATE packages SET data = ?, fields = ?, size_bytes = ?, sha256 = ?, "
        "entries_count = ?, status = 'queued', queued_at = ? WHERE id = ?",
        (
            blob,
            json.dumps(fields, ensure_ascii=False),
            len(blob),
            pkg.sha256,
            len(pkg.entries),
            timestamp(),
            package_id,
        ),
    )
    conn.commit()


def mark_sent(conn: sqlite3.Connection, package_ids: list[int]) -> int:
    now = timestamp()
    for package_id in package_ids:
        conn.execute(
            "UPDATE packages SET status = 'sent', sent_at = ? WHERE id = ?",
            (now, package_id),
        )
    conn.commit()
    return len(package_ids)


def seed_demo(conn: sqlite3.Connection) -> None:
    if conn.execute("SELECT count(*) FROM packages").fetchone()[0]:
        return
    demo = build_package(
        "demo",
        "1.0",
        {
            "readme.txt": "Пример пакета в SQLite\n".encode("utf-8"),
            "data/numbers.bin": bytes(range(256)),
        },
        {"author": "пример", "description": "демо-данные"},
    )
    photos = build_package(
        "photos",
        "2.0",
        {
            "img/cat.txt": b"not a real cat",
            "img/dog.txt": b"not a real dog",
        },
        {"author": "пример", "description": "картинки"},
    )
    insert_package(conn, demo)
    insert_package(conn, photos)


# --------------------------------------------------------------------------
# Главное окно
# --------------------------------------------------------------------------


class App(tk.Frame):
    """Форма пакетов как фрейм: окно (tk.Tk) создаётся снаружи."""

    def __init__(self, master: tk.Tk) -> None:
        super().__init__(master)
        self.root = master
        master.title("Пакеты в SQLite")
        master.geometry("1040x820")
        master.minsize(900, 640)
        self.pack(fill="both", expand=True)

        self.conn = connect_db()
        seed_demo(self.conn)
        self.current_id: int | None = None

        self._build()
        master.protocol("WM_DELETE_WINDOW", self.on_close)
        self.refresh()

    # ------------------------------------------------------------- виджеты

    def _build(self) -> None:
        bar = ttk.Frame(self, padding=(8, 8, 8, 4))
        bar.pack(side="top", fill="x")
        ttk.Button(bar, text="Новый пакет…", command=self.new_package).pack(
            side="left"
        )
        self.fill_btn = ttk.Button(
            bar, text="Заполнить…", command=self.fill_selected
        )
        self.fill_btn.pack(side="left", padx=6)
        ttk.Button(bar, text="Обновить", command=self.refresh).pack(side="left")
        self.count_label = ttk.Label(bar, text="")
        self.count_label.pack(side="left", padx=10)
        ttk.Button(bar, text="Закрыть", command=self.on_close).pack(side="right")

        self.status_var = tk.StringVar(value="Готово")
        ttk.Label(
            self, textvariable=self.status_var, anchor="w", padding=(8, 2)
        ).pack(side="bottom", fill="x")

        queue_frame = ttk.LabelFrame(self, text="Очередь отправки", padding=6)
        queue_frame.pack(side="bottom", fill="x", padx=8, pady=(0, 4))

        queue_body = ttk.Frame(queue_frame)
        queue_body.pack(fill="both", expand=True)
        self.queue_tree = ttk.Treeview(
            queue_body,
            columns=("id", "name", "version", "size", "queued"),
            show="headings",
            height=4,
            selectmode="extended",
        )
        for key, title, width in (
            ("id", "ID", 50),
            ("name", "Имя", 160),
            ("version", "Версия", 80),
            ("size", "Размер", 90),
            ("queued", "Поставлен в очередь", 170),
        ):
            self.queue_tree.heading(key, text=title)
            self.queue_tree.column(key, width=width, anchor="w")
        self.queue_tree.pack(side="left", fill="both", expand=True)
        queue_scroll = ttk.Scrollbar(
            queue_body, orient="vertical", command=self.queue_tree.yview
        )
        queue_scroll.pack(side="right", fill="y")
        self.queue_tree.configure(yscrollcommand=queue_scroll.set)

        queue_buttons = ttk.Frame(queue_frame)
        queue_buttons.pack(fill="x", pady=(4, 0))
        ttk.Button(
            queue_buttons, text="Отправить выбранные", command=self.send_selected
        ).pack(side="left")
        ttk.Button(queue_buttons, text="Отправить все", command=self.send_all).pack(
            side="left", padx=6
        )
        self.queue_label = ttk.Label(queue_buttons, text="")
        self.queue_label.pack(side="left", padx=10)

        body = ttk.Frame(self)
        body.pack(side="top", fill="both", expand=True)

        left = ttk.LabelFrame(body, text="Пакеты", padding=6)
        left.pack(side="left", fill="y", padx=(8, 4), pady=4)

        columns = ("id", "name", "version", "status", "size", "created")
        self.tree = ttk.Treeview(
            left, columns=columns, show="headings", selectmode="browse"
        )
        for key, title, width in (
            ("id", "ID", 45),
            ("name", "Имя", 110),
            ("version", "Версия", 65),
            ("status", "Статус", 85),
            ("size", "Размер", 75),
            ("created", "Создан", 115),
        ):
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, anchor="w")
        self.tree.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
        scroll.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.bind("<<TreeviewSelect>>", self._on_select)

        right = ttk.Frame(body, padding=(4, 4, 8, 4))
        right.pack(side="left", fill="both", expand=True, pady=4)

        info = ttk.LabelFrame(right, text="Информация о пакете", padding=8)
        info.pack(side="top", fill="x")

        self.fields: dict[str, ttk.Label] = {}
        rows = [
            ("name", "Имя:"),
            ("version", "Версия:"),
            ("id", "ID:"),
            ("author", "Автор:"),
            ("status", "Статус:"),
            ("created", "Создан:"),
            ("size", "Размер пакета:"),
            ("total", "Суммарный размер:"),
            ("files", "Полей / файлов:"),
            ("compressed", "Сжатие:"),
            ("description", "Описание:"),
        ]
        for key, title in rows:
            row = ttk.Frame(info)
            row.pack(side="top", fill="x", pady=1)
            ttk.Label(row, text=title, width=20, anchor="w").pack(side="left")
            value = ttk.Label(row, text="—", wraplength=470, justify="left")
            value.pack(side="left", fill="x", expand=True)
            self.fields[key] = value

        sha_row = ttk.Frame(info)
        sha_row.pack(side="top", fill="x", pady=1)
        ttk.Label(sha_row, text="SHA-256:", width=20, anchor="w").pack(side="left")
        self.sha_var = tk.StringVar(value="—")
        ttk.Entry(sha_row, textvariable=self.sha_var, state="readonly").pack(
            side="left", fill="x", expand=True
        )
        ttk.Button(
            sha_row, text="Копировать", width=12, command=self._copy_sha
        ).pack(side="left", padx=(6, 0))

        files_frame = ttk.LabelFrame(right, text="Содержимое пакета", padding=6)
        files_frame.pack(side="top", fill="both", expand=True, pady=(6, 0))
        self.entries_tree = ttk.Treeview(
            files_frame, columns=("path", "size", "crc"), show="headings"
        )
        for key, title, width in (
            ("path", "Имя поля / путь", 360),
            ("size", "Размер", 85),
            ("crc", "CRC32", 85),
        ):
            self.entries_tree.heading(key, text=title)
            self.entries_tree.column(key, width=width, anchor="w")
        self.entries_tree.pack(side="left", fill="both", expand=True)
        entries_scroll = ttk.Scrollbar(
            files_frame, orient="vertical", command=self.entries_tree.yview
        )
        entries_scroll.pack(side="right", fill="y")
        self.entries_tree.configure(yscrollcommand=entries_scroll.set)

        meta_frame = ttk.LabelFrame(right, text="Метаданные", padding=6)
        meta_frame.pack(side="top", fill="x", pady=(6, 0))
        self.meta_text = tk.Text(
            meta_frame, height=4, wrap="word", font=("Consolas", 9)
        )
        self.meta_text.pack(side="left", fill="both", expand=True)
        meta_scroll = ttk.Scrollbar(
            meta_frame, orient="vertical", command=self.meta_text.yview
        )
        meta_scroll.pack(side="right", fill="y")
        self.meta_text.configure(yscrollcommand=meta_scroll.set)
        self.meta_text.config(state="disabled")

    # ------------------------------------------------------------- данные

    def refresh(
        self,
        select_last: bool = False,
        select_id: int | None = None,
    ) -> None:
        rows = self.conn.execute(
            "SELECT id, name, version, status, size_bytes, created_at "
            "FROM packages ORDER BY id"
        ).fetchall()

        self.tree.delete(*self.tree.get_children())
        for row in rows:
            self.tree.insert(
                "",
                "end",
                iid=str(row["id"]),
                values=(
                    row["id"],
                    row["name"],
                    row["version"],
                    STATUS_LABELS.get(row["status"], row["status"]),
                    format_size(row["size_bytes"]),
                    row["created_at"],
                ),
            )
        self.count_label.config(text=f"Пакетов: {len(rows)}")
        self._refresh_queue()

        if not rows:
            self._clear_details()
            self.status_var.set("В базе пока нет пакетов")
            return

        ids = [str(row["id"]) for row in rows]
        if select_id is not None and str(select_id) in ids:
            target = str(select_id)
        elif select_last:
            target = ids[-1]
        elif self.current_id is not None and str(self.current_id) in ids:
            target = str(self.current_id)
        else:
            target = ids[0]
        self.tree.selection_set(target)
        self.tree.focus(target)
        self.show_selected()

    def _refresh_queue(self) -> None:
        rows = self.conn.execute(
            "SELECT id, name, version, size_bytes, queued_at "
            "FROM packages WHERE status = 'queued' ORDER BY id"
        ).fetchall()
        self.queue_tree.delete(*self.queue_tree.get_children())
        for row in rows:
            self.queue_tree.insert(
                "",
                "end",
                iid=str(row["id"]),
                values=(
                    row["id"],
                    row["name"],
                    row["version"],
                    format_size(row["size_bytes"]),
                    row["queued_at"] or "—",
                ),
            )
        self.queue_label.config(text=f"В очереди: {len(rows)}")

    def _on_select(self, _event=None) -> None:
        selection = self.tree.selection()
        if selection:
            self.show_selected()

    def show_selected(self) -> None:
        selection = self.tree.selection()
        if not selection:
            return
        pid = int(selection[0])
        row = self.conn.execute(
            "SELECT * FROM packages WHERE id = ?", (pid,)
        ).fetchone()
        if row is None:
            return

        self.current_id = pid
        status = row["status"]
        self.fields["name"].config(text=row["name"])
        self.fields["version"].config(text=row["version"])
        self.fields["id"].config(text=str(pid))
        self.fields["author"].config(text=row["author"] or "—")
        self.fields["status"].config(text=STATUS_LABELS.get(status, status))
        self.fields["created"].config(text=row["created_at"])
        self.fields["description"].config(text=row["description"] or "—")
        self.fill_btn.config(state="normal" if status == "draft" else "disabled")

        package_fields = parse_fields(row["fields"])
        data = bytes(row["data"] or b"")
        if not data:
            self.fields["size"].config(text="0 Б")
            self.fields["total"].config(text="0 Б")
            self.fields["files"].config(text=str(len(package_fields)))
            self.fields["compressed"].config(text="—")
            self.sha_var.set("—")
            self.entries_tree.delete(*self.entries_tree.get_children())
            for field in package_fields:
                self.entries_tree.insert(
                    "",
                    "end",
                    values=(field["name"], f"{field['size']} Б", "не заполнено"),
                )
            self._set_meta(
                {
                    "author": row["author"],
                    "description": row["description"],
                    "fields": [
                        {"name": field["name"], "size": field["size"]}
                        for field in package_fields
                    ],
                }
            )
            self.status_var.set(
                "Шапка: поля и размеры заданы, значения — в «Заполнить…»"
            )
            return

        try:
            pkg = parse_package(data)
        except PackageError as exc:
            self.status_var.set(f"Ошибка пакета: {exc}")
            return

        self.fields["size"].config(text=format_size(pkg.size_bytes))
        self.fields["total"].config(text=format_size(pkg.total_size()))
        self.fields["files"].config(text=str(len(pkg.entries)))
        self.fields["compressed"].config(text="zlib" if pkg.compressed else "нет")
        self.sha_var.set(pkg.sha256)

        self.entries_tree.delete(*self.entries_tree.get_children())
        for entry in pkg.entries:
            self.entries_tree.insert(
                "",
                "end",
                values=(
                    entry.path,
                    format_size(entry.size),
                    f"{entry.crc32:08x}",
                ),
            )
        self._set_meta(pkg.meta)
        self.status_var.set(
            f"«{pkg.name}» {pkg.version}: элементов {len(pkg.entries)}, "
            f"{format_size(pkg.size_bytes)}"
        )

    def _set_meta(self, meta: dict) -> None:
        self.meta_text.config(state="normal")
        self.meta_text.delete("1.0", "end")
        if meta:
            self.meta_text.insert(
                "1.0", json.dumps(meta, ensure_ascii=False, indent=2)
            )
        self.meta_text.config(state="disabled")

    def _clear_details(self) -> None:
        self.current_id = None
        for label in self.fields.values():
            label.config(text="—")
        self.sha_var.set("—")
        self.entries_tree.delete(*self.entries_tree.get_children())
        self._set_meta({})
        self.fill_btn.config(state="disabled")

    # ------------------------------------------------------------- действия

    def new_package(self) -> None:
        NewPackageWindow(self)

    def fill_selected(self) -> None:
        selection = self.tree.selection()
        if not selection:
            messagebox.showinfo("Пакет не выбран", "Выберите пакет в списке.")
            return
        pid = int(selection[0])
        row = self.conn.execute(
            "SELECT status, fields FROM packages WHERE id = ?", (pid,)
        ).fetchone()
        if row is None:
            return
        if row["status"] != "draft":
            messagebox.showinfo(
                "Пакет уже заполнен",
                "Заполнять можно только пакет со статусом «шапка».",
            )
            return
        if not parse_fields(row["fields"]):
            messagebox.showinfo(
                "Нет полей",
                "В пакете нет полей. Создайте пакет заново и добавьте поля.",
            )
            return
        FillWindow(self, pid)

    def send_selected(self) -> None:
        ids = [int(iid) for iid in self.queue_tree.selection()]
        if not ids:
            messagebox.showinfo("Очередь", "Выберите пакеты в очереди отправки.")
            return
        count = mark_sent(self.conn, ids)
        self.refresh(select_id=self.current_id)
        self.status_var.set(f"Отправлено пакетов: {count}")

    def send_all(self) -> None:
        ids = [int(iid) for iid in self.queue_tree.get_children()]
        if not ids:
            messagebox.showinfo("Очередь", "Очередь отправки пуста.")
            return
        count = mark_sent(self.conn, ids)
        self.refresh(select_id=self.current_id)
        self.status_var.set(f"Отправлено пакетов: {count}")

    def _copy_sha(self) -> None:
        sha = self.sha_var.get()
        if not sha or sha == "—":
            return
        self.clipboard_clear()
        self.clipboard_append(sha)
        self.status_var.set("SHA-256 скопирован в буфер обмена")

    def on_close(self) -> None:
        self.conn.close()
        self.root.destroy()


class NewPackageWindow(tk.Toplevel):
    """Создание шапки: имя, версия, описание и поля с размерами в байтах."""

    def __init__(self, app: App) -> None:
        super().__init__(app.winfo_toplevel())
        self.app = app
        self.title("Новый пакет — шапка и поля")
        self.geometry("680x560")
        self.minsize(600, 480)
        self.transient(app.winfo_toplevel())
        self.grab_set()
        self.fields: list[dict] = []

        form = ttk.Frame(self, padding=10)
        form.pack(fill="both", expand=True)

        self.name_var = tk.StringVar(value="my-package")
        self.version_var = tk.StringVar(value="1.0")
        self.author_var = tk.StringVar()

        for title, variable in (
            ("Имя пакета:", self.name_var),
            ("Версия:", self.version_var),
            ("Автор:", self.author_var),
        ):
            row = ttk.Frame(form)
            row.pack(fill="x", pady=3)
            ttk.Label(row, text=title, width=16, anchor="w").pack(side="left")
            ttk.Entry(row, textvariable=variable).pack(
                side="left", fill="x", expand=True
            )

        ttk.Label(form, text="Описание:", anchor="w").pack(fill="x", pady=(8, 2))
        self.description_text = tk.Text(
            form, height=3, wrap="word", font=("Consolas", 9)
        )
        self.description_text.pack(fill="x")
        self.description_text.insert("1.0", "Описание пакета")

        fields_frame = ttk.LabelFrame(
            form, text="Поля пакета (имя и размер в байтах)", padding=6
        )
        fields_frame.pack(fill="both", expand=True, pady=(8, 0))

        add_row = ttk.Frame(fields_frame)
        add_row.pack(fill="x", pady=(0, 4))
        self.field_name_var = tk.StringVar()
        self.field_size_var = tk.StringVar(value="4")
        self.field_value_var = tk.StringVar()
        self.mode_var = tk.StringVar(value="размер (байт)")
        ttk.Label(add_row, text="Имя:").pack(side="left")
        ttk.Entry(add_row, textvariable=self.field_name_var, width=16).pack(
            side="left", padx=4
        )
        ttk.Label(add_row, text="Тип:").pack(side="left")
        ttk.Combobox(
            add_row,
            textvariable=self.mode_var,
            state="readonly",
            width=24,
            values=["размер (байт)", "последовательность байтов (hex)"],
        ).pack(side="left", padx=4)

        size_row = ttk.Frame(fields_frame)
        size_row.pack(fill="x", pady=(0, 4))
        ttk.Label(size_row, text="Байт:").pack(side="left")
        ttk.Entry(size_row, textvariable=self.field_size_var, width=8).pack(
            side="left", padx=4
        )
        ttk.Label(size_row, text="Hex:").pack(side="left")
        ttk.Entry(size_row, textvariable=self.field_value_var, width=20).pack(
            side="left", padx=4
        )
        ttk.Button(
            size_row, text="Данные…", command=self._open_data_dialog
        ).pack(side="left", padx=(2, 4))
        ttk.Button(size_row, text="Добавить", command=self._add_field).pack(
            side="left", padx=(6, 0)
        )

        wrap = ttk.Frame(fields_frame)
        wrap.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(
            wrap, columns=("name", "size"), show="headings", height=6
        )
        for key, title, width in (
            ("name", "Имя поля", 300),
            ("size", "Размер", 100),
        ):
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, anchor="w")
        self.tree.pack(side="left", fill="both", expand=True)
        tree_scroll = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview)
        tree_scroll.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=tree_scroll.set)

        buttons = ttk.Frame(fields_frame)
        buttons.pack(fill="x", pady=(4, 0))
        ttk.Button(
            buttons, text="Удалить выбранное", command=self._remove_field
        ).pack(side="left")
        ttk.Button(buttons, text="Вверх", command=lambda: self._move(-1)).pack(
            side="left", padx=6
        )
        ttk.Button(buttons, text="Вниз", command=lambda: self._move(1)).pack(
            side="left"
        )
        ttk.Label(
            buttons,
            text="поле — размер в байтах или hex-последовательность · "
            "значения — в «Заполнить…»",
            foreground="#666666",
        ).pack(side="right")

        actions = ttk.Frame(form)
        actions.pack(fill="x", pady=(8, 0))
        ttk.Button(actions, text="Создать шапку", command=self._create).pack(
            side="left"
        )
        ttk.Button(actions, text="Отмена", command=self.destroy).pack(
            side="left", padx=6
        )

    def _add_field(self) -> None:
        name = self.field_name_var.get().strip()
        if not name:
            messagebox.showwarning("Поле", "Укажите имя поля.")
            return
        if any(field["name"] == name for field in self.fields):
            messagebox.showwarning("Поле", f"Поле «{name}» уже добавлено.")
            return

        mode = self.mode_var.get()
        if mode.startswith("размер"):
            try:
                size = int(self.field_size_var.get().strip())
            except ValueError:
                messagebox.showwarning("Поле", "Размер поля должен быть числом.")
                return
            if not 1 <= size <= MAX_FIELD_SIZE:
                messagebox.showwarning(
                    "Поле", f"Размер поля — от 1 до {MAX_FIELD_SIZE} байт."
                )
                return
            value = zero_value(size)
        else:
            try:
                data = hex_sequence_to_bytes(self.field_value_var.get())
            except ValueError as exc:
                messagebox.showwarning("Поле", str(exc))
                return
            if len(data) > MAX_FIELD_SIZE:
                messagebox.showwarning(
                    "Поле", f"Последовательность длиннее {MAX_FIELD_SIZE} байт."
                )
                return
            size = len(data)
            value = data.hex().upper()

        self.fields.append({"name": name, "size": size, "value": value})
        self._render()
        self.field_name_var.set("")
        self.field_value_var.set("")

    def _open_data_dialog(self) -> None:
        raw = self.field_value_var.get().strip()
        try:
            initial = hex_sequence_to_bytes(raw) if raw else b""
        except ValueError:
            initial = b""
        data = DataDialog.ask(
            self,
            title="Данные поля",
            size=MAX_FIELD_SIZE,
            initial=initial[:MAX_FIELD_SIZE],
            pad=False,
        )
        if data is None:
            return
        self.mode_var.set("последовательность байтов (hex)")
        self.field_value_var.set(data.hex().upper())

    def _remove_field(self) -> None:
        selection = self.tree.selection()
        if not selection:
            return
        index = self.tree.index(selection[0])
        if 0 <= index < len(self.fields):
            self.fields.pop(index)
        self._render()

    def _move(self, delta: int) -> None:
        selection = self.tree.selection()
        if not selection:
            return
        index = self.tree.index(selection[0])
        if move_item(self.fields, index, delta):
            self._render()
            new_iid = str(index + delta)
            if new_iid in self.tree.get_children():
                self.tree.selection_set(new_iid)

    def _render(self) -> None:
        self.tree.delete(*self.tree.get_children())
        for index, field in enumerate(self.fields):
            self.tree.insert(
                "",
                "end",
                iid=str(index),
                values=(field["name"], f"{field['size']} Б"),
            )

    def _create(self) -> None:
        name = self.name_var.get().strip()
        version = self.version_var.get().strip()
        if not name or not version:
            messagebox.showwarning(
                "Проверьте поля", "Имя и версия пакета обязательны."
            )
            return
        if not self.fields:
            messagebox.showwarning(
                "Нет полей", "Добавьте хотя бы одно поле пакета."
            )
            return
        try:
            pid = create_header(
                self.app.conn,
                name,
                version,
                self.author_var.get().strip(),
                self.description_text.get("1.0", "end").strip(),
                self.fields,
            )
        except sqlite3.IntegrityError:
            messagebox.showerror(
                "Пакет уже есть",
                f"Пакет «{name}» версии {version} уже существует. "
                "Измените имя или версию.",
            )
            return
        self.app.refresh(select_id=pid)
        self.app.status_var.set(
            f"Создана шапка «{name}» {version}: полей {len(self.fields)} — "
            "заполните значения"
        )
        self.destroy()


class FillWindow(tk.Toplevel):
    """Окно заполнения: что находится в каждом поле, плюс порядок полей."""

    def __init__(self, app: App, package_id: int) -> None:
        super().__init__(app.winfo_toplevel())
        self.app = app
        self.package_id = package_id
        self.row = app.conn.execute(
            "SELECT * FROM packages WHERE id = ?", (package_id,)
        ).fetchone()
        if self.row is None:
            self.destroy()
            return
        self.fields = parse_fields(self.row["fields"])
        for field in self.fields:
            try:
                data = hex_to_bytes(field["value"], field["size"])
            except ValueError:
                data = bytes(field["size"])
            field["value"] = data.hex().upper()

        self.title(f"Заполнение: {self.row['name']} {self.row['version']}")
        self.geometry("800x720")
        self.minsize(700, 600)
        self.transient(app.winfo_toplevel())
        self.grab_set()
        self.protocol("WM_DELETE_WINDOW", self._close)

        head = ttk.Frame(self, padding=(8, 8, 8, 4))
        head.pack(fill="x")
        ttk.Label(
            head,
            text=f"Пакет: {self.row['name']} {self.row['version']}",
            font=("Segoe UI", 10, "bold"),
        ).pack(side="left")
        ttk.Label(head, text=f"id={package_id}", foreground="#666666").pack(
            side="right"
        )

        fields_bar = ttk.Frame(self, padding=(8, 0, 8, 4))
        fields_bar.pack(fill="x")
        ttk.Button(fields_bar, text="Вверх", command=lambda: self._move(-1)).pack(
            side="left"
        )
        ttk.Button(fields_bar, text="Вниз", command=lambda: self._move(1)).pack(
            side="left", padx=6
        )
        ttk.Label(
            fields_bar,
            text="порядок полей меняет их смещения в пакете",
            foreground="#666666",
        ).pack(side="right")

        wrap = ttk.Frame(self, padding=(8, 0))
        wrap.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(
            wrap,
            columns=("offset", "name", "size", "value"),
            show="headings",
            selectmode="browse",
        )
        for key, title, width in (
            ("offset", "Смещение", 90),
            ("name", "Поле", 150),
            ("size", "Размер", 80),
            ("value", "Значение (hex)", 400),
        ):
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, anchor="w")
        self.tree.pack(side="left", fill="both", expand=True)
        tree_scroll = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview)
        tree_scroll.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=tree_scroll.set)
        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        self.tree.bind("<Double-1>", lambda _event: self._edit_data())

        edit = ttk.Frame(self, padding=(8, 6))
        edit.pack(fill="x")
        self.selected_var = tk.StringVar(value="Поле не выбрано")
        ttk.Label(edit, textvariable=self.selected_var, width=26, anchor="w").pack(
            side="left"
        )
        self.value_var = tk.StringVar()
        self.value_entry = ttk.Entry(edit, textvariable=self.value_var, state="readonly")
        self.value_entry.pack(side="left", fill="x", expand=True, padx=6)
        self.data_btn = ttk.Button(
            edit, text="Данные…", command=self._edit_data, state="disabled"
        )
        self.data_btn.pack(side="left")
        self.clear_btn = ttk.Button(
            edit, text="Очистить", command=self._clear_value, state="disabled"
        )
        self.clear_btn.pack(side="left", padx=(6, 0))

        preview_frame = ttk.LabelFrame(
            self, text="Бинарный пакет (hex-дамп)", padding=6
        )
        preview_frame.pack(fill="both", expand=True, padx=8, pady=(0, 4))
        self.preview_text = tk.Text(
            preview_frame, height=9, wrap="none", font=("Consolas", 9)
        )
        self.preview_text.pack(side="left", fill="both", expand=True)
        preview_scroll = ttk.Scrollbar(
            preview_frame, orient="vertical", command=self.preview_text.yview
        )
        preview_scroll.pack(side="right", fill="y")
        self.preview_text.configure(yscrollcommand=preview_scroll.set)
        self.preview_text.config(state="disabled")

        buttons = ttk.Frame(self, padding=8)
        buttons.pack(fill="x")
        ttk.Button(
            buttons, text="Собрать и поставить в очередь", command=self._build
        ).pack(side="left")
        ttk.Button(buttons, text="Отмена", command=self._close).pack(
            side="left", padx=6
        )

        self.status_var = tk.StringVar(
            value="Выберите поле и нажмите «Данные…»: пакет, ручной ввод "
            "или бинарный редактор"
        )
        ttk.Label(
            self, textvariable=self.status_var, anchor="w", padding=(8, 0, 8, 6)
        ).pack(fill="x")

        self._render_tree()
        self._update_preview()
        if self.fields:
            self.tree.selection_set(self.tree.get_children()[0])
            self._on_select()

    def _render_tree(self) -> None:
        self.tree.delete(*self.tree.get_children())
        offset = 0
        for index, field in enumerate(self.fields):
            self.tree.insert(
                "",
                "end",
                iid=str(index),
                values=(
                    f"0x{offset:04X}",
                    field["name"],
                    f"{field['size']} Б",
                    format_hex(bytes.fromhex(field["value"])),
                ),
            )
            offset += field["size"]

    def _on_select(self, _event=None) -> None:
        selection = self.tree.selection()
        if not selection:
            return
        index = int(selection[0])
        field = self.fields[index]
        self.selected_var.set(f"{field['name']} · {field['size']} Б")
        try:
            data = bytes.fromhex(field["value"])
        except ValueError:
            data = bytes(field["size"])
        self.value_var.set(format_hex(data))
        self.data_btn.config(state="normal")
        self.clear_btn.config(state="normal")

    def _edit_data(self) -> None:
        selection = self.tree.selection()
        if not selection:
            messagebox.showinfo("Поле", "Выберите поле в списке.")
            return
        index = int(selection[0])
        field = self.fields[index]
        try:
            initial = bytes.fromhex(field["value"])
        except ValueError:
            initial = bytes(field["size"])
        data = DataDialog.ask(
            self,
            title=f"Данные поля «{field['name']}» ({field['size']} Б)",
            size=field["size"],
            initial=initial,
            pad=True,
        )
        if data is None:
            return
        self._apply_bytes(index, data)

    def _clear_value(self) -> None:
        selection = self.tree.selection()
        if not selection:
            return
        index = int(selection[0])
        self._apply_bytes(index, bytes(self.fields[index]["size"]))

    def _apply_bytes(self, index: int, data: bytes) -> None:
        field = self.fields[index]
        field["value"] = data.hex().upper()
        values = list(self.tree.item(str(index), "values"))
        values[3] = format_hex(data)
        self.tree.item(str(index), values=values)
        self.value_var.set(format_hex(data))
        self._persist()
        self._update_preview()
        self.status_var.set(
            f"Поле «{field['name']}»: {len(data)} Б — нажмите «Собрать…» "
            "или правьте дальше"
        )

    def _update_preview(self) -> None:
        payload = b"".join(bytes.fromhex(field["value"]) for field in self.fields)
        self.preview_text.config(state="normal")
        self.preview_text.delete("1.0", "end")
        self.preview_text.insert("1.0", hex_dump(payload))
        self.preview_text.config(state="disabled")

    def _persist(self) -> None:
        self.app.conn.execute(
            "UPDATE packages SET fields = ? WHERE id = ?",
            (json.dumps(self.fields, ensure_ascii=False), self.package_id),
        )
        self.app.conn.commit()

    def _move(self, delta: int) -> None:
        selection = self.tree.selection()
        if not selection:
            messagebox.showinfo("Поле", "Выберите поле для перемещения.")
            return
        index = int(selection[0])
        if not move_item(self.fields, index, delta):
            return
        self._persist()
        self._render_tree()
        self._update_preview()
        self.tree.selection_set(str(index + delta))
        self._on_select()
        self.status_var.set("Порядок полей изменён")

    def _close(self) -> None:
        self.app.refresh(select_id=self.package_id)
        self.destroy()

    def _build(self) -> None:
        if not self.fields:
            messagebox.showwarning(
                "Нет полей", "Добавьте хотя бы одно поле пакета."
            )
            return
        entries: dict[str, bytes] = {}
        for index, field in enumerate(self.fields, start=1):
            try:
                data = bytes.fromhex(field["value"])
            except ValueError:
                data = bytes(field["size"])
            if len(data) != field["size"]:
                data = data[: field["size"]].ljust(field["size"], b"\x00")
            safe = "".join(
                char if char.isalnum() or char in "._-" else "_"
                for char in field["name"]
            )
            entries[f"{index:02d}_{safe}.bin"] = data

        meta = {
            "author": self.row["author"],
            "description": self.row["description"],
            "fields": [
                {"name": field["name"], "size": field["size"]}
                for field in self.fields
            ],
        }
        try:
            blob = build_package(
                self.row["name"], self.row["version"], entries, meta
            )
        except PackageError as exc:
            messagebox.showerror("Ошибка сборки", str(exc))
            return

        fill_package(self.app.conn, self.package_id, blob, self.fields)
        self.app.refresh(select_id=self.package_id)
        self.app.status_var.set(
            f"Пакет «{self.row['name']}» {self.row['version']} собран "
            f"({format_size(len(blob))}) и поставлен в очередь"
        )
        self.destroy()


def main() -> None:
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
