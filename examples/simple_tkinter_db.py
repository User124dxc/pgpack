"""Простой пример: окно Tkinter + PostgreSQL через psycopg 3.

Что умеет:
  * список заметок из таблицы notes;
  * добавление заметки;
  * удаление выбранной;
  * обновление списка.

Запуск:
    pip install "psycopg[binary]"
    python simple_tkinter_db.py

Нужен запущенный PostgreSQL из проекта (контейнер pgpack-postgres, порт 55432).
Параметры подключения — в db_config.py.
"""

import tkinter as tk
from tkinter import messagebox, ttk

import psycopg

from db_config import DSN


class App(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Заметки — PostgreSQL")
        self.geometry("560x420")
        self.minsize(420, 300)

        # autocommit=True — чтобы не писать conn.commit() после каждого запроса.
        self.conn = psycopg.connect(DSN, autocommit=True)
        self.rows: list[tuple[int, str]] = []
        self._create_table()

        top = ttk.Frame(self, padding=8)
        top.pack(fill="x")
        self.text_var = tk.StringVar()
        entry = ttk.Entry(top, textvariable=self.text_var)
        entry.pack(side="left", fill="x", expand=True)
        entry.bind("<Return>", lambda _event: self.add_note())
        ttk.Button(top, text="Добавить", command=self.add_note).pack(
            side="left", padx=(6, 0)
        )

        body = ttk.Frame(self, padding=(8, 0))
        body.pack(fill="both", expand=True)
        self.listbox = tk.Listbox(body, font=("Consolas", 11))
        self.listbox.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(body, orient="vertical", command=self.listbox.yview)
        scroll.pack(side="left", fill="y")
        self.listbox.configure(yscrollcommand=scroll.set)

        bottom = ttk.Frame(self, padding=8)
        bottom.pack(fill="x")
        ttk.Button(bottom, text="Удалить выбранное", command=self.delete_selected).pack(
            side="left"
        )
        ttk.Button(bottom, text="Обновить", command=self.refresh).pack(side="left", padx=6)
        self.status = ttk.Label(bottom, text="", anchor="w")
        self.status.pack(side="left", padx=6)

        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.refresh()
        entry.focus_set()

    # --- работа с базой ---------------------------------------------------

    def _create_table(self) -> None:
        with self.conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS notes (
                    id   SERIAL PRIMARY KEY,
                    text TEXT NOT NULL
                )
                """
            )

    def refresh(self) -> None:
        with self.conn.cursor() as cur:
            cur.execute("SELECT id, text FROM notes ORDER BY id")
            self.rows = cur.fetchall()

        self.listbox.delete(0, tk.END)
        for note_id, text in self.rows:
            self.listbox.insert(tk.END, f"{note_id:>3}  {text}")
        self.status.config(text=f"Записей: {len(self.rows)}")

    def add_note(self) -> None:
        text = self.text_var.get().strip()
        if not text:
            return
        try:
            with self.conn.cursor() as cur:
                cur.execute("INSERT INTO notes (text) VALUES (%s)", (text,))
        except psycopg.Error as exc:
            messagebox.showerror("Ошибка БД", str(exc))
            return
        self.text_var.set("")
        self.refresh()

    def delete_selected(self) -> None:
        selection = self.listbox.curselection()
        if not selection:
            return
        note_id = self.rows[selection[0]][0]
        try:
            with self.conn.cursor() as cur:
                cur.execute("DELETE FROM notes WHERE id = %s", (note_id,))
        except psycopg.Error as exc:
            messagebox.showerror("Ошибка БД", str(exc))
            return
        self.refresh()

    def on_close(self) -> None:
        self.conn.close()
        self.destroy()


if __name__ == "__main__":
    try:
        App().mainloop()
    except psycopg.Error as exc:
        messagebox.showerror(
            "Нет соединения",
            f"Не удалось подключиться к PostgreSQL:\n{exc}\n\n"
            "Запущен ли контейнер pgpack-postgres?",
        )
