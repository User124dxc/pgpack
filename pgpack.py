#!/usr/bin/env python3
"""PGPK — бинарные пакеты в PostgreSQL, GUI на Tkinter, PostgreSQL в Docker.

Один файл делает всё:
  1. собирает выбранные файлы и папки в один бинарный пакет формата PGPK;
  2. кладёт пакет в PostgreSQL (таблица binary_packages, колонка data BYTEA);
  3. показывает пакеты из БД: содержимое, извлечение, проверка, удаление;
  4. умеет поднять и остановить PostgreSQL в Docker (docker run postgres:16-alpine).

Установка
---------
    pip install asyncpg
    python pgpack.py

Для работы с Docker нужен запущенный Docker Desktop. Кнопка
«Поднять PostgreSQL в Docker» создаёт контейнер pgpack-postgres
с портом 55432 и БД pgpack/pgpack.

Формат пакета PGPK v1
---------------------
    смещение  размер  поле
    0         4       магия "PGPK"
    4         2       версия формата (uint16 LE) = 1
    6         1       флаги (бит 0 — payload сжат zlib)
    7         1       резерв = 0
    8         8       created_at, unix-время (int64 LE)
    16        4       длина метаданных в байтах (uint32 LE)
    20        N       метаданные — JSON UTF-8 {"name", "version", ...}
    20+N      4       число файлов (uint32 LE)
    ...       ...     оглавление: для каждого файла
                        path_len uint16, path UTF-8,
                        offset uint64, size uint64, crc32 uint32
    ...       M       payload: конкатенация содержимого файлов
                      (если флаг zlib — сжато целиком)
    конец     32      SHA-256 всех предыдущих байтов

Ограничения
-----------
  * BYTEA в PostgreSQL — до 1 ГБ на значение; для больших файлов
    нужны large objects (lo), здесь они не используются;
  * пара (name, version) уникальна; в GUI есть «Заменить, если есть»;
  * один пакет = одна строка таблицы, извлечение проверяет CRC32 и SHA-256.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import queue
import struct
import subprocess
import sys
import threading
import time
import zlib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

try:
    import asyncpg
except ImportError:  # драйвер нужен только для PostgreSQL, формат PGPK — нет
    asyncpg = None  # type: ignore[assignment]

APP_TITLE = "PGPK — бинарные пакеты в PostgreSQL"

DEFAULT_DSN = "postgresql://pgpack:pgpack@127.0.0.1:55432/pgpack"
DOCKER_CONTAINER = "pgpack-postgres"
DOCKER_IMAGE = "postgres:16-alpine"
DOCKER_HOST_PORT = 55432
DOCKER_USER = "pgpack"
DOCKER_PASSWORD = "pgpack"
DOCKER_DB = "pgpack"

MAGIC = b"PGPK"
FORMAT_VERSION = 1
FLAG_ZLIB = 0x01
HEADER = struct.Struct("<4sHBBqI")
DIGEST_SIZE = 32
BYTEA_LIMIT = 1024 ** 3


# --------------------------------------------------------------------------
# Бинарный формат
# --------------------------------------------------------------------------


class PackageError(Exception):
    """Ошибка формата или содержимого пакета."""


class DockerError(Exception):
    """Ошибка работы с Docker."""


def format_size(num: float) -> str:
    if num < 1024:
        return f"{int(num)} Б"
    for unit in ("КиБ", "МиБ", "ГиБ", "ТиБ"):
        num /= 1024.0
        if num < 1024:
            return f"{num:.1f} {unit}"
    return f"{num:.1f} ПиБ"


@dataclass
class Entry:
    path: str
    offset: int
    size: int
    crc32: int
    data: bytes = b""


class Package:
    def __init__(
        self,
        name: str,
        version: str,
        created_at: int,
        meta: dict,
        entries: list[Entry],
        compressed: bool,
        sha256: str,
        size_bytes: int,
    ) -> None:
        self.name = name
        self.version = version
        self.created_at = created_at
        self.meta = meta
        self.entries = entries
        self.compressed = compressed
        self.sha256 = sha256
        self.size_bytes = size_bytes

    def total_size(self) -> int:
        return sum(entry.size for entry in self.entries)

    def extract(self, target_dir: str | Path) -> list[Path]:
        base = Path(target_dir)
        base.mkdir(parents=True, exist_ok=True)
        written: list[Path] = []
        for entry in self.entries:
            destination = safe_join(base, entry.path)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(entry.data)
            written.append(destination)
        return written


def safe_join(base: Path, relative: str) -> Path:
    """Безопасно соединить базовый каталог и относительный путь из пакета."""
    rel = relative.replace("\\", "/")
    if not rel or rel.startswith("/"):
        raise PackageError(f"недопустимый путь в пакете: «{relative}»")
    parts = rel.split("/")
    if any(part in ("", ".", "..") for part in parts) or ":" in parts[0]:
        raise PackageError(f"недопустимый путь в пакете: «{relative}»")
    base_resolved = base.resolve()
    destination = (base / rel).resolve()
    if destination != base_resolved and not destination.is_relative_to(base_resolved):
        raise PackageError(f"путь выходит за пределы каталога: «{relative}»")
    return destination


def _unique_name(name: str, taken: set[str]) -> str:
    if name not in taken:
        return name
    stem, dot, ext = name.rpartition(".")
    if not dot:
        stem, ext = name, ""
    index = 2
    while True:
        candidate = f"{stem} ({index})" + (f".{ext}" if ext else "")
        if candidate not in taken:
            return candidate
        index += 1


def collect_files(sources: list[str]) -> dict[str, bytes]:
    """Прочитать файлы/папки в словарь {путь в пакете: содержимое}."""
    files: dict[str, bytes] = {}
    taken: set[str] = set()
    for raw in sources:
        path = Path(raw)
        try:
            if path.is_dir():
                root = path.name or "folder"
                for child in sorted(path.rglob("*")):
                    if child.is_file():
                        arcname = (Path(root) / child.relative_to(path)).as_posix()
                        arcname = _unique_name(arcname, taken)
                        taken.add(arcname)
                        files[arcname] = child.read_bytes()
            elif path.is_file():
                arcname = _unique_name(path.name, taken)
                taken.add(arcname)
                files[arcname] = path.read_bytes()
        except OSError as exc:
            raise PackageError(f"не удалось прочитать «{raw}»: {exc}") from exc
    return files


def build_package(
    name: str,
    version: str,
    files: dict[str, bytes],
    meta: dict | None = None,
    compress: bool = True,
) -> bytes:
    """Собрать бинарный пакет PGPK из словаря {путь: данные}."""
    if not name or not version:
        raise PackageError("имя и версия пакета обязательны")
    if not files:
        raise PackageError("список файлов пуст")

    created = int(time.time())
    entries: list[Entry] = []
    payload_parts: list[bytes] = []
    offset = 0
    for arcname, data in files.items():
        raw = bytes(data)
        entries.append(Entry(arcname, offset, len(raw), zlib.crc32(raw) & 0xFFFFFFFF))
        payload_parts.append(raw)
        offset += len(raw)
    payload = b"".join(payload_parts)

    meta_full = dict(meta or {})
    meta_full.update({"name": name, "version": version, "created_at": created})
    try:
        meta_bytes = json.dumps(
            meta_full, ensure_ascii=False, sort_keys=True
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise PackageError(f"метаданные не сериализуются в JSON: {exc}") from exc

    flags = FLAG_ZLIB if compress else 0
    stored = zlib.compress(payload, 6) if compress else payload

    out = bytearray()
    out += HEADER.pack(MAGIC, FORMAT_VERSION, flags, 0, created, len(meta_bytes))
    out += meta_bytes
    out += struct.pack("<I", len(entries))
    for entry in entries:
        path_bytes = entry.path.encode("utf-8")
        if len(path_bytes) > 0xFFFF:
            raise PackageError(f"слишком длинный путь: «{entry.path}»")
        out += struct.pack("<H", len(path_bytes))
        out += path_bytes
        out += struct.pack("<QQI", entry.offset, entry.size, entry.crc32)
    out += stored
    out += hashlib.sha256(out).digest()
    return bytes(out)


def parse_package(blob: bytes) -> Package:
    """Разобрать и проверить пакет PGPK (SHA-256, оглавление, CRC32)."""
    data = bytes(blob)
    if len(data) < HEADER.size + DIGEST_SIZE:
        raise PackageError("файл слишком короткий для пакета PGPK")
    body, digest = data[:-DIGEST_SIZE], data[-DIGEST_SIZE:]
    if hashlib.sha256(body).digest() != digest:
        raise PackageError("SHA-256 не совпадает — пакет повреждён или изменён")

    magic, version, flags, _reserved, created, meta_len = HEADER.unpack_from(body, 0)
    if magic != MAGIC:
        raise PackageError("это не пакет PGPK (неверная сигнатура)")
    if version != FORMAT_VERSION:
        raise PackageError(f"неподдерживаемая версия формата: {version}")

    pos = HEADER.size
    if pos + meta_len > len(body):
        raise PackageError("повреждён заголовок: метаданные выходят за границы")
    try:
        meta = json.loads(body[pos:pos + meta_len].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PackageError(f"повреждены метаданные: {exc}") from exc
    if not isinstance(meta, dict):
        raise PackageError("метаданные должны быть JSON-объектом")
    pos += meta_len

    if pos + 4 > len(body):
        raise PackageError("повреждён заголовок: нет числа файлов")
    (count,) = struct.unpack_from("<I", body, pos)
    pos += 4

    entries: list[Entry] = []
    for _ in range(count):
        if pos + 2 > len(body):
            raise PackageError("повреждено оглавление пакета")
        (path_len,) = struct.unpack_from("<H", body, pos)
        pos += 2
        if pos + path_len + 20 > len(body):
            raise PackageError("повреждено оглавление пакета")
        try:
            path = body[pos:pos + path_len].decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PackageError("повреждено имя файла в пакете") from exc
        pos += path_len
        offset, size, crc = struct.unpack_from("<QQI", body, pos)
        pos += 20
        entries.append(Entry(path, offset, size, crc))

    stored = body[pos:]
    if flags & FLAG_ZLIB:
        try:
            payload = zlib.decompress(stored)
        except zlib.error as exc:
            raise PackageError(f"не удалось распаковать данные: {exc}") from exc
    else:
        payload = stored

    total = sum(entry.size for entry in entries)
    if len(payload) != total:
        raise PackageError(
            f"размер данных ({len(payload)}) не совпадает с оглавлением ({total})"
        )
    for entry in entries:
        chunk = payload[entry.offset:entry.offset + entry.size]
        if len(chunk) != entry.size:
            raise PackageError(f"не хватает данных для «{entry.path}»")
        if (zlib.crc32(chunk) & 0xFFFFFFFF) != entry.crc32:
            raise PackageError(f"CRC32 не совпадает: «{entry.path}»")
        entry.data = chunk

    return Package(
        name=str(meta.get("name", "?")),
        version=str(meta.get("version", "?")),
        created_at=int(meta.get("created_at", created)),
        meta=meta,
        entries=entries,
        compressed=bool(flags & FLAG_ZLIB),
        sha256=digest.hex(),
        size_bytes=len(data),
    )


# --------------------------------------------------------------------------
# Docker
# --------------------------------------------------------------------------


def docker_available() -> bool:
    try:
        result = subprocess.run(
            ["docker", "version", "--format", "{{.Server.Version}}"],
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def container_state() -> str:
    """running / exited / created / paused / not_found / docker_unavailable."""
    try:
        result = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Status}}", DOCKER_CONTAINER],
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "docker_unavailable"
    if result.returncode != 0:
        return "not_found"
    return result.stdout.strip() or "unknown"


def docker_start_postgres() -> str:
    state = container_state()
    if state == "docker_unavailable":
        raise DockerError(
            "Docker недоступен. Запустите Docker Desktop и повторите попытку."
        )
    if state == "not_found":
        command = [
            "docker", "run", "-d",
            "--name", DOCKER_CONTAINER,
            "-e", f"POSTGRES_USER={DOCKER_USER}",
            "-e", f"POSTGRES_PASSWORD={DOCKER_PASSWORD}",
            "-e", f"POSTGRES_DB={DOCKER_DB}",
            "-v", f"{DOCKER_CONTAINER}-data:/var/lib/postgresql/data",
            "-p", f"{DOCKER_HOST_PORT}:5432",
            DOCKER_IMAGE,
        ]
        try:
            result = subprocess.run(
                command, capture_output=True, text=True, timeout=900
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise DockerError(f"не удалось запустить контейнер: {exc}") from exc
        if result.returncode != 0:
            raise DockerError(
                result.stderr.strip() or "docker run завершился с ошибкой"
            )
        return f"создан {DOCKER_CONTAINER}"
    if state in {"exited", "created", "paused"}:
        try:
            result = subprocess.run(
                ["docker", "start", DOCKER_CONTAINER],
                capture_output=True,
                text=True,
                timeout=180,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise DockerError(f"не удалось запустить контейнер: {exc}") from exc
        if result.returncode != 0:
            raise DockerError(result.stderr.strip() or "docker start завершился с ошибкой")
        return f"запущен {DOCKER_CONTAINER}"
    return f"уже работает {DOCKER_CONTAINER}"


def docker_stop_postgres() -> str:
    state = container_state()
    if state in {"not_found", "docker_unavailable"}:
        return "контейнер не найден"
    try:
        result = subprocess.run(
            ["docker", "stop", DOCKER_CONTAINER],
            capture_output=True,
            text=True,
            timeout=180,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DockerError(f"не удалось остановить контейнер: {exc}") from exc
    if result.returncode != 0:
        raise DockerError(result.stderr.strip() or "docker stop завершился с ошибкой")
    return "контейнер остановлен"


async def wait_for_postgres(dsn: str, timeout: float = 120.0) -> None:
    """Дождаться, пока PostgreSQL примет соединение."""
    if asyncpg is None:
        raise DockerError("Не установлен asyncpg: pip install asyncpg")
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            conn = await asyncpg.connect(dsn)
        except (OSError, asyncpg.PostgresError) as exc:
            last_error = exc
            await asyncio.sleep(1.0)
            continue
        await conn.close()
        return
    raise DockerError(f"PostgreSQL не поднялся за {timeout:.0f} с: {last_error}")


# --------------------------------------------------------------------------
# Работа с PostgreSQL
# --------------------------------------------------------------------------

SCHEMA_STATEMENTS = [
    """CREATE TABLE IF NOT EXISTS binary_packages (
           id BIGSERIAL PRIMARY KEY,
           name TEXT NOT NULL,
           version TEXT NOT NULL,
           size_bytes BIGINT NOT NULL,
           sha256 TEXT NOT NULL,
           entries JSONB NOT NULL DEFAULT '[]'::jsonb,
           meta JSONB NOT NULL DEFAULT '{}'::jsonb,
           created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
           data BYTEA NOT NULL,
           CONSTRAINT binary_packages_name_version_key UNIQUE (name, version)
       )""",
    "CREATE INDEX IF NOT EXISTS binary_packages_name_idx ON binary_packages (name)",
]

INSERT_SQL = """
INSERT INTO binary_packages (name, version, size_bytes, sha256, entries, meta, data)
VALUES ($1, $2, $3, $4, $5::jsonb, $6::jsonb, $7)
ON CONFLICT (name, version) {action}
RETURNING id, created_at
"""

LIST_SQL = """
SELECT id, name, version, size_bytes, sha256, created_at,
       jsonb_array_length(entries) AS file_count
