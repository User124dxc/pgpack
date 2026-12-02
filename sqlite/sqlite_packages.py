"""Форма пакетов в SQLite: справочник полей → шапка → заполнение → очередь.

Как устроено:
  1. Кнопка «Поля…» — справочник полей в базе: имя, размер в байтах, описание.
     Поля создаются один раз и переиспользуются всеми пакетами.
  2. «Новый пакет…» — имя, версия, автор, описание и выбор полей из справочника.
     В базе появляется шапка со статусом draft и снимком выбранных полей.
  3. «Заполнить…» — окно-бинарный редактор: у каждого поля видны смещение,
     размер и hex-значение; внизу hex-дамп собираемого пакета.
  4. «Собрать и поставить в очередь» — значения дополняются нулями до размера
     поля, собирается PGPK-пакет, статус меняется на queued.
  5. «Отправить» / «Отправить все» — статус sent.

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
from tkinter import messagebox, ttk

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

FIELDS_SCHEMA = """
CREATE TABLE IF NOT EXISTS fields (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT    NOT NULL UNIQUE,
    size        INTEGER NOT NULL,
    description TEXT    NOT NULL DEFAULT ''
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

DEFAULT_FIELDS = [
    ("header", 4, "Заголовок пакета"),
    ("payload", 8, "Полезная нагрузка"),
    ("crc", 4, "Контрольная сумма"),
]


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


# --------------------------------------------------------------------------
# SQLite: справочник полей и пакеты
# --------------------------------------------------------------------------


def connect_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute(SCHEMA)
    conn.execute(FIELDS_SCHEMA)
    _migrate(conn)
    seed_fields(conn)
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


def list_fields(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM fields ORDER BY id").fetchall()


def create_field(
    conn: sqlite3.Connection, name: str, size: int, description: str = ""
) -> int:
    cursor = conn.execute(
        "INSERT INTO fields (name, size, description) VALUES (?, ?, ?)",
        (name, size, description),
    )
    conn.commit()
    return int(cursor.lastrowid)


def update_field(
    conn: sqlite3.Connection,
    field_id: int,
    name: str,
    size: int,
    description: str,
) -> None:
    conn.execute(
        "UPDATE fields SET name = ?, size = ?, description = ? WHERE id = ?",
        (name, size, description, field_id),
    )
    conn.commit()


def delete_field(conn: sqlite3.Connection, field_id: int) -> None:
    conn.execute("DELETE FROM fields WHERE id = ?", (field_id,))
    conn.commit()


def seed_fields(conn: sqlite3.Connection) -> None:
    """Заполнить справочник тремя полями при первом запуске."""
    if conn.execute("SELECT count(*) FROM fields").fetchone()[0]:
        return
    for name, size, description in DEFAULT_FIELDS:
        conn.execute(
            "INSERT INTO fields (name, size, description) VALUES (?, ?, ?)",
            (name, size, description),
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
    """Создать шапку: поля — снимок выбранных полей справочника."""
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
        ttk.Button(bar, text="Поля…", command=self.manage_fields).pack(side="left")
        ttk.Button(bar, text="Новый пакет…", command=self.new_package).pack(
            side="left", padx=6
        )
        self.fill_btn = ttk.Button(
            bar, text="Заполнить…", command=self.fill_selected
        )
        self.fill_btn.pack(side="left")
        ttk.Button(bar, text="Обновить", command=self.refresh).pack(
            side="left", padx=6
        )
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
                "Шапка пакета: в «Заполнить…» можно добавить/удалить поля "
                "и задать значения"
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

    def manage_fields(self) -> None:
        FieldsWindow(self)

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


class FieldsWindow(tk.Toplevel):
    """Справочник полей: создание, изменение и удаление полей пакетов."""

    def __init__(self, app: App) -> None:
        super().__init__(app.winfo_toplevel())
        self.app = app
        self.title("Поля пакетов — справочник")
        self.geometry("640x460")
        self.minsize(560, 400)
        self.transient(app.winfo_toplevel())
        self.grab_set()
        self.rows: list[sqlite3.Row] = []

        bar = ttk.Frame(self, padding=(8, 8, 8, 4))
        bar.pack(fill="x")
        ttk.Button(bar, text="Добавить…", command=self._add).pack(side="left")
        ttk.Button(bar, text="Изменить…", command=self._edit).pack(
            side="left", padx=6
        )
        ttk.Button(bar, text="Удалить", command=self._delete).pack(side="left")
        ttk.Button(bar, text="Закрыть", command=self.destroy).pack(side="right")

        wrap = ttk.Frame(self, padding=(8, 0))
        wrap.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(
            wrap,
            columns=("id", "name", "size", "description"),
            show="headings",
            selectmode="browse",
        )
        for key, title, width in (
            ("id", "ID", 45),
            ("name", "Имя поля", 150),
            ("size", "Размер", 80),
            ("description", "Описание", 300),
        ):
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, anchor="w")
        self.tree.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview)
        scroll.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=scroll.set)

        self.status_var = tk.StringVar(value="")
        ttk.Label(
            self, textvariable=self.status_var, anchor="w", padding=(8, 4)
        ).pack(fill="x")

        self.refresh()

    def refresh(self) -> None:
        self.rows = list_fields(self.app.conn)
        self.tree.delete(*self.tree.get_children())
        for row in self.rows:
            self.tree.insert(
                "",
                "end",
                iid=str(row["id"]),
                values=(row["id"], row["name"], f"{row['size']} Б", row["description"]),
            )
        self.status_var.set(f"Полей в справочнике: {len(self.rows)}")

    def _selected(self) -> sqlite3.Row | None:
        selection = self.tree.selection()
        if not selection:
            messagebox.showinfo("Поле", "Выберите поле в списке.")
            return None
        index = self.tree.index(selection[0])
        if 0 <= index < len(self.rows):
            return self.rows[index]
        return None

    def _add(self) -> None:
        FieldEditWindow(self, None, self._save)

    def _edit(self) -> None:
        row = self._selected()
        if row is not None:
            FieldEditWindow(self, row, self._save)

    def _delete(self) -> None:
        row = self._selected()
        if row is None:
            return
        if not messagebox.askyesno(
            "Удаление поля",
            f"Удалить поле «{row['name']}» из справочника?\n"
            "Уже созданные пакеты не изменятся.",
        ):
            return
        delete_field(self.app.conn, int(row["id"]))
        self.refresh()
        self.status_var.set(f"Поле «{row['name']}» удалено")

    def _save(
        self,
        field_id: int | None,
        name: str,
        size: int,
        description: str,
    ) -> bool:
        try:
            if field_id is None:
                create_field(self.app.conn, name, size, description)
            else:
                update_field(self.app.conn, field_id, name, size, description)
        except sqlite3.IntegrityError:
            messagebox.showerror(
                "Поле уже есть", f"Поле с именем «{name}» уже существует."
            )
            return False
        self.refresh()
        self.status_var.set(f"Поле «{name}» сохранено")
        return True


