"""Простой пример работы с PostgreSQL через asyncpg.

Что делает:
  1. подключается к базе;
  2. создаёт таблицу notes;
  3. вставляет, читает, обновляет и удаляет одну запись.

Запуск:
    python simple_db.py

Нужен запущенный PostgreSQL из проекта (контейнер pgpack-postgres, порт 55432).
Параметры подключения — в db_config.py.
Установка драйвера: pip install asyncpg
"""

import asyncio

import asyncpg

from db_config import DSN


async def main() -> None:
    # 1. Подключение. Одно соединение на скрипт — для примера достаточно.
    conn = await asyncpg.connect(DSN)
    try:
        # 2. Таблица. IF NOT EXISTS — чтобы пример можно было запускать повторно.
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS notes (
                id   SERIAL PRIMARY KEY,
                text TEXT NOT NULL
            )
            """
        )

        # 3. Вставка. $1 — плейсхолдер, значение передаётся отдельным аргументом.
        note_id = await conn.fetchval(
            "INSERT INTO notes (text) VALUES ($1) RETURNING id",
            "привет, база",
        )
        print(f"3. Вставлена запись id={note_id}")

        # 4. Чтение. fetch() возвращает список записей, к полям — по имени.
        rows = await conn.fetch("SELECT id, text FROM notes ORDER BY id")
        print("4. Все записи:")
        for row in rows:
            print(f"   id={row['id']}  text={row['text']!r}")

        # 5. Обновление.
        await conn.execute(
            "UPDATE notes SET text = $1 WHERE id = $2",
            "текст обновлён",
            note_id,
        )
        updated = await conn.fetchrow("SELECT text FROM notes WHERE id = $1", note_id)
        print(f"5. После UPDATE: {updated['text']!r}")

        # 6. Удаление.
        await conn.execute("DELETE FROM notes WHERE id = $1", note_id)
        left = await conn.fetchval("SELECT count(*) FROM notes")
        print(f"6. После DELETE записей в таблице: {left}")
    finally:
        # 7. Соединение нужно закрыть.
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