FROM binary_packages
ORDER BY created_at DESC, id DESC
"""


async def ensure_schema(pool: "asyncpg.Pool") -> None:
    async with pool.acquire() as conn:
        for statement in SCHEMA_STATEMENTS:
            await conn.execute(statement)


async def insert_package(
    pool: "asyncpg.Pool", blob: bytes, replace: bool = False
) -> dict:
    pkg = await asyncio.to_thread(parse_package, blob)
    if len(blob) > BYTEA_LIMIT:
        raise PackageError(
            f"пакет {format_size(len(blob))} больше лимита BYTEA ({format_size(BYTEA_LIMIT)})"
        )
    entries_json = json.dumps(
        [
            {"path": entry.path, "size": entry.size, "crc32": entry.crc32}
            for entry in pkg.entries
        ],
        ensure_ascii=False,
    )
    meta_json = json.dumps(pkg.meta, ensure_ascii=False)
    action = (
        "DO UPDATE SET size_bytes = EXCLUDED.size_bytes, "
        "sha256 = EXCLUDED.sha256, entries = EXCLUDED.entries, "
        "meta = EXCLUDED.meta, data = EXCLUDED.data, created_at = now()"
        if replace
        else "DO NOTHING"
    )
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            INSERT_SQL.format(action=action),
            pkg.name,
            pkg.version,
            len(blob),
            pkg.sha256,
            entries_json,
            meta_json,
            blob,
        )
    if row is None:
        raise PackageError(
            f"Пакет «{pkg.name}» версии {pkg.version} уже есть в БД. "
            "Включите «Заменить, если имя+версия уже есть»."
        )
    return {
        "id": row["id"],
        "created_at": row["created_at"],
        "name": pkg.name,
        "version": pkg.version,
        "size": len(blob),
        "files": len(pkg.entries),
    }


async def list_packages(pool: "asyncpg.Pool") -> list[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(LIST_SQL)
    return [dict(row) for row in rows]


async def fetch_package(pool: "asyncpg.Pool", package_id: int) -> bytes:
    async with pool.acquire() as conn:
        blob = await conn.fetchval(
            "SELECT data FROM binary_packages WHERE id = $1", package_id
        )
    if blob is None:
        raise PackageError(f"Пакет id={package_id} не найден")
    return bytes(blob)


async def describe_package(pool: "asyncpg.Pool", package_id: int) -> dict:
    blob = await fetch_package(pool, package_id)
    pkg = await asyncio.to_thread(parse_package, blob)
    return {
        "name": pkg.name,
        "version": pkg.version,
        "sha256": pkg.sha256,
        "size": len(blob),
        "meta": pkg.meta,
        "created_at": datetime.fromtimestamp(pkg.created_at),
        "compressed": pkg.compressed,
        "total_size": pkg.total_size(),
        "entries": [
            {"path": entry.path, "size": entry.size, "crc32": entry.crc32}
            for entry in pkg.entries
        ],
    }


async def delete_package(pool: "asyncpg.Pool", package_id: int) -> str:
    async with pool.acquire() as conn:
        return await conn.execute(
            "DELETE FROM binary_packages WHERE id = $1", package_id
        )


async def extract_package(
    pool: "asyncpg.Pool", package_id: int, target_dir: str
) -> int:
    blob = await fetch_package(pool, package_id)
    pkg = await asyncio.to_thread(parse_package, blob)
    written = await asyncio.to_thread(pkg.extract, target_dir)
    return len(written)


async def save_package(pool: "asyncpg.Pool", package_id: int, destination: str) -> int:
    blob = await fetch_package(pool, package_id)
    await asyncio.to_thread(parse_package, blob)  # проверяем целостность до записи
    await asyncio.to_thread(Path(destination).write_bytes, blob)
    return len(blob)


# --------------------------------------------------------------------------
# asyncio-цикл в фоновом потоке
# --------------------------------------------------------------------------


class DbWorker:
    """Фоновый поток: asyncio-цикл + пул asyncpg."""

    def __init__(self) -> None:
        self.loop: asyncio.AbstractEventLoop | None = None
        self.pool: "asyncpg.Pool | None" = None
        self.error: BaseException | None = None
        self._ready = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="pgpack-loop", daemon=True
        )
        self._thread.start()
        self._ready.wait(10)
        if self.error is not None:
            raise self.error

    def _run(self) -> None:
        try:
            # На Windows asyncpg надёжнее работает с SelectorEventLoop.
            if sys.platform == "win32":
                self.loop = asyncio.SelectorEventLoop()
            else:
                self.loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self.loop)
        except BaseException as exc:  # noqa: BLE001
            self.error = exc
            self._ready.set()
            return
        self._ready.set()
        self.loop.run_forever()

    def submit(self, coro):
        if self.loop is None:
            raise RuntimeError("asyncio-цикл не запущен")
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    async def connect(self, dsn: str) -> None:
        if asyncpg is None:
            raise RuntimeError(
                "Не установлен asyncpg. Установите драйвер: pip install asyncpg"
            )
        await self.disconnect()
        self.pool = await asyncpg.create_pool(
            dsn, min_size=1, max_size=4, command_timeout=300, timeout=20
        )
        async with self.pool.acquire() as conn:
            await conn.fetchval("SELECT 1")

    async def disconnect(self) -> None:
        if self.pool is not None:
            pool, self.pool = self.pool, None
            await pool.close()

    def close(self, timeout: float = 5.0) -> None:
        if self.loop is None:
            return
        try:
            asyncio.run_coroutine_threadsafe(
                self.disconnect(), self.loop
            ).result(timeout)
        except Exception:  # noqa: BLE001
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(timeout)


# --------------------------------------------------------------------------
# Графический интерфейс
# --------------------------------------------------------------------------


class App(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("1120x800")
        self.minsize(880, 620)

        self.db = DbWorker()
        self.events: "queue.Queue[tuple[str, object]]" = queue.Queue()
        self._busy = False
        self._sources: list[str] = []
        self._db_rows: dict[str, dict] = {}

        self._build_ui()
        self._render_sources()
        self._log("Интерфейс запущен.")
        self._log(
            "Подключитесь к PostgreSQL или поднимите его кнопкой "
            "«Поднять PostgreSQL в Docker»."
        )

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(50, self._poll)
        self.after(600, lambda: self._connect(quiet=True))

    # ------------------------------------------------------------- виджеты

    def _build_ui(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)

        conn = ttk.Frame(self, padding=(8, 8, 8, 4))
        conn.grid(row=0, column=0, sticky="ew")
        conn.columnconfigure(1, weight=1)

        ttk.Label(conn, text="DSN:").grid(row=0, column=0, sticky="w")
        self.dsn_var = tk.StringVar(value=DEFAULT_DSN)
        ttk.Entry(conn, textvariable=self.dsn_var).grid(
            row=0, column=1, sticky="ew", padx=6
        )
        ttk.Button(conn, text="Подключиться", command=self._connect).grid(
            row=0, column=2
        )
        ttk.Button(conn, text="Отключиться", command=self._disconnect).grid(
            row=0, column=3, padx=(6, 0)
        )
        self.conn_label = ttk.Label(
            conn, text="● нет соединения", foreground="#888888"
        )
        self.conn_label.grid(row=0, column=4, padx=(10, 0))

        ttk.Button(
            conn, text="Поднять PostgreSQL в Docker", command=self._docker_up
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(6, 0))
        ttk.Button(
            conn, text="Остановить контейнер", command=self._docker_stop
        ).grid(row=1, column=2, pady=(6, 0))
        self.docker_label = ttk.Label(conn, text="контейнер: —", foreground="#666666")
        self.docker_label.grid(
            row=1, column=3, columnspan=2, sticky="w", padx=(10, 0), pady=(6, 0)
        )

        self.status_var = tk.StringVar(value="Готово")
        ttk.Label(
            self, textvariable=self.status_var, anchor="w", padding=(8, 2)
        ).grid(row=2, column=0, sticky="ew")

        self.notebook = ttk.Notebook(self)
        self.notebook.grid(row=1, column=0, sticky="nsew", padx=8, pady=4)

        self._build_tab_create()
        self._build_tab_db()
        self._build_tab_log()

    def _build_tab_create(self) -> None:
        tab = ttk.Frame(self.notebook, padding=8)
        self.notebook.add(tab, text="Создать пакет")
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(1, weight=1)

        bar = ttk.Frame(tab)
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        ttk.Button(bar, text="Добавить файлы…", command=self._add_files).pack(
            side="left"
        )
        ttk.Button(bar, text="Добавить папку…", command=self._add_folder).pack(
            side="left", padx=6
        )
        ttk.Button(
            bar, text="Удалить выбранное", command=self._remove_selected
        ).pack(side="left")
        ttk.Button(bar, text="Очистить", command=self._clear_sources).pack(
            side="left", padx=6
        )
        self.src_count = ttk.Label(bar, text="Источников: 0")
        self.src_count.pack(side="right")

        wrap = ttk.Frame(tab)
        wrap.grid(row=1, column=0, sticky="nsew")
        wrap.columnconfigure(0, weight=1)
        wrap.rowconfigure(0, weight=1)

        self.src_tree = ttk.Treeview(
            wrap, columns=("path", "size"), show="headings", selectmode="extended"
        )
        self.src_tree.heading("path", text="Источник")
        self.src_tree.heading("size", text="Размер")
        self.src_tree.column("path", width=760, anchor="w")
        self.src_tree.column("size", width=120, anchor="e")
        self.src_tree.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(wrap, orient="vertical", command=self.src_tree.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.src_tree.configure(yscrollcommand=sb.set)
        self.src_tree.bind("<Delete>", lambda _event: self._remove_selected())

        form = ttk.LabelFrame(tab, text="Параметры пакета", padding=8)
        form.grid(row=2, column=0, sticky="ew", pady=(8, 4))
        form.columnconfigure(1, weight=1)
        form.columnconfigure(3, weight=1)

        ttk.Label(form, text="Имя:").grid(row=0, column=0, sticky="w")
        self.name_var = tk.StringVar(value="my-package")
        ttk.Entry(form, textvariable=self.name_var).grid(
            row=0, column=1, sticky="ew", padx=6
        )
        ttk.Label(form, text="Версия:").grid(row=0, column=2, sticky="w")
        self.version_var = tk.StringVar(value="1.0")
        ttk.Entry(form, textvariable=self.version_var).grid(
            row=0, column=3, sticky="ew", padx=6
        )

        ttk.Label(form, text="Метаданные (JSON):").grid(
            row=1, column=0, sticky="nw", pady=(6, 0)
        )
        self.meta_text = tk.Text(form, height=3, wrap="none", font=("Consolas", 10))
        self.meta_text.grid(
            row=1, column=1, columnspan=3, sticky="ew", padx=6, pady=(6, 0)
        )
        self.meta_text.insert("1.0", '{"author": "", "comment": ""}')

        options = ttk.Frame(form)
        options.grid(row=2, column=0, columnspan=4, sticky="w", pady=(6, 0))
        self.compress_var = tk.BooleanVar(value=True)
        self.replace_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            options, text="Сжимать (zlib)", variable=self.compress_var
        ).pack(side="left")
        ttk.Checkbutton(
            options,
            text="Заменить, если имя+версия уже есть",
            variable=self.replace_var,
        ).pack(side="left", padx=12)

        actions = ttk.Frame(tab)
        actions.grid(row=3, column=0, sticky="ew")
        ttk.Button(
            actions,
            text="Собрать и отправить в PostgreSQL",
            command=self._build_and_upload,
        ).pack(side="left")
        ttk.Label(
            actions,
            text=f"лимит BYTEA: {format_size(BYTEA_LIMIT)}",
            foreground="#666666",
        ).pack(side="right")

    def _build_tab_db(self) -> None:
        tab = ttk.Frame(self.notebook, padding=8)
        self.notebook.add(tab, text="Пакеты в БД")
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(1, weight=1)

        bar = ttk.Frame(tab)
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        ttk.Button(bar, text="Обновить", command=self._db_refresh).pack(side="left")
        ttk.Button(bar, text="Информация…", command=self._db_info).pack(
            side="left", padx=6
        )
        ttk.Button(bar, text="Извлечь…", command=self._db_extract).pack(side="left")
        ttk.Button(bar, text="Проверить", command=self._db_verify).pack(
            side="left", padx=6
        )
        ttk.Button(bar, text="Сохранить .pgpk…", command=self._db_save).pack(
            side="left"
        )
        ttk.Button(bar, text="Удалить", command=self._db_delete).pack(
            side="left", padx=6
        )

        wrap = ttk.Frame(tab)
        wrap.grid(row=1, column=0, sticky="nsew")
        wrap.columnconfigure(0, weight=1)
        wrap.rowconfigure(0, weight=1)

        columns = ("id", "name", "version", "size", "files", "sha", "created")
        self.db_tree = ttk.Treeview(
            wrap, columns=columns, show="headings", selectmode="browse"
        )
        headings = {
            "id": ("ID", 70),
            "name": ("Имя", 240),
            "version": ("Версия", 100),
            "size": ("Размер", 110),
            "files": ("Файлов", 80),
            "sha": ("SHA-256", 190),
            "created": ("Создан", 150),
        }
        for key, (title, width) in headings.items():
            self.db_tree.heading(key, text=title)
            self.db_tree.column(key, width=width, anchor="w")
        self.db_tree.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(wrap, orient="vertical", command=self.db_tree.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.db_tree.configure(yscrollcommand=sb.set)
        self.db_tree.bind("<Double-1>", lambda _event: self._db_info())

    def _build_tab_log(self) -> None:
        tab = ttk.Frame(self.notebook, padding=8)
        self.notebook.add(tab, text="Журнал")
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(0, weight=1)
        self.log_text = tk.Text(
            tab, state="disabled", wrap="word", font=("Consolas", 10)
        )
        self.log_text.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(tab, orient="vertical", command=self.log_text.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=sb.set)

    # ------------------------------------------------------------- источники

    def _add_files(self) -> None:
        chosen = filedialog.askopenfilenames(title="Добавить файлы в пакет")
        if not chosen:
            return
        for path in chosen:
            if path not in self._sources:
                self._sources.append(path)
        self._render_sources()

    def _add_folder(self) -> None:
        chosen = filedialog.askdirectory(title="Добавить папку в пакет")
        if not chosen:
            return
        if chosen not in self._sources:
            self._sources.append(chosen)
        self._render_sources()

    def _remove_selected(self) -> None:
        selected = sorted((int(iid) for iid in self.src_tree.selection()), reverse=True)
        for index in selected:
            if 0 <= index < len(self._sources):
                self._sources.pop(index)
        self._render_sources()

    def _clear_sources(self) -> None:
        self._sources.clear()
        self._render_sources()

    def _render_sources(self) -> None:
        self.src_tree.delete(*self.src_tree.get_children())
        total = 0
        for index, raw in enumerate(self._sources):
            try:
                path = Path(raw)
                if path.is_dir():
                    size_text = "<папка>"
                else:
                    size = path.stat().st_size
                    total += size
                    size_text = format_size(size)
            except OSError:
                size_text = "?"
            self.src_tree.insert("", "end", iid=str(index), values=(raw, size_text))
        suffix = f" · {format_size(total)}" if total else ""
        self.src_count.config(text=f"Источников: {len(self._sources)}{suffix}")

    # -------------------------------------------------------- сборка и запись

    def _build_and_upload(self) -> None:
        if self.db.pool is None:
            self._warn("Нет соединения с PostgreSQL — нажмите «Подключиться».")
            return
        if not self._sources:
            self._warn("Добавьте в пакет файлы или папки.")
            return
        name = self.name_var.get().strip()
        version = self.version_var.get().strip()
        if not name or not version:
            self._warn("Имя и версия пакета не должны быть пустыми.")
            return
        raw_meta = self.meta_text.get("1.0", "end").strip() or "{}"
        try:
            meta = json.loads(raw_meta)
        except json.JSONDecodeError as exc:
            self._warn(f"Метаданные — не корректный JSON: {exc}")
            return
        if not isinstance(meta, dict):
            self._warn("Метаданные должны быть JSON-объектом.")
            return

        self._progress("Собираю пакет…")
        self._submit(
            self._pack_and_store(
                name,
                version,
                meta,
                self.compress_var.get(),
                self.replace_var.get(),
                list(self._sources),
            ),
            on_success=self._stored,
        )

    async def _pack_and_store(
        self,
        name: str,
        version: str,
        meta: dict,
        compress: bool,
        replace: bool,
        sources: list[str],
    ) -> dict:
        files = await asyncio.to_thread(collect_files, sources)
        if not files:
            raise PackageError("Не удалось прочитать ни одного файла")
        self._emit("status", f"Собираю пакет из {len(files)} файл(ов)…")
        blob = await asyncio.to_thread(
            build_package, name, version, files, meta, compress
        )
        pool = self.db.pool
        if pool is None:
            raise PackageError("Соединение с PostgreSQL потеряно")
        self._emit("status", f"Отправляю в PostgreSQL: {format_size(len(blob))}…")
        return await insert_package(pool, blob, replace)

    def _stored(self, info: dict) -> None:
        message = (
            f"Пакет «{info['name']}» {info['version']} добавлен: "
            f"id={info['id']}, файлов: {info['files']}, "
            f"размер: {format_size(info['size'])}"
        )
        self._log("✔ " + message)
        self.status_var.set(message)
        self._db_refresh()
        messagebox.showinfo("Готово", message)

    # ------------------------------------------------------------ Docker

    def _docker_up(self) -> None:
        self._submit(self._docker_up_job(), on_success=self._docker_up_done)

    async def _docker_up_job(self) -> str:
        self._emit("status", "Проверяю Docker…")
        if not await asyncio.to_thread(docker_available):
            raise DockerError(
                "Docker не запущен. Запустите Docker Desktop и повторите."
            )
        self._emit("status", "Запускаю контейнер PostgreSQL…")
        action = await asyncio.to_thread(docker_start_postgres)
        self._emit("status", "Жду готовности PostgreSQL (до 120 с)…")
        await wait_for_postgres(DEFAULT_DSN, timeout=120)
        return action

    def _docker_up_done(self, action: str) -> None:
        self.dsn_var.set(DEFAULT_DSN)
        self._log(f"🐳 {action}, PostgreSQL готов на {DEFAULT_DSN}")
        self.docker_label.config(text="контейнер: запущен")
        self._connect()

    def _docker_stop(self) -> None:
        self._submit(self._docker_stop_job(), on_success=self._docker_stop_done)

    async def _docker_stop_job(self) -> str:
        return await asyncio.to_thread(docker_stop_postgres)

    def _docker_stop_done(self, message: str) -> None:
        self._log(f"🐳 {message}")
        self.docker_label.config(text="контейнер: остановлен")
        self._disconnect()

    # ---------------------------------------------------------- соединение

    def _connect(self, quiet: bool = False) -> None:
        dsn = self.dsn_var.get().strip()
        if not dsn:
            self._warn("Укажите DSN, например " + DEFAULT_DSN)
            return
        self.status_var.set("Подключение…")
        self._submit(self._connect_job(dsn), on_success=self._connected, quiet=quiet)

    async def _connect_job(self, dsn: str) -> str:
        await self.db.connect(dsn)
        pool = self.db.pool
        if pool is None:
            raise PackageError("пул соединений не создан")
        await ensure_schema(pool)
        async with pool.acquire() as conn:
            version = await conn.fetchval("SHOW server_version")
        return str(version)

    def _connected(self, version: str) -> None:
        self.conn_label.config(
            text=f"● подключено · PostgreSQL {version}", foreground="#1a7f37"
        )
        self._log(f"Подключено к PostgreSQL {version}")
        self.status_var.set("Готово")
        self._db_refresh()

    def _disconnect(self) -> None:
        if self.db.pool is None:
            return
        self.status_var.set("Отключение…")
        self._submit(self.db.disconnect(), on_success=self._disconnected)

    def _disconnected(self, _result=None) -> None:
        self.conn_label.config(text="● нет соединения", foreground="#888888")
        self.db_tree.delete(*self.db_tree.get_children())
        self._db_rows.clear()
        self._log("Соединение закрыто")
        self.status_var.set("Соединение закрыто")

    # ---------------------------------------------------------- список в БД

    def _db_refresh(self) -> None:
        pool = self.db.pool
        if pool is None:
            return
        self._submit(list_packages(pool), on_success=self._db_fill, quiet=True)

    def _db_fill(self, rows: list[dict]) -> None:
        self.db_tree.delete(*self.db_tree.get_children())
        self._db_rows.clear()
        for row in rows:
            pid = str(row["id"])
            self._db_rows[pid] = row
            created = row["created_at"]
            created_text = (
                created.strftime("%Y-%m-%d %H:%M")
                if isinstance(created, datetime)
                else str(created)
            )
            self.db_tree.insert(
                "",
                "end",
                iid=pid,
                values=(
                    pid,
                    row["name"],
                    row["version"],
                    format_size(row["size_bytes"]),
                    row["file_count"],
                    (row["sha256"] or "")[:16] + "…",
                    created_text,
                ),
            )
        self.status_var.set(f"Пакетов в БД: {len(rows)}")

    def _selected_pid(self) -> str | None:
        selection = self.db_tree.selection()
        if not selection:
            messagebox.showinfo("Пакет не выбран", "Выберите пакет в списке.")
            return None
        return selection[0]

    def _db_info(self) -> None:
        """Открыть отдельное окно с информацией о пакетах."""
        if not self._require_pool():
            return
        pid = self._selected_pid()
        if pid is None:
            return
        PackageInfoWindow(self, int(pid))

    def _db_extract(self) -> None:
        if not self._require_pool():
            return
        pid = self._selected_pid()
        if pid is None:
            return
        target = filedialog.askdirectory(title="Куда извлечь пакет")
        if not target:
            return
        self._progress("Извлекаю пакет…")
        self._submit(
            extract_package(self.db.pool, int(pid), target),
            on_success=lambda count: self._extracted(count, target),
        )

    def _extracted(self, count: int, target: str) -> None:
        message = f"Извлечено файлов: {count} → {target}"
        self._log("✔ " + message)
        self.status_var.set(message)
        messagebox.showinfo("Готово", message)

    def _db_verify(self) -> None:
        if not self._require_pool():
            return
        pid = self._selected_pid()
        if pid is None:
            return
        self._submit(
            describe_package(self.db.pool, int(pid)),
            on_success=lambda info: messagebox.showinfo(
                "Проверка",
                f"Пакет «{info['name']}» {info['version']} цел.\n"
                f"SHA-256: {info['sha256']}\n"
                f"Файлов: {len(info['entries'])}",
            ),
        )

    def _db_save(self) -> None:
        if not self._require_pool():
            return
        pid = self._selected_pid()
        if pid is None:
            return
        row = self._db_rows.get(pid, {})
        initial = f"{row.get('name', 'package')}-{row.get('version', '0')}.pgpk"
        destination = filedialog.asksaveasfilename(
            title="Сохранить пакет в файл",
            defaultextension=".pgpk",
            initialfile=initial,
            filetypes=[("PGPK package", "*.pgpk"), ("Все файлы", "*.*")],
        )
        if not destination:
            return
        self._submit(
            save_package(self.db.pool, int(pid), destination),
            on_success=lambda size: self._saved(size, destination),
        )

    def _saved(self, size: int, destination: str) -> None:
        message = f"Сохранено {format_size(size)} → {destination}"
        self._log("✔ " + message)
        self.status_var.set(message)

    def _db_delete(self) -> None:
        if not self._require_pool():
            return
        pid = self._selected_pid()
        if pid is None:
            return
        row = self._db_rows.get(pid, {})
        title = f"{row.get('name', '?')} {row.get('version', '')}".strip()
        if not messagebox.askyesno(
            "Удаление", f"Удалить пакет «{title}» из БД?"
        ):
            return
        self._submit(
            delete_package(self.db.pool, int(pid)),
            on_success=lambda status: self._deleted(title, status),
        )

    def _deleted(self, title: str, status: str) -> None:
        self._log(f"🗑 {title}: {status}")
        self.status_var.set(f"Удалено: {title}")
        self._db_refresh()

    # ------------------------------------------------------------- служебное

    def _require_pool(self) -> bool:
        if self.db.pool is None:
            self._warn("Нет соединения с PostgreSQL — нажмите «Подключиться».")
            return False
        return True

    def _warn(self, text: str) -> None:
        self.status_var.set(text)
        self._log("⚠ " + text)

    def _progress(self, text: str) -> None:
        self.status_var.set(text)

    def _emit(self, kind: str, payload=None) -> None:
        """Потокобезопасно отправить событие в UI-поток."""
        self.events.put((kind, payload))

    def _submit(self, coro, on_success=None, quiet: bool = False) -> None:
        if self._busy:
            coro.close()
            self._log("⏳ предыдущая операция ещё выполняется")
            return
        self._busy = True
        try:
            future = self.db.submit(coro)
        except Exception as exc:  # noqa: BLE001
            self._busy = False
            self._on_error((exc, quiet))
            return

        def done(f) -> None:
            try:
                result = f.result()
            except Exception as exc:  # noqa: BLE001
                self.events.put(("error", (exc, quiet)))
            else:
                self.events.put(("call", (on_success, result)))

        future.add_done_callback(done)

    def _poll(self) -> None:
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "status":
                    self.status_var.set(payload)
                elif kind == "log":
                    self._append_log(payload)
                elif kind == "call":
                    callback, result = payload
                    self._busy = False
                    if callback is not None:
                        callback(result)
                elif kind == "error":
                    exc, quiet = payload
                    self._busy = False
                    self._on_error((exc, quiet))
        except queue.Empty:
            pass
        self.after(50, self._poll)

    def _on_error(self, payload) -> None:
        exc, quiet = payload
        text = str(exc) or exc.__class__.__name__
        self.status_var.set("Ошибка: " + text.splitlines()[0][:120])
        self._append_log("✖ " + text)
        if not quiet:
            messagebox.showerror("Ошибка", text)

    def _log(self, message: str) -> None:
        self._append_log(message)

    def _append_log(self, message: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        self.log_text.config(state="normal")
        self.log_text.insert("end", f"[{stamp}] {message}\n")
        self.log_text.see("end")
        self.log_text.config(state="disabled")

    def _on_close(self) -> None:
        try:
            self.db.close()
        finally:
            self.destroy()


class PackageInfoWindow(tk.Toplevel):
    """Отдельная форма: список пакетов слева, подробная информация справа."""

    def __init__(self, app: "App", package_id: int | None = None) -> None:
        super().__init__(app)
        self.app = app
        self.title("Информация о пакетах")
        self.geometry("1020x700")
        self.minsize(820, 540)
        self.transient(app)

        self._events: "queue.Queue[tuple[str, object]]" = queue.Queue()
        self._busy = False
        self._pending_pid: int | None = None
        self._loading_pid: int | None = None
        self._shown_pid: int | None = None
        self._suppress_select = False
        self._rows: dict[str, dict] = {}

        self._build()
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.after(50, self._poll)
        self.refresh(package_id)

    # ------------------------------------------------------------- виджеты

    def _build(self) -> None:
        self.columnconfigure(1, weight=1)
        self.rowconfigure(1, weight=1)

        bar = ttk.Frame(self, padding=(8, 8, 8, 4))
        bar.grid(row=0, column=0, columnspan=2, sticky="ew")
        ttk.Button(bar, text="Обновить", command=self.refresh).pack(side="left")
        self.count_label = ttk.Label(bar, text="")
        self.count_label.pack(side="left", padx=10)
        ttk.Button(bar, text="Закрыть", command=self.destroy).pack(side="right")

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
            "name": ("Имя", 150),
            "version": ("Версия", 80),
            "size": ("Размер", 85),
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
            value = ttk.Label(info, text="—", wraplength=520, justify="left")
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
        self.entries_tree.column("path", width=430, anchor="w")
        self.entries_tree.column("size", width=100, anchor="e")
        self.entries_tree.column("crc", width=100, anchor="w")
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

    def refresh(self, package_id: int | None = None) -> None:
        pool = self.app.db.pool
        if pool is None:
            self._set_status("Нет соединения с PostgreSQL")
            return
        if self._busy:
            self.after(100, lambda: self.refresh(package_id))
            return
        self._set_status("Загружаю список пакетов…")
        self._submit(list_packages(pool), lambda rows: self._fill_list(rows, package_id))

    def _fill_list(self, rows: list[dict], want_pid: int | None) -> None:
        self._suppress_select = True
        self.tree.delete(*self.tree.get_children())
        self._rows.clear()
        for row in rows:
            pid = str(row["id"])
            self._rows[pid] = row
            created = row["created_at"]
            created_text = (
                created.strftime("%Y-%m-%d %H:%M")
                if isinstance(created, datetime)
                else str(created)
            )
            self.tree.insert(
                "",
                "end",
                iid=pid,
                values=(
                    pid,
                    row["name"],
                    row["version"],
                    format_size(row["size_bytes"]),
                    created_text,
                ),
            )
        self._suppress_select = False
        self.count_label.config(text=f"Пакетов: {len(rows)}")

        if not rows:
            self._clear_details()
            self._set_status("В базе пока нет пакетов")
            return

        if want_pid is not None and str(want_pid) in self._rows:
            target = str(want_pid)
        elif self._shown_pid is not None and str(self._shown_pid) in self._rows:
            target = str(self._shown_pid)
        else:
            target = rows[0]["id"]
        self._suppress_select = True
        self.tree.selection_set(str(target))
        self.tree.focus(str(target))
        self._suppress_select = False
        self._load_details(int(target))

    def _on_select(self, _event=None) -> None:
        if self._suppress_select:
            return
        selection = self.tree.selection()
        if not selection:
            return
        pid = int(selection[0])
        if pid == self._shown_pid or pid == self._loading_pid:
            return
        self._load_details(pid)

    def _load_details(self, pid: int) -> None:
        pool = self.app.db.pool
        if pool is None:
            self._set_status("Нет соединения с PostgreSQL")
            return
        if self._busy:
            self._pending_pid = pid
            return
        self._loading_pid = pid
        self._set_status(f"Загружаю пакет id={pid}…")
        self._submit(
            describe_package(pool, pid),
            lambda info: self._show_details(pid, info),
        )

    def _show_details(self, pid: int, info: dict) -> None:
        self._loading_pid = None
        self._shown_pid = pid

        created = info.get("created_at")
        created_text = (
            created.strftime("%Y-%m-%d %H:%M:%S")
            if isinstance(created, datetime)
            else "—"
        )
        self.fields["name"].config(text=info["name"])
        self.fields["version"].config(text=info["version"])
        self.fields["id"].config(text=str(pid))
        self.fields["created"].config(text=created_text)
        self.fields["size"].config(text=format_size(info["size"]))
        self.fields["total"].config(text=format_size(info.get("total_size", 0)))
        self.fields["files"].config(text=str(len(info["entries"])))
        self.fields["compressed"].config(
            text="zlib" if info.get("compressed") else "нет"
        )
        self.sha_var.set(info["sha256"])

        self.entries_tree.delete(*self.entries_tree.get_children())
        for entry in info["entries"]:
            self.entries_tree.insert(
                "",
                "end",
                values=(
                    entry["path"],
                    format_size(entry["size"]),
                    f"{entry['crc32']:08x}",
                ),
            )

        self.meta_text.config(state="normal")
        self.meta_text.delete("1.0", "end")
        self.meta_text.insert(
            "1.0", json.dumps(info["meta"], ensure_ascii=False, indent=2)
        )
        self.meta_text.config(state="disabled")

        self._set_status(
            f"«{info['name']}» {info['version']}: файлов {len(info['entries'])}, "
            f"{format_size(info['size'])}"
        )

    def _clear_details(self) -> None:
        self._shown_pid = None
        for label in self.fields.values():
            label.config(text="—")
        self.sha_var.set("—")
        self.entries_tree.delete(*self.entries_tree.get_children())
        self.meta_text.config(state="normal")
        self.meta_text.delete("1.0", "end")
        self.meta_text.config(state="disabled")

    # ------------------------------------------------------------- сервис

    def _copy_sha(self) -> None:
        sha = self.sha_var.get()
        if not sha or sha == "—":
            return
        self.clipboard_clear()
        self.clipboard_append(sha)
        self._set_status("SHA-256 скопирован в буфер обмена")

    def _set_status(self, text: str) -> None:
        self.status_var.set(text)

    def _submit(self, coro, callback) -> None:
        if self._busy:
            coro.close()
            self._set_status("Дождитесь завершения текущей операции…")
            return
        self._busy = True
        try:
            future = self.app.db.submit(coro)
        except Exception as exc:  # noqa: BLE001
            self._busy = False
            self._set_status(f"Ошибка: {exc}")
            return

        def done(f) -> None:
            try:
                result = f.result()
            except Exception as exc:  # noqa: BLE001
                self._events.put(("error", exc))
            else:
                self._events.put(("call", (callback, result)))

        future.add_done_callback(done)

    def _poll(self) -> None:
        try:
            if not self.winfo_exists():
                return
        except tk.TclError:
            return
        try:
            while True:
                kind, payload = self._events.get_nowait()
                self._busy = False
                if kind == "call":
                    callback, result = payload
                    callback(result)
                else:
                    self._set_status(f"Ошибка: {payload}")
                if self._pending_pid is not None:
                    pid, self._pending_pid = self._pending_pid, None
                    self._load_details(pid)
        except queue.Empty:
            pass
        try:
            self.after(50, self._poll)
        except tk.TclError:
            pass


def main() -> None:
    App().mainloop()


if __name__ == "__main__":
    main()