class FieldEditWindow(tk.Toplevel):
    """Добавление или изменение одного поля справочника."""

    def __init__(
        self,
        owner: FieldsWindow,
        row: sqlite3.Row | None,
        on_save,
    ) -> None:
        super().__init__(owner)
        self.owner = owner
        self.row = row
        self.on_save = on_save
        self.title("Поле" if row is None else f"Поле «{row['name']}»")
        self.geometry("420x260")
        self.transient(owner)
        self.grab_set()

        form = ttk.Frame(self, padding=10)
        form.pack(fill="both", expand=True)

        self.name_var = tk.StringVar(value=row["name"] if row else "")
        self.size_var = tk.StringVar(value=str(row["size"]) if row else "4")
        self.description_var = tk.StringVar(
            value=row["description"] if row else ""
        )

        for title, variable in (
            ("Имя поля:", self.name_var),
            ("Размер, байт:", self.size_var),
            ("Описание:", self.description_var),
        ):
            row_frame = ttk.Frame(form)
            row_frame.pack(fill="x", pady=4)
            ttk.Label(row_frame, text=title, width=14, anchor="w").pack(side="left")
            ttk.Entry(row_frame, textvariable=variable).pack(
                side="left", fill="x", expand=True
            )

        ttk.Label(
            form,
            text=f"Размер — от 1 до {MAX_FIELD_SIZE} байт. "
            "Значение поля задаётся при заполнении пакета.",
            foreground="#666666",
            wraplength=380,
            justify="left",
        ).pack(fill="x", pady=(8, 0))

        buttons = ttk.Frame(form)
        buttons.pack(fill="x", pady=(10, 0))
        ttk.Button(buttons, text="Сохранить", command=self._save).pack(side="left")
        ttk.Button(buttons, text="Отмена", command=self.destroy).pack(
            side="left", padx=6
        )

    def _save(self) -> None:
        name = self.name_var.get().strip()
        if not name:
            messagebox.showwarning("Поле", "Укажите имя поля.")
            return
        try:
            size = int(self.size_var.get().strip())
        except ValueError:
            messagebox.showwarning("Поле", "Размер поля должен быть числом.")
            return
        if not 1 <= size <= MAX_FIELD_SIZE:
            messagebox.showwarning(
                "Поле", f"Размер — от 1 до {MAX_FIELD_SIZE} байт."
            )
            return
        field_id = int(self.row["id"]) if self.row is not None else None
        if self.on_save(field_id, name, size, self.description_var.get().strip()):
            self.destroy()


