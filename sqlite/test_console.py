"""Два пульта для проведения тестов.

Интерфейс 1 — «Пульт тестирования»:
  * Логирование;
  * Запуск тестов: обычный / сценарий;
  * Автоматон Роботов — список автоматонов;
  * Выборка каналов: Основной / Резервный / Оба;
  * Запуск сценариев (5 кнопок).

Интерфейс 2 — «Пульт команд»:
  * Запуск команд (две кнопки);
  * Ожидаемый ответ — четыре варианта с галочками;
  * Лог;
  * Список каналов: канал 1, канал 2, оба канала.

Запуск:
    python sqlite/test_console.py
"""

import tkinter as tk
from datetime import datetime
from tkinter import messagebox, ttk


class TestConsole(tk.Toplevel):
    """Пульт тестирования: логирование, тесты, сценарии, каналы."""

    def __init__(self, master) -> None:
        super().__init__(master)
        self.title("Пульт тестирования")
        self.geometry("1080x720")
        self.minsize(900, 600)
        self.transient(master.winfo_toplevel())

        self.channel_var = tk.StringVar(value="оба")
        self.status_var = tk.StringVar(value="Готово")

        body = ttk.Frame(self, padding=8)
        body.pack(fill="both", expand=True)

        left = ttk.Frame(body)
        left.pack(side="left", fill="both", expand=True, padx=(0, 6))
        right = ttk.Frame(body)
        right.pack(side="left", fill="both", expand=True)

        # --- Логирование
        log_frame = ttk.LabelFrame(left, text="Логирование", padding=6)
        log_frame.pack(fill="both", expand=True)
        self.log_text = tk.Text(
            log_frame, wrap="word", font=("Consolas", 9), state="disabled"
        )
        log_scroll = ttk.Scrollbar(
            log_frame, orient="vertical", command=self.log_text.yview
        )
        log_scroll.pack(side="right", fill="y")
        self.log_text.pack(side="left", fill="both", expand=True)
        self.log_text.configure(yscrollcommand=log_scroll.set)

        # --- Выборка каналов
        channels = ttk.LabelFrame(left, text="Выборка каналов", padding=6)
        channels.pack(fill="x", pady=(6, 0))
        for title, value in (
            ("Основной", "основной"),
            ("Резервный", "резервный"),
            ("Оба", "оба"),
        ):
            ttk.Radiobutton(
                channels,
                text=title,
                value=value,
                variable=self.channel_var,
                command=self._channel_changed,
            ).pack(fill="x", pady=2)

        # --- Запуск тестов
        tests = ttk.LabelFrame(right, text="Запуск тестов", padding=6)
        tests.pack(fill="x")
        ttk.Button(
            tests,
            text="Запуск теста (обычный)",
            command=lambda: self._run_test("обычный"),
        ).pack(fill="x", pady=2)
        ttk.Button(
            tests,
            text="Запуск теста (сценарий)",
            command=lambda: self._run_test("сценарий"),
        ).pack(fill="x", pady=2)

        # --- Автоматон Роботов
        robots = ttk.LabelFrame(right, text="Автоматон Роботов", padding=6)
        robots.pack(fill="x", pady=(6, 0))
        ttk.Button(
            robots, text="Список автоматонов", command=self._show_robots
        ).pack(fill="x", pady=2)

        # --- Запуск сценариев
        scenarios = ttk.LabelFrame(right, text="Запуск сценариев", padding=6)
        scenarios.pack(fill="both", expand=True, pady=(6, 0))
        for number in range(1, 6):
            ttk.Button(
                scenarios,
                text=f"Запуск сценария {number}",
                command=lambda n=number: self._run_scenario(n),
            ).pack(fill="x", pady=2)

        ttk.Label(
            self, textvariable=self.status_var, anchor="w", padding=(8, 2)
        ).pack(side="bottom", fill="x")

        self._log("Пульт тестирования запущен")
        self._log("Канал: оба")

    # ------------------------------------------------------------- действия
    def _log(self, message: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        self.log_text.config(state="normal")
        self.log_text.insert("end", f"[{stamp}] {message}\n")
        self.log_text.see("end")
        self.log_text.config(state="disabled")

    def _channel_changed(self) -> None:
        labels = {"основной": "Основной", "резервный": "Резервный", "оба": "Оба"}
        name = labels[self.channel_var.get()]
        self.status_var.set(f"Канал: {name}")
        self._log(f"Выбран канал: {name}")

    def _run_test(self, kind: str) -> None:
        self._log(f"Запуск теста ({kind}), канал: {self.channel_var.get()}")
        self.status_var.set(f"Тест ({kind}) запущен")

    def _show_robots(self) -> None:
        robots = ["Robot-01", "Robot-02", "Robot-03"]
        self._log("Список автоматонов: " + ", ".join(robots))
        self.status_var.set(f"Автоматонов: {len(robots)}")
        messagebox.showinfo("Автоматон Роботов", "\n".join(robots), parent=self)

    def _run_scenario(self, number: int) -> None:
        self._log(f"Запуск сценария №{number}")
        self.status_var.set(f"Сценарий №{number} запущен")


class CommandConsole(tk.Toplevel):
    """Пульт команд: запуск команд и ожидаемые ответы по каналам."""

    def __init__(self, master) -> None:
        super().__init__(master)
        self.title("Пульт команд")
        self.geometry("1000x700")
        self.minsize(860, 560)
        self.transient(master.winfo_toplevel())

        self.status_var = tk.StringVar(value="Готово")
        self.answers: dict[int, tk.BooleanVar] = {}

        body = ttk.Frame(self, padding=8)
        body.pack(fill="both", expand=True)

        left = ttk.Frame(body)
        left.pack(side="left", fill="both", expand=True, padx=(0, 6))
        right = ttk.Frame(body)
        right.pack(side="left", fill="both", expand=True)

        # --- Запуск команд
        commands = ttk.LabelFrame(left, text="Запуск команд", padding=6)
        commands.pack(fill="x")
        ttk.Button(
            commands,
            text="Запуск команды один",
            command=lambda: self._send_command(1),
        ).pack(fill="x", pady=2)
        ttk.Button(
            commands,
            text="Запуск команды два",
            command=lambda: self._send_command(2),
        ).pack(fill="x", pady=2)

        # --- Лог
        log_frame = ttk.LabelFrame(left, text="Лог", padding=6)
        log_frame.pack(fill="both", expand=True, pady=(6, 0))
        self.log_text = tk.Text(
            log_frame, wrap="word", font=("Consolas", 9), state="disabled"
        )
        log_scroll = ttk.Scrollbar(
            log_frame, orient="vertical", command=self.log_text.yview
        )
        log_scroll.pack(side="right", fill="y")
        self.log_text.pack(side="left", fill="both", expand=True)
        self.log_text.configure(yscrollcommand=log_scroll.set)

        # --- Ожидаемый ответ
        answers = ttk.LabelFrame(right, text="Ожидаемый ответ", padding=6)
        answers.pack(fill="x")
        variants = (
            "Ответ команды один",
            "Ответ команды два",
            "Ответ команды ТРИ",
            "Ответ команды четыре",
        )
        for number, text in enumerate(variants, start=1):
            row = ttk.Frame(answers)
            row.pack(fill="x", pady=2)
            variable = tk.BooleanVar(value=True)
            self.answers[number] = variable
            ttk.Checkbutton(row, text=text, variable=variable).pack(
                side="left", fill="x", expand=True
            )
            ttk.Label(row, text=f"#{number}", foreground="#666666").pack(
                side="right"
            )

        # --- Список каналов
        channels = ttk.LabelFrame(right, text="Список каналов", padding=6)
        channels.pack(fill="both", expand=True, pady=(6, 0))
        ttk.Button(
            channels,
            text="Запуск по каналу 1",
            command=lambda: self._run_channel(1),
        ).pack(fill="x", pady=2)
        ttk.Button(
            channels,
            text="Запуск по каналу 2",
            command=lambda: self._run_channel(2),
        ).pack(fill="x", pady=2)
        ttk.Button(
            channels,
            text="Запуск по обоим каналам",
            command=lambda: self._run_channel(0),
        ).pack(fill="x", pady=2)

        ttk.Label(
            self, textvariable=self.status_var, anchor="w", padding=(8, 2)
        ).pack(side="bottom", fill="x")

        self._log("Пульт команд запущен")

    # ------------------------------------------------------------- действия
    def _log(self, message: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        self.log_text.config(state="normal")
        self.log_text.insert("end", f"[{stamp}] {message}\n")
        self.log_text.see("end")
        self.log_text.config(state="disabled")

    def _checked_answers(self) -> list[str]:
        names = {
            1: "Ответ команды один",
            2: "Ответ команды два",
            3: "Ответ команды ТРИ",
            4: "Ответ команды четыре",
        }
        return [
            names[number]
            for number, variable in self.answers.items()
            if variable.get()
        ]

    def _send_command(self, number: int) -> None:
        self._log(f"Запуск команды №{number}")
        self.status_var.set(f"Команда №{number} отправлена")

    def _run_channel(self, channel: int) -> None:
        if channel == 0:
            target = "оба канала"
        else:
            target = f"канал {channel}"
        checked = self._checked_answers()
        self._log(
            f"Запуск по {target}; ожидаемые ответы: "
            + (", ".join(checked) if checked else "нет")
        )
        self.status_var.set(f"Запуск по {target}")


class Launcher(tk.Tk):
    """Окно выбора пульта."""

    def __init__(self) -> None:
        super().__init__()
        self.title("Тестовые пульты")
        self.geometry("560x260")
        self.minsize(480, 220)

        frame = ttk.Frame(self, padding=16)
        frame.pack(fill="both", expand=True)
        ttk.Label(
            frame,
            text="Выберите пульт для проведения тестов",
            font=("Segoe UI", 11, "bold"),
        ).pack(anchor="w", pady=(0, 10))
        ttk.Button(
            frame, text="Пульт тестирования", command=lambda: TestConsole(self)
        ).pack(fill="x", pady=3)
        ttk.Button(
            frame, text="Пульт команд", command=lambda: CommandConsole(self)
        ).pack(fill="x", pady=3)
        ttk.Button(frame, text="Выход", command=self.destroy).pack(
            fill="x", pady=(10, 0)
        )

        self.status_var = tk.StringVar(value="Готово")
        ttk.Label(
            self, textvariable=self.status_var, anchor="w", padding=(16, 0, 16, 10)
        ).pack(side="bottom", fill="x")


def main() -> None:
    Launcher().mainloop()


if __name__ == "__main__":
    main()
