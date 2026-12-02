# PGPK — бинарные пакеты в PostgreSQL

Одностраничное десктопное приложение на Python: собирает выбранные файлы и папки
в один бинарный пакет формата **PGPK**, кладёт его в PostgreSQL (колонка `BYTEA`),
показывает содержимое, извлекает, проверяет целостность и удаляет. PostgreSQL
поднимается прямо из интерфейса через Docker.

![Python](https://img.shields.io/badge/python-3.10%2B-blue)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-12%2B-336791)

## Возможности

- **Свой бинарный формат** `PGPK v1`: оглавление, смещения, размеры, CRC32 каждого
  файла, опциональное сжатие zlib и SHA-256 всего пакета.
- **GUI на Tkinter**: три вкладки — создание пакета, список пакетов в БД, журнал.
- **PostgreSQL в Docker**: кнопка поднимает контейнер `postgres:16-alpine`,
  ждёт готовности сервера и подключается.
- **Без зависаний**: запросы и упаковка файлов идут в фоновом потоке с asyncio-циклом
  и пулом asyncpg, UI обновляется через потокобезопасную очередь.
- **Проверка целостности** при вставке, извлечении и сохранении: SHA-256 пакета +
  CRC32 каждого файла.
- **Защита от path traversal**: пакет не может записать файл вне целевого каталога.
- **Управление пакетами**: содержимое, извлечение на диск, проверка, сохранение
  в `.pgpk`, удаление, замена по паре `(name, version)`.
- **Окно «Информация о пакетах»**: отдельная форма со списком пакетов и
  подробностями — метаданные, оглавление файлов, SHA-256 с копированием.

## Формат пакета PGPK v1

Все числа — little-endian.

| Смещение | Размер | Поле |
|---------:|-------:|------|
| 0 | 4 | магия `PGPK` |
| 4 | 2 | версия формата (uint16) = 1 |
| 6 | 1 | флаги: бит 0 — payload сжат zlib |
| 7 | 1 | резерв = 0 |
| 8 | 8 | `created_at`, unix-время (int64) |
| 16 | 4 | длина метаданных (uint32) |
| 20 | N | метаданные: JSON UTF-8 `{"name", "version", ...}` |
| 20+N | 4 | число файлов (uint32) |
| … | … | оглавление: `path_len` uint16, `path` UTF-8, `offset` uint64, `size` uint64, `crc32` uint32 |
| … | M | payload: конкатенация содержимого файлов (сжата целиком, если выставлен флаг) |
| конец | 32 | SHA-256 всех предыдущих байтов |

## Установка

```bash
pip install asyncpg
python pgpack.py
```

Требования: Python 3.10+, PostgreSQL 12+, для Docker-режима — запущенный Docker Desktop.

## PostgreSQL в Docker

Кнопка **«Поднять PostgreSQL в Docker»** выполняет:

```bash
docker run -d --name pgpack-postgres \
  -e POSTGRES_USER=pgpack \
  -e POSTGRES_PASSWORD=pgpack \
  -e POSTGRES_DB=pgpack \
  -v pgpack-postgres-data:/var/lib/postgresql/data \
  -p 55432:5432 \
  postgres:16-alpine
```

и ждёт, пока сервер начнёт принимать соединения. Данные сохраняются в томе
`pgpack-postgres-data`, так что перезапуск контейнера их не теряет.

DSN по умолчанию:

```
postgresql://pgpack:pgpack@127.0.0.1:55432/pgpack
```

Остановить контейнер можно кнопкой **«Остановить контейнер»** или командой
`docker stop pgpack-postgres`.

## Как пользоваться

1. Запустите приложение и подключитесь к БД (или поднимите её в Docker).
2. Вкладка **«Создать пакет»**: добавьте файлы/папки, укажите имя, версию и
   метаданные JSON, при необходимости включите сжатие и замену существующего
   пакета, нажмите **«Собрать и отправить в PostgreSQL»**.
3. Вкладка **«Пакеты в БД»**: выберите пакет и посмотрите содержимое, извлеките
   файлы, проверьте целостность, сохраните `.pgpk` или удалите запись.
4. Вкладка **«Журнал»**: история операций с таймстампами.

## Схема таблицы

```sql
CREATE TABLE binary_packages (
    id          BIGSERIAL PRIMARY KEY,
    name        TEXT        NOT NULL,
    version     TEXT        NOT NULL,
    size_bytes  BIGINT      NOT NULL,
    sha256      TEXT        NOT NULL,
    entries     JSONB       NOT NULL DEFAULT '[]'::jsonb,
    meta        JSONB       NOT NULL DEFAULT '{}'::jsonb,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    data        BYTEA       NOT NULL,
    CONSTRAINT binary_packages_name_version_key UNIQUE (name, version)
);
```

## Использование как библиотеки

Файл можно импортировать и использовать без GUI:

```python
import asyncio
import asyncpg
import pgpack

async def main():
    pool = await asyncpg.create_pool("postgresql://pgpack:pgpack@127.0.0.1:55432/pgpack")
    await pgpack.ensure_schema(pool)

    blob = pgpack.build_package("demo", "1.0", {"readme.txt": b"hello"})
    info = await pgpack.insert_package(pool, blob)
    print("id:", info["id"])

    await pgpack.extract_package(pool, info["id"], "out")
    await pgpack.delete_package(pool, info["id"])
    await pool.close()

asyncio.run(main())
```

Ключевые функции: `build_package`, `parse_package`, `collect_files`,
`ensure_schema`, `insert_package`, `list_packages`, `describe_package`,
`extract_package`, `save_package`, `delete_package`.

## Простые примеры

- [`examples/db_config.py`](examples/db_config.py) — настройки подключения в одном
  месте: host, port, user, password, database и готовый `DSN`. Переопределяется
  переменной окружения `PGPACK_DSN`.
- [`examples/check_connection.py`](examples/check_connection.py) — проверка
  подключения: версия сервера и число таблиц.
- [`examples/simple_db.py`](examples/simple_db.py) — консольный CRUD через asyncpg:
  подключение, таблица `notes`, вставка, чтение, обновление, удаление.
- [`examples/simple_tkinter_db.py`](examples/simple_tkinter_db.py) — то же самое
  в окне Tkinter через синхронный psycopg 3: добавить заметку, удалить выбранную,
  обновить список.
- [`sqlite/sqlite_packages.py`](sqlite/sqlite_packages.py) — отдельная папка
  с формой пакетов на SQLite: без Docker и PostgreSQL, только стандартная
  библиотека. «Новый пакет…» создаёт шапку (имя, версия, автор, описание) и
  таблицу полей как в DBeaver: строки добавляются/удаляются и переставляются,
  ячейки редактируются двойным кликом — имя, тип («размер (байт)» или
  «последовательность (hex)»), размер, значение. «Заполнить данные…» открывает
  окно заполнения, которое идёт по полям по одному: «← Назад» / «Далее →», а
  кнопка **«Данные…»** открывает для текущего поля отдельное окно редактора с
  двумя способами ввода — **«Руками»** (hex-текст с пробелами и «0x») и
  **«Редактор»** (hex-сетка 16 байт в строке с ASCII и навигацией); внизу —
  hex-дамп пакета. Все данные хранятся только в SQLite и внутри пакета,
  без сторонних файлов.
  Собранный пакет попадает в очередь отправки, кнопки «Отправить»
  меняют статус на «отправлен». При первом запуске создаёт `packages.db` и два
  демо-пакета.
- [`sqlite/test_console.py`](sqlite/test_console.py) — два пульта для проведения
  тестов: «Пульт тестирования» (логирование, запуск тестов и сценариев,
  автоматоны, выборка каналов) и «Пульт команд» (команды, ожидаемые ответы
  с галочками, лог, запуск по каналам).

```bash
pip install -r requirements.txt
python examples/check_connection.py
python examples/simple_db.py
python examples/simple_tkinter_db.py
python sqlite/sqlite_packages.py
python sqlite/test_console.py
```

## Ограничения

- `BYTEA` в PostgreSQL — до 1 ГБ на значение; для файлов больше лимита нужны
  large objects (`lo`), здесь не реализованы.
- Пара `(name, version)` уникальна; для перезаписи включите «Заменить…».
- Логин и пароль `pgpack/pgpack` — только для локальной разработки.
- Docker-режим требует запущенного Docker Desktop (WSL2 на Windows).