class NewPackageWindow(tk.Toplevel):
    """Создание шапки пакета с выбором полей из справочника."""

    def __init__(self, app: App) -> None:
        super().__init__(app.winfo_toplevel())
        self.app = app
        self.title("Новый пакет — шапка")
        self.geometry("700x560")
        self.minsize(620, 480)
        self.transient(app.winfo_toplevel())
        self.grab_set()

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
            form,
            text="Поля пакета из справочника (выберите нужные)",
            padding=6,
        )
        fields_frame.pack(fill="both", expand=True, pady=(8, 0))

        bar = ttk.Frame(fields_frame)
        bar.pack(fill="x", pady=(0, 4))
        ttk.Button(bar, text="Выбрать все", command=self._select_all).pack(
            side="left"
        )
        ttk.Button(bar, text="Снять выбор", command=self._clear_selection).pack(
            side="left", padx=6
        )
        ttk.Button(bar, text="Обновить список", command=self._reload).pack(
            side="left"
        )

        wrap = ttk.Frame(fields_frame)
        wrap.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(
            wrap,
            columns=("name", "size", "description"),
            show="headings",
            selectmode="extended",
            height=7,
        )
        for key, title, width in (
            ("name", "Имя поля", 160),
            ("size", "Размер", 80),
            ("description", "Описание", 300),
        ):
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, anchor="w")
        self.tree.pack(side="left", fill="both", expand=True)
        tree_scroll = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview)
        tree_scroll.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=tree_scroll.set)

        actions = ttk.Frame(form)
        actions.pack(fill="x", pady=(8, 0))
        ttk.Button(actions, text="Создать шапку", command=self._create).pack(
            side="left"
        )
        ttk.Button(actions, text="Отмена", command=self.destroy).pack(
            side="left", padx=6
        )

        self._reload()

    def _reload(self) -> None:
        self.catalog = list_fields(self.app.conn)
        self.tree.delete(*self.tree.get_children())
        for row in self.catalog:
            self.tree.insert(
                "",
                "end",
                iid=str(row["id"]),
                values=(row["name"], f"{row['size']} Б", row["description"]),
            )
        self._select_all()

    def _select_all(self) -> None:
        ids = self.tree.get_children()
        if ids:
            self.tree.selection_set(ids)

    def _clear_selection(self) -> None:
        self.tree.selection_remove(self.tree.selection())

    def _selected_fields(self) -> list[dict]:
        selected = set(self.tree.selection())
        fields = []
        for iid in self.tree.get_children():
            if iid not in selected:
                continue
            index = self.tree.index(iid)
            row = self.catalog[index]
            fields.append(
                {
                    "name": row["name"],
                    "size": int(row["size"]),
                    "value": zero_value(int(row["size"])),
                }
            )
        return fields

    def _create(self) -> None:
        name = self.name_var.get().strip()
        version = self.version_var.get().strip()
        if not name or not version:
            messagebox.showwarning(
                "Проверьте поля", "Имя и версия пакета обязательны."
            )
            return
        fields = self._selected_fields()
        if not fields:
            messagebox.showinfo(
                "Пакет без полей",
                "Поля не выбраны — пакет будет создан пустым. "
                "Добавить поля можно в окне «Заполнить…».",
            )
        try:
            pid = create_header(
                self.app.conn,
                name,
                version,
                self.author_var.get().strip(),
                self.description_text.get("1.0", "end").strip(),
                fields,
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
            f"Создана шапка «{name}» {version}: полей {len(fields)} — "
            "нажмите «Заполнить…»"
        )
        self.destroy()


