"""Настройки подключения к PostgreSQL — в одном месте.

Все примеры импортируют DSN отсюда:

    from db_config import DSN

Значения можно не менять в коде, а переопределить переменной окружения:

    set PGPACK_DSN=postgresql://user:pass@host:5432/dbname
    python examples/check_connection.py
"""

import os

HOST = "127.0.0.1"
PORT = 55432
USER = "pgpack"
PASSWORD = "pgpack"
DATABASE = "pgpack"

DSN = (
    os.environ.get("PGPACK_DSN")
    or f"postgresql://{USER}:{PASSWORD}@{HOST}:{PORT}/{DATABASE}"
)
