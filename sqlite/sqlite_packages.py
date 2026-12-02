"""Форма просмотра информации о пакетах — в SQLite, без Docker и PostgreSQL.

Пакеты хранятся в файле packages.db рядом со скриптом (создаётся автоматически).
Сами пакеты — в формате PGPK (как в pgpack.py): имя, версия, метаданные,
оглавление файлов с CRC32 и SHA-256 всего пакета.

Что показывает форма:
  * список пакетов (id, имя, версия, размер, дата);
  * подробности выбранного: имя, версия, размер, суммарный размер файлов,
    сжатие, SHA-256 (можно скопировать);
  * оглавление пакета: путь, размер, CRC32;
  * метаданные JSON.

Кнопки: «Обновить», «Добавить демо-пакет», «Копировать SHA-256», «Закрыть».

Запуск (внешние библиотеки не нужны):
    python sqlite/sqlite_packages.py

Класс App — это tk.Frame (только форма); окно создаётся в main():
    root = tk.Tk()
    App(root)
    root.mainloop()
"""

import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import ttk

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pgpack import PackageError, build_package, format_size, parse_package

DB_PATH = Path(__file__).with_name("packages.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS packages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT    NOT NULL,
    version    TEXT    NOT NULL,
    size_bytes INTEGER NOT NULL,
    sha256     TEXT    NOT NULL,
    created_at TEXT    NOT NULL,
    data       BLOB    NOT NULL,
    UNIQUE (name, version)
)
"""


def connect_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute(SCHEMA)
    conn.commit()
    return conn


def insert_package(conn: sqlite3.Connection, blob: bytes) -> int:
    pkg = parse_package(blob)
    created = datetime.fromtimestamp(pkg.created_at).strftime("%Y-%m-%d %H:%M:%S")
    cursor = conn.execute(
        "INSERT OR REPLACE INTO packages "
        "(name, version, size_bytes, sha256, created_at, data) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (pkg.name, pkg.version, len(blob), pkg.sha256, created, blob),
    )
    conn.commit()
    return int(cursor.lastrowid)


def seed_demo(conn: sqlite3.Connection) -> None:
    """При первом запуске положить два демо-пакета, чтобы форма была не пустой."""
    if conn.execute("SELECT count(*) FROM packages").fetchone()[0]:
        return
    demo = build_package(
        "demo",
        "1.0",
        {
            "readme.txt": "Пример пакета в SQLite\n".encode("utf-8"),
            "data/numbers.bin": bytes(range(256)),
        },
        {"author": "пример", "comment": "демо-данные"},
    )
    photos = build_package(
        "photos",
        "2.0",
        {
            "img/cat.txt": b"not a real cat",
            "img/dog.txt": b"not a real dog",
        },
        {"author": "пример", "comment": "картинки"},
    )
    insert_package(conn, demo)
    insert_package(conn, photos)


class App(tk.Frame):
    """Форма пакетов как фрейм: окно (tk.Tk) создаётся снаружи."""

    def __init__(self, master: tk.Tk) -> None:
        super().__init__(master)
        self.root = master
        master.title("Пакеты в SQLite")
        master.geometry("1000x700")
        master.minsize(820, 540)
        self.pack(fill="both", expand=True)

        self.conn = connect_db()
        seed_demo(self.conn)
        self.current_id: int | None = None

        self._build()
        master.protocol("WM_DELETE_WINDOW", self.on_close)
        self.refresh()

    # ------------------------------------------------------------- виджеты

    def _build(self) -> None:
        self.columnconfigure(1, weight=1)
        self.rowconfigure(1, weight=1)

        bar = ttk.Frame(self, padding=(8, 8, 8, 4))
        bar.grid(row=0, column=0, columnspan=2, sticky="ew")
        ttk.Button(bar, text="Обновить", command=self.refresh).pack(side="left")
        ttk.Button(bar, text="Добавить демо-пакет", command=self.add_demo).pack(
            side="left", padx=6
        )
        self.count_label = ttk.Label(bar, text="")
        self.count_label.pack(side="left", padx=10)
        ttk.Button(bar, text="Закрыть", command=self.on_close).pack(side="right")

        left = ttk.LabelFrame(self, text="Пакеты", padding=6)
        left.grid(row=1, column=0, sticky="nsew", padx=(8, 4), pady=4)
        left.rowconfigure(0, weight=1)
        left.columnconfigure(0, weight=1)

        columns = ("id", "name", "version", "size", "created")
        self.tree = ttk.Treeview(
            left, columns=columns, show="headings", selectmode="browse"
        )
        headings = {
            "id": ("ID", 55),
            "name": ("Имя", 130),
            "version": ("Версия", 75),
            "size": ("Размер", 80),
            "created": ("Создан", 130),
        }
        for key, (title, width) in headings.items():
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, anchor="w")
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.bind("<<TreeviewSelect>>", self._on_select)

        right = ttk.Frame(self, padding=(4, 4, 8, 4))
        right.grid(row=1, column=1, sticky="nsew", pady=4)
        right.columnconfigure(0, weight=1)
        right.rowconfigure(1, weight=2)
        right.rowconfigure(2, weight=1)

        info = ttk.LabelFrame(right, text="Информация о пакете", padding=8)
        info.grid(row=0, column=0, sticky="ew")
        info.columnconfigure(1, weight=1)

        self.fields: dict[str, ttk.Label] = {}
        rows = [
            ("name", "Имя:"),
            ("version", "Версия:"),
            ("id", "ID:"),
            ("created", "Создан:"),
            ("size", "Размер пакета:"),
            ("total", "Суммарный размер:"),
            ("files", "Файлов:"),
            ("compressed", "Сжатие:"),
        ]
        for row, (key, title) in enumerate(rows):
            ttk.Label(info, text=title).grid(
                row=row, column=0, sticky="nw", padx=(0, 10), pady=1
            )
            value = ttk.Label(info, text="—", wraplength=500, justify="left")
            value.grid(row=row, column=1, sticky="w", pady=1)
            self.fields[key] = value

        sha_row = ttk.Frame(info)
        sha_row.grid(row=len(rows), column=1, sticky="ew", pady=1)
        sha_row.columnconfigure(0, weight=1)
        self.sha_var = tk.StringVar(value="—")
        ttk.Entry(sha_row, textvariable=self.sha_var, state="readonly").grid(
            row=0, column=0, sticky="ew"
        )
        ttk.Button(
            sha_row, text="Копировать", width=12, command=self._copy_sha
        ).grid(row=0, column=1, padx=(6, 0))
        ttk.Label(info, text="SHA-256:").grid(
            row=len(rows), column=0, sticky="nw", padx=(0, 10), pady=1
        )

        files_frame = ttk.LabelFrame(right, text="Файлы в пакете", padding=6)
        files_frame.grid(row=1, column=0, sticky="nsew", pady=(6, 0))
        files_frame.columnconfigure(0, weight=1)
        files_frame.rowconfigure(0, weight=1)
        self.entries_tree = ttk.Treeview(
            files_frame, columns=("path", "size", "crc"), show="headings"
        )
        self.entries_tree.heading("path", text="Путь в пакете")
        self.entries_tree.heading("size", text="Размер")
        self.entries_tree.heading("crc", text="CRC32")
        self.entries_tree.column("path", width=420, anchor="w")
        self.entries_tree.column("size", width=90, anchor="e")
        self.entries_tree.column("crc", width=90, anchor="w")
        self.entries_tree.grid(row=0, column=0, sticky="nsew")
        entries_scroll = ttk.Scrollbar(
            files_frame, orient="vertical", command=self.entries_tree.yview
        )
        entries_scroll.grid(row=0, column=1, sticky="ns")
        self.entries_tree.configure(yscrollcommand=entries_scroll.set)

        meta_frame = ttk.LabelFrame(right, text="Метаданные", padding=6)
        meta_frame.grid(row=2, column=0, sticky="nsew", pady=(6, 0))
        meta_frame.columnconfigure(0, weight=1)
        meta_frame.rowconfigure(0, weight=1)
        self.meta_text = tk.Text(
            meta_frame, height=5, wrap="word", font=("Consolas", 9)
        )
        self.meta_text.grid(row=0, column=0, sticky="nsew")
        meta_scroll = ttk.Scrollbar(
            meta_frame, orient="vertical", command=self.meta_text.yview
        )
        meta_scroll.grid(row=0, column=1, sticky="ns")
        self.meta_text.configure(yscrollcommand=meta_scroll.set)
        self.meta_text.config(state="disabled")

        self.status_var = tk.StringVar(value="Готово")
        ttk.Label(
            self, textvariable=self.status_var, anchor="w", padding=(8, 2)
        ).grid(row=2, column=0, columnspan=2, sticky="ew")

    # ------------------------------------------------------------- данные

    def refresh(self, select_last: bool = False) -> None:
        rows = self.conn.execute(
            "SELECT id, name, version, size_bytes, created_at "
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
                    format_size(row["size_bytes"]),
                    row["created_at"],
                ),
            )
        self.count_label.config(text=f"Пакетов: {len(rows)}")

        if not rows:
            self._clear_details()
            self.status_var.set("В базе пока нет пакетов")
            return

        ids = [str(row["id"]) for row in rows]
        if select_last:
            target = ids[-1]
        elif self.current_id is not None and str(self.current_id) in ids:
            target = str(self.current_id)
        else:
            target = ids[0]
        self.tree.selection_set(target)
        self.tree.focus(target)
        self.show_selected()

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
            "SELECT data FROM packages WHERE id = ?", (pid,)
        ).fetchone()
        if row is None:
            return
        try:
            pkg = parse_package(bytes(row["data"]))
        except PackageError as exc:
            self.status_var.set(f"Ошибка пакета: {exc}")
            return

        self.current_id = pid
        created = datetime.fromtimestamp(pkg.created_at).strftime("%Y-%m-%d %H:%M:%S")
        self.fields["name"].config(text=pkg.name)
        self.fields["version"].config(text=pkg.version)
        self.fields["id"].config(text=str(pid))
        self.fields["created"].config(text=created)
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

        self.meta_text.config(state="normal")
        self.meta_text.delete("1.0", "end")
        self.meta_text.insert(
            "1.0", json.dumps(pkg.meta, ensure_ascii=False, indent=2)
        )
        self.meta_text.config(state="disabled")

        self.status_var.set(
            f"«{pkg.name}» {pkg.version}: файлов {len(pkg.entries)}, "
            f"{format_size(pkg.size_bytes)}"
        )

    def _clear_details(self) -> None:
        self.current_id = None
        for label in self.fields.values():
            label.config(text="—")
        self.sha_var.set("—")
        self.entries_tree.delete(*self.entries_tree.get_children())
        self.meta_text.config(state="normal")
        self.meta_text.delete("1.0", "end")
        self.meta_text.config(state="disabled")

    # ------------------------------------------------------------- действия

    def add_demo(self) -> None:
        max_id = self.conn.execute("SELECT coalesce(max(id), 0) FROM packages").fetchone()[0]
        number = int(max_id) + 1
        blob = build_package(
            f"package-{number}",
            "1.0",
            {
                "note.txt": f"Пакет номер {number}\n".encode("utf-8"),
                "blob.bin": bytes([number % 256]) * (64 * number),
            },
            {"author": "кнопка «Добавить демо-пакет»"},
        )
        insert_package(self.conn, blob)
        self.refresh(select_last=True)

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


def main() -> None:
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