class FillWindow(tk.Toplevel):
    """Окно-бинарный редактор значений полей пакета."""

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
        self.geometry("780x700")
        self.minsize(700, 580)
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
        ttk.Button(
            fields_bar, text="Добавить поле", command=self._add_field
        ).pack(side="left")
        ttk.Button(
            fields_bar, text="Удалить поле", command=self._remove_field
        ).pack(side="left", padx=6)
        ttk.Button(
            fields_bar, text="Изменить размер", command=self._resize_field
        ).pack(side="left")
        ttk.Label(
            fields_bar,
            text="поля у каждого пакета свои — изменения сохраняются сразу",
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
            ("value", "Значение (hex)", 390),
        ):
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, anchor="w")
        self.tree.pack(side="left", fill="both", expand=True)
        tree_scroll = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview)
        tree_scroll.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=tree_scroll.set)
        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        self.tree.bind("<Double-1>", lambda _event: self.value_entry.focus_set())

        edit = ttk.Frame(self, padding=(8, 6))
        edit.pack(fill="x")
        self.selected_var = tk.StringVar(value="Поле не выбрано")
        ttk.Label(edit, textvariable=self.selected_var, width=28, anchor="w").pack(
            side="left"
        )
        self.value_var = tk.StringVar()
        self.value_entry = ttk.Entry(edit, textvariable=self.value_var)
        self.value_entry.pack(side="left", fill="x", expand=True, padx=6)
        ttk.Button(edit, text="Применить", command=self._apply_value).pack(
            side="left"
        )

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
            value="Выберите поле, введите hex и нажмите «Применить»"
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
        self.value_var.set(format_hex(bytes.fromhex(field["value"])))
        self.value_entry.focus_set()
        self.value_entry.selection_range(0, "end")

    def _apply_value(self) -> None:
        selection = self.tree.selection()
        if not selection:
            messagebox.showinfo("Поле", "Выберите поле в списке.")
            return
        index = int(selection[0])
        field = self.fields[index]
        try:
            data = hex_to_bytes(self.value_var.get(), field["size"])
        except ValueError as exc:
            messagebox.showwarning("Значение", str(exc))
            return
        field["value"] = data.hex().upper()
        values = list(self.tree.item(str(index), "values"))
        values[3] = format_hex(data)
        self.tree.item(str(index), values=values)
        self._update_preview()
        self.status_var.set(
            f"Поле «{field['name']}» = {format_hex(data)} — "
            "нажмите «Собрать…» или правьте дальше"
        )

    def _update_preview(self) -> None:
        payload = b"".join(bytes.fromhex(field["value"]) for field in self.fields)
        self.preview_text.config(state="normal")
        self.preview_text.delete("1.0", "end")
        self.preview_text.insert("1.0", hex_dump(payload))
        self.preview_text.config(state="disabled")

    def _persist(self) -> None:
        """Сразу сохранить индивидуальные поля пакета в базу."""
        self.app.conn.execute(
            "UPDATE packages SET fields = ? WHERE id = ?",
            (json.dumps(self.fields, ensure_ascii=False), self.package_id),
        )
        self.app.conn.commit()

    def _close(self) -> None:
        self.app.refresh(select_id=self.package_id)
        self.destroy()

    def _add_field(self) -> None:
        PackageFieldWindow(self, "Новое поле пакета", on_save=self._do_add)

    def _do_add(self, name: str, size: int) -> bool:
        self.fields.append(
            {"name": name, "size": size, "value": zero_value(size)}
        )
        self._persist()
        self._render_tree()
        self._update_preview()
        self.status_var.set(f"Добавлено поле «{name}» — {size} Б")
        return True

    def _remove_field(self) -> None:
        selection = self.tree.selection()
        if not selection:
            messagebox.showinfo("Поле", "Выберите поле для удаления.")
            return
        index = int(selection[0])
        field = self.fields.pop(index)
        self._persist()
        self._render_tree()
        self._update_preview()
        self.selected_var.set("Поле не выбрано")
        self.value_var.set("")
        self.status_var.set(f"Поле «{field['name']}» удалено")
        if self.fields:
            self.tree.selection_set(self.tree.get_children()[min(index, len(self.fields) - 1)])
            self._on_select()

    def _resize_field(self) -> None:
        selection = self.tree.selection()
        if not selection:
            messagebox.showinfo("Поле", "Выберите поле для изменения размера.")
            return
        index = int(selection[0])
        field = self.fields[index]
        PackageFieldWindow(
            self,
            f"Размер поля «{field['name']}»",
            name=field["name"],
            size=field["size"],
            on_save=self._do_resize(index),
        )

    def _do_resize(self, index: int):
        def save(name: str, size: int) -> bool:
            field = self.fields[index]
            try:
                data = bytes.fromhex(field["value"])
            except ValueError:
                data = b""
            data = data[:size].ljust(size, b"\x00")
            field["name"] = name
            field["size"] = size
            field["value"] = data.hex().upper()
            self._persist()
            self._render_tree()
            self._update_preview()
            self.tree.selection_set(str(index))
            self._on_select()
            self.status_var.set(f"Поле «{name}»: размер изменён на {size} Б")
            return True

        return save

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


