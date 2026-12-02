"""Проверка подключения к PostgreSQL.

Настройки берутся из соседнего файла db_config.py, менять этот скрипт не нужно.

Запуск:
    python examples/check_connection.py
"""

import psycopg

from db_config import DSN


def main() -> None:
    print("Подключаюсь:", DSN.rsplit("@", 1)[-1])  # без логина и пароля
    with psycopg.connect(DSN) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT version()")
            print("Успешно:", cur.fetchone()[0])
            cur.execute(
                "SELECT count(*) FROM information_schema.tables "
                "WHERE table_schema = 'public'"
            )
            print("Таблиц в схеме public:", cur.fetchone()[0])


if __name__ == "__main__":
    main()