class PackageFieldWindow(tk.Toplevel):
    """Добавление поля или изменение его размера у конкретного пакета."""

    def __init__(
        self,
        owner,
        title: str,
        name: str = "",
        size: int = 4,
        on_save=None,
    ) -> None:
        super().__init__(owner)
        self.title(title)
        self.geometry("420x240")
        self.transient(owner)
        self.grab_set()
        self.on_save = on_save

        form = ttk.Frame(self, padding=10)
        form.pack(fill="both", expand=True)

        self.name_var = tk.StringVar(value=name)
        self.size_var = tk.StringVar(value=str(size))

        for title, variable in (
            ("Имя поля:", self.name_var),
            ("Размер, байт:", self.size_var),
        ):
            row = ttk.Frame(form)
            row.pack(fill="x", pady=4)
            ttk.Label(row, text=title, width=14, anchor="w").pack(side="left")
            ttk.Entry(row, textvariable=variable).pack(
                side="left", fill="x", expand=True
            )

        ttk.Label(
            form,
            text=f"Размер — от 1 до {MAX_FIELD_SIZE} байт.",
            foreground="#666666",
        ).pack(fill="x", pady=(6, 0))

        buttons = ttk.Frame(form)
        buttons.pack(fill="x", pady=(10, 0))
        ttk.Button(buttons, text="Сохранить", command=self._save).pack(side="left")
        ttk.Button(buttons, text="Отмена", command=self.destroy).pack(
            side="left", padx=6
        )

    def _save(self) -> None:
        name = self.name_var.get().strip()
        if not name:
            messagebox.showwarning("Поле", "Укажите имя поля.")
            return
        try:
            size = int(self.size_var.get().strip())
        except ValueError:
            messagebox.showwarning("Поле", "Размер поля должен быть числом.")
            return
        if not 1 <= size <= MAX_FIELD_SIZE:
            messagebox.showwarning(
                "Поле", f"Размер — от 1 до {MAX_FIELD_SIZE} байт."
            )
            return
        if self.on_save is not None:
            if self.on_save(name, size):
                self.destroy()
        else:
            self.destroy()


def main() -> None:
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
