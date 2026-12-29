"""
SQLite database: per-project schema with FTS5.
Each project gets its own .db file. source_id tracks
multi-source projects (base config + extensions).
"""

import sqlite3
import os
import logging
import threading
import time
import zlib
from contextlib import contextmanager
from collections import OrderedDict
from datetime import datetime
from pathlib import Path

from .fs_safety import remove_path_safely

logger = logging.getLogger('ariadna')

READER_IDLE_SEC = float(os.environ.get('ARIADNA_READER_IDLE_SEC', '60'))

_SCHEMA_LOCKS_GUARD = threading.Lock()
_SCHEMA_LOCKS: dict[str, threading.RLock] = {}


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sources (
    id          TEXT PRIMARY KEY,
    label       TEXT NOT NULL,
    source_type TEXT DEFAULT 'main',
    config_name TEXT DEFAULT '',
    config_version TEXT DEFAULT '',
    indexed_at  TEXT DEFAULT '',
    compatibility_mode TEXT NOT NULL DEFAULT '',
    script_is_russian BOOLEAN NOT NULL DEFAULT TRUE
);

CREATE TABLE IF NOT EXISTS metadata_objects (
    id          INTEGER PRIMARY KEY,
    source_id   TEXT REFERENCES sources(id),
    name        TEXT NOT NULL,
    full_name   TEXT NOT NULL,
    kind        TEXT NOT NULL,
    synonym     TEXT DEFAULT '',
    comment     TEXT DEFAULT '',
    -- Case-folded copies (str.casefold, filled in Python at insert time —
    -- see D5) so Cyrillic search is case-insensitive: SQLite's built-in
    -- NOCASE collation only folds ASCII.
    name_cf      TEXT DEFAULT '',
    full_name_cf TEXT DEFAULT '',
    synonym_cf   TEXT DEFAULT '',
    UNIQUE(full_name, source_id)
);

CREATE TABLE IF NOT EXISTS attributes (
    id          INTEGER PRIMARY KEY,
    object_id   INTEGER NOT NULL REFERENCES metadata_objects(id) ON DELETE CASCADE,
    name        TEXT NOT NULL,
    kind        TEXT NOT NULL,
    type_desc   TEXT DEFAULT '',
    synonym     TEXT DEFAULT '',
    comment     TEXT DEFAULT '',
    is_indexed  BOOLEAN DEFAULT FALSE,
    check_fill  TEXT DEFAULT '',
    name_cf     TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS forms (
    id          INTEGER PRIMARY KEY,
    object_id   INTEGER NOT NULL REFERENCES metadata_objects(id) ON DELETE CASCADE,
    name        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS subsystem_content (
    id           INTEGER PRIMARY KEY,
    subsystem_id INTEGER NOT NULL REFERENCES metadata_objects(id) ON DELETE CASCADE,
    content_name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS modules (
    id           INTEGER PRIMARY KEY,
    source_id    TEXT REFERENCES sources(id),
    object_id    INTEGER REFERENCES metadata_objects(id) ON DELETE CASCADE,
    name         TEXT NOT NULL,
    module_type  TEXT NOT NULL,
    file_path    TEXT DEFAULT '',
    file_hash    TEXT DEFAULT '',
    is_server    BOOLEAN DEFAULT FALSE,
    is_client    BOOLEAN DEFAULT FALSE,
    is_global    BOOLEAN DEFAULT FALSE,
    is_external  BOOLEAN DEFAULT FALSE,
    is_privileged BOOLEAN DEFAULT FALSE,
    server_call  BOOLEAN DEFAULT FALSE,
    line_count   INTEGER DEFAULT 0,
    name_cf      TEXT DEFAULT '',
    -- Этап 4/D7: (source_id, name) is the stable identity a rerun looks a
    -- module up by — for incremental reindex to skip/update in place
    -- instead of accumulating duplicate rows, both index_metadata (common
    -- modules, flags-only) and index_bsl (everything, including refiling
    -- a row created from metadata) must agree on one name per module,
    -- hence UPSERTing on this rather than plain INSERT.
    UNIQUE(source_id, name)
);

-- Сжатый UTF-8 хранится отдельно: выборки метаданных модуля не тянут его код.
CREATE TABLE IF NOT EXISTS module_text (
    module_id INTEGER PRIMARY KEY REFERENCES modules(id) ON DELETE CASCADE,
    content   BLOB NOT NULL
);

CREATE TABLE IF NOT EXISTS form_events (
    module_id INTEGER NOT NULL REFERENCES modules(id) ON DELETE CASCADE,
    owner     TEXT NOT NULL,
    event     TEXT NOT NULL,
    handler   TEXT NOT NULL,
    call_type TEXT NOT NULL,
    PRIMARY KEY (module_id, owner, event)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS procedures (
    id          INTEGER PRIMARY KEY,
    module_id   INTEGER NOT NULL REFERENCES modules(id) ON DELETE CASCADE,
    name        TEXT NOT NULL,
    kind        TEXT NOT NULL,
    is_export   BOOLEAN DEFAULT FALSE,
    start_line  INTEGER DEFAULT 0,
    end_line    INTEGER DEFAULT 0,
    params      TEXT DEFAULT '',
    directive   TEXT DEFAULT '',
    signature   TEXT DEFAULT '',
    is_async    BOOLEAN DEFAULT FALSE,
    name_cf     TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS calls (
    id            INTEGER PRIMARY KEY,
    caller_id     INTEGER NOT NULL REFERENCES procedures(id) ON DELETE CASCADE,
    callee_name   TEXT NOT NULL,
    callee_module TEXT DEFAULT '',
    callee_proc   TEXT NOT NULL,
    callee_kind   TEXT DEFAULT '',   -- local | common_module | manager | override | manager_object
    line          INTEGER DEFAULT 0,
    context       TEXT DEFAULT ''
);

-- Resolved call graph edges: which actual procedure a call targets, once
-- the two-pass indexer could establish that by fact rather than a name
-- guess. confidence: exact (module+name matched) | name_only (bare local
-- call resolved to a global common module's export) | override (extension
-- &Вместо/&После/&Перед/&ИзменениеИКонтроль interceptor edge).
-- Calls that stay unresolved (platform/external code) simply have no row
-- here — see diagnose_index (Этап 7) for how much of the graph resolves.
CREATE TABLE IF NOT EXISTS calls_resolved (
    call_id    INTEGER REFERENCES calls(id) ON DELETE CASCADE,
    callee_id  INTEGER REFERENCES procedures(id) ON DELETE CASCADE,
    confidence TEXT DEFAULT 'exact'
);
CREATE INDEX IF NOT EXISTS idx_cr_callee ON calls_resolved(callee_id);
CREATE INDEX IF NOT EXISTS idx_cr_call ON calls_resolved(call_id);

CREATE VIRTUAL TABLE IF NOT EXISTS metadata_fts USING fts5(
    full_name, name, synonym, comment,
    content='metadata_objects', content_rowid='id'
);
CREATE VIRTUAL TABLE IF NOT EXISTS attributes_fts USING fts5(
    name, synonym, type_desc, comment,
    content='attributes', content_rowid='id'
);
CREATE VIRTUAL TABLE IF NOT EXISTS procedures_fts USING fts5(
    name, signature,
    content='procedures', content_rowid='id'
);

-- Full-text index of every indexed BSL module (Этап 3 / D6) — replaces the
-- old search_code, which only grepped calls.context (recognized call
-- sites) and missed assignments, query text, comments. rowid == modules.id.
--
-- Both the plan's size contingencies are in play here, because on the
-- large real corpus (~600MB of raw BSL text as UTF-8) the naive version blew
-- the DB up to ~2.1GB either way:
--   - detail=none: drops per-token position tracking (no phrase/NEAR
--     queries, no bm25()/rank) — MATCH and prefix ("term*") still work,
--     which is all search_code needs.
--   - content='' (contentless): FTS5 stores only the index, not the text
--     itself — turns out that duplicated raw text, not the position
--     index, was the actual multi-GB cost (detail=none alone only saved
--     ~3%). search_code retrieves the compressed text from module_text
--     for each candidate it scans and computes the line and context.
-- contentless_delete=1: lets DELETE/INSERT OR REPLACE work on a contentless
-- table at all (needed for _clear_source_data and reindexing an existing
-- module) — without it contentless FTS5 tables are insert-only.
CREATE VIRTUAL TABLE IF NOT EXISTS module_text_fts USING fts5(
    text, tokenize='unicode61', detail=none, content='', contentless_delete=1
);

CREATE TRIGGER IF NOT EXISTS mo_ai AFTER INSERT ON metadata_objects BEGIN
    INSERT INTO metadata_fts(rowid, full_name, name, synonym, comment)
    VALUES (new.id, new.full_name, new.name, new.synonym, new.comment);
END;
CREATE TRIGGER IF NOT EXISTS mo_ad AFTER DELETE ON metadata_objects BEGIN
    INSERT INTO metadata_fts(metadata_fts, rowid, full_name, name, synonym, comment)
    VALUES ('delete', old.id, old.full_name, old.name, old.synonym, old.comment);
END;
-- Этап 4/D7: incremental reindex UPSERTs metadata_objects (ON CONFLICT DO
-- UPDATE) to keep ids — and modules.object_id's FK — stable across reruns,
-- instead of delete+reinsert. That path is an UPDATE, not an INSERT, so it
-- needs its own trigger to keep metadata_fts in sync.
CREATE TRIGGER IF NOT EXISTS mo_au AFTER UPDATE ON metadata_objects BEGIN
    INSERT INTO metadata_fts(metadata_fts, rowid, full_name, name, synonym, comment)
    VALUES ('delete', old.id, old.full_name, old.name, old.synonym, old.comment);
    INSERT INTO metadata_fts(rowid, full_name, name, synonym, comment)
    VALUES (new.id, new.full_name, new.name, new.synonym, new.comment);
END;
CREATE TRIGGER IF NOT EXISTS attr_ai AFTER INSERT ON attributes BEGIN
    INSERT INTO attributes_fts(rowid, name, synonym, type_desc, comment)
    VALUES (new.id, new.name, new.synonym, new.type_desc, new.comment);
END;
CREATE TRIGGER IF NOT EXISTS attr_ad AFTER DELETE ON attributes BEGIN
    INSERT INTO attributes_fts(attributes_fts, rowid, name, synonym, type_desc, comment)
    VALUES ('delete', old.id, old.name, old.synonym, old.type_desc, old.comment);
END;
CREATE TRIGGER IF NOT EXISTS proc_ai AFTER INSERT ON procedures BEGIN
    INSERT INTO procedures_fts(rowid, name, signature)
    VALUES (new.id, new.name, new.signature);
END;
CREATE TRIGGER IF NOT EXISTS proc_ad AFTER DELETE ON procedures BEGIN
    INSERT INTO procedures_fts(procedures_fts, rowid, name, signature)
    VALUES ('delete', old.id, old.name, old.signature);
END;

CREATE INDEX IF NOT EXISTS idx_mo_kind ON metadata_objects(kind);
CREATE INDEX IF NOT EXISTS idx_mo_source ON metadata_objects(source_id);
CREATE INDEX IF NOT EXISTS idx_attr_object ON attributes(object_id);
CREATE INDEX IF NOT EXISTS idx_forms_object ON forms(object_id);
CREATE INDEX IF NOT EXISTS idx_modules_source ON modules(source_id);
CREATE INDEX IF NOT EXISTS idx_modules_object ON modules(object_id);
CREATE INDEX IF NOT EXISTS idx_proc_module ON procedures(module_id);
CREATE INDEX IF NOT EXISTS idx_proc_name ON procedures(name);
CREATE INDEX IF NOT EXISTS idx_proc_name_cf ON procedures(name_cf);
CREATE INDEX IF NOT EXISTS idx_calls_caller ON calls(caller_id);
CREATE INDEX IF NOT EXISTS idx_calls_callee ON calls(callee_proc, callee_module);

CREATE TABLE IF NOT EXISTS index_state (
    id                  INTEGER PRIMARY KEY DEFAULT 1,
    created_at          TEXT DEFAULT '',
    updated_at          TEXT DEFAULT '',
    status              TEXT DEFAULT 'empty',
    index_duration_sec  REAL DEFAULT 0,
    -- Background reindex progress (Этап 4/D7) — polled via get_index_status
    -- while a reindex_async() run is in flight, instead of the caller
    -- blocking on it.
    progress_current    INTEGER DEFAULT 0,
    progress_total      INTEGER DEFAULT 0,
    progress_phase      TEXT DEFAULT ''
);

-- Отпечаток парсера (src/core/parser_fingerprint.py), которым разобран
-- BSL-код источника. По источнику, а не на весь индекс: reindex одного
-- источника не делает «свежими» остальные. Отдельная таблица, а не столбец
-- в sources/index_state: IF NOT EXISTS добавит её и в индекс старого
-- формата без пересоздания (_recreate_if_stale_schema не нужен).
CREATE TABLE IF NOT EXISTS parser_state (
    source_id                TEXT PRIMARY KEY,
    fingerprint              TEXT NOT NULL DEFAULT '',
    updated_at               TEXT DEFAULT '',
    last_full_reparse_at     TEXT DEFAULT '',
    last_full_reparse_reason TEXT DEFAULT ''
);

-- Размер и время изменения файла модуля (и Form.xml) при последнем чтении —
-- src/core/indexer.py:module_file_stat. Совпали — файл не читается и хеш не
-- считается: на крупной выгрузке через 9p чтение всех файлов шло минуты.
-- Отдельная таблица (IF NOT EXISTS): индекс старого формата не пересоздаётся,
-- строки появятся при следующем reindex.
CREATE TABLE IF NOT EXISTS module_stat (
    module_id INTEGER PRIMARY KEY REFERENCES modules(id) ON DELETE CASCADE,
    stat      TEXT NOT NULL DEFAULT ''
);

-- Отпечаток разобранного объекта метаданных (Indexer.object_digest) при
-- последней записи. Совпал — реквизиты, формы, свойства и состав подсистемы
-- объекта не удаляются и не вставляются заново: на крупной конфигурации
-- перезапись всех объектов при обновлении без изменений шла десятки секунд.
-- Отдельная таблица (IF NOT EXISTS): индекс старого формата не пересоздаётся.
CREATE TABLE IF NOT EXISTS object_stat (
    object_id INTEGER PRIMARY KEY REFERENCES metadata_objects(id) ON DELETE CASCADE,
    digest    TEXT NOT NULL DEFAULT ''
);

-- Файлы объектов метаданных, которые не прочитались при последнем разборе
-- выгрузки источника (повреждённый или недописанный XML: reindex во время
-- выгрузки, частично скопированный архив). Объект из такого файла не
-- считается удалённым — его прежние строки остаются (Indexer.index_metadata),
-- а индекс помечается неполным (get_index_status, diagnose_index, Web UI).
-- Отдельная таблица (IF NOT EXISTS): индекс старого формата не пересоздаётся.
CREATE TABLE IF NOT EXISTS unreadable_files (
    source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    full_name TEXT NOT NULL,
    path      TEXT NOT NULL DEFAULT '',
    error     TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (source_id, full_name)
);

-- Граф вызовов (calls_resolved) актуален: resolver — отпечаток кода
-- Indexer.resolve_calls, которым он посчитан; dirty=1 — с тех пор менялись
-- sources/modules/procedures/calls (Database.mark_graph_dirty в той же
-- транзакции, что и правка). Нет строки — граф пересчитывается. Обновление
-- без изменений в выгрузке пропускает пересчёт (секунды на крупной
-- конфигурации).
CREATE TABLE IF NOT EXISTS graph_state (
    id       INTEGER PRIMARY KEY CHECK (id = 1),
    resolver TEXT NOT NULL DEFAULT '',
    dirty    INTEGER NOT NULL DEFAULT 1
);

-- Функции-фабрики общих модулей (Indexer.scan_known_factory_functions) по
-- файлу: stat — module_file_stat и отпечаток парсера. Разбор всех общих
-- модулей ради них — минута на крупной конфигурации; при обновлении заново
-- разбираются только изменённые (ProjectManager._factory_functions).
CREATE TABLE IF NOT EXISTS factory_cache (
    file_path   TEXT PRIMARY KEY,
    object_name TEXT NOT NULL,
    stat        TEXT NOT NULL,
    functions   TEXT NOT NULL DEFAULT ''
);

-- Поисковые карточки процедур (src/core/cards.py, docs/hybrid-search.md):
-- фрагмент = заголовок карточки + кусок тела. Текст не хранится —
-- card_fts contentless, как module_text_fts; но detail=full: без позиций
-- BM25 не различает документы (замер на крупной конфигурации: ~800 тыс.
-- фрагментов — 192 МБ против 89 МБ у detail=none, зато ранг осмысленный).
-- Удаление процедуры каскадом удаляет её фрагменты, триггер — их строки
-- в card_fts. Таблицы новые (IF NOT EXISTS) — старый индекс пересоздавать
-- не нужно, карточки построятся при следующем reindex.
CREATE TABLE IF NOT EXISTS card_chunks (
    -- AUTOINCREMENT: id пересобранного фрагмента всегда новый — по нему
    -- видно, что фрагмент пересчитан (и к нему не привязан старый вектор).
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    procedure_id INTEGER NOT NULL REFERENCES procedures(id) ON DELETE CASCADE,
    chunk_no     INTEGER NOT NULL DEFAULT 0,
    start_line   INTEGER DEFAULT 0,
    end_line     INTEGER DEFAULT 0,
    content_hash TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_card_chunks_proc ON card_chunks(procedure_id);
CREATE VIRTUAL TABLE IF NOT EXISTS card_fts USING fts5(
    head, body, tokenize='unicode61', detail=full, content='', contentless_delete=1
);
CREATE TRIGGER IF NOT EXISTS card_chunks_ad AFTER DELETE ON card_chunks BEGIN
    DELETE FROM card_fts WHERE rowid = old.id;
END;
-- Свойства объекта для запроса к данным (src/core/register_info.py): вид
-- регистра, периодичность, режим записи, план счетов; у документа —
-- регистры, по которым он делает движения (ключ «Движения», строка на
-- регистр); стандартные реквизиты — длина кода и наименования, иерархия,
-- владельцы, номер, проведение (src/core/standard_attributes.py).
-- Новая таблица (IF NOT EXISTS) — заполнится при следующем reindex.
-- Встроенная справка объектов (Ext/Help/ru.html) текстом: rowid = metadata_objects.id.
-- Ищет search_metadata (вопрос своими словами → «Отчёт о розничных продажах»),
-- начало показывает get_object_details. Новая таблица — заполнится при reindex.
CREATE VIRTUAL TABLE IF NOT EXISTS object_help_fts USING fts5(text, tokenize='unicode61');
-- Страницы справки для config_help (src/core/config_help.py): объекта (form = '') и его форм.
-- Новые таблицы — заполнятся при reindex.
CREATE TABLE IF NOT EXISTS help_pages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    object_id  INTEGER NOT NULL REFERENCES metadata_objects(id) ON DELETE CASCADE,
    form       TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_help_pages_object ON help_pages(object_id);
CREATE VIRTUAL TABLE IF NOT EXISTS help_pages_fts USING fts5(title, text, tokenize='unicode61');
CREATE TRIGGER IF NOT EXISTS help_pages_ad AFTER DELETE ON help_pages BEGIN
    DELETE FROM help_pages_fts WHERE rowid = old.id;
END;
-- Запросы схем компоновки данных отчётов (src/core/knowledge_sources.py) и объекты,
-- к которым они обращаются (ref — «РегистрНакопления.Х»; ложные отсеиваются при выдаче
-- по наличию объекта). Сырьё для знаний о базе. Новые таблицы — заполнятся при reindex.
CREATE TABLE IF NOT EXISTS object_queries (
    object_id  INTEGER NOT NULL REFERENCES metadata_objects(id) ON DELETE CASCADE,
    template   TEXT NOT NULL,
    dataset    TEXT DEFAULT '',
    query      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_object_queries_object ON object_queries(object_id);
CREATE TABLE IF NOT EXISTS object_query_refs (
    object_id  INTEGER NOT NULL REFERENCES metadata_objects(id) ON DELETE CASCADE,
    ref_cf     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_object_query_refs_object ON object_query_refs(object_id);
CREATE INDEX IF NOT EXISTS idx_object_query_refs_ref ON object_query_refs(ref_cf);
CREATE TABLE IF NOT EXISTS object_properties (
    object_id  INTEGER NOT NULL REFERENCES metadata_objects(id) ON DELETE CASCADE,
    key        TEXT NOT NULL,
    value      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_object_properties_object ON object_properties(object_id);
CREATE INDEX IF NOT EXISTS idx_object_properties_value ON object_properties(key, value);
-- Реквизиты форм (Form.xml) — для search_attributes: «где на форме индекс
-- урожайности». По модулю формы: правка формы меняет хеш модуля
-- (module_file_hash учитывает Form.xml), и её реквизиты пересобираются вместе
-- с модулем; удаление модуля удаляет их каскадом. Таблица новая (IF NOT
-- EXISTS) — в старом индексе она заполнится при следующем reindex: у
-- неизменённых модулей форм реквизиты дочитываются без переразбора
-- (Indexer.index_bsl), если не сменился отпечаток парсера.
CREATE TABLE IF NOT EXISTS form_attributes (
    id         INTEGER PRIMARY KEY,
    module_id  INTEGER NOT NULL REFERENCES modules(id) ON DELETE CASCADE,
    name       TEXT NOT NULL,
    title      TEXT DEFAULT '',
    type_desc  TEXT DEFAULT '',
    name_cf    TEXT DEFAULT '',
    search_cf  TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_form_attributes_module ON form_attributes(module_id);
-- По модулю: с каким синонимом объекта и форматом карточки построены его
-- карточки — сменился синоним или CARD_FORMAT — карточки модуля пересобираются.
CREATE TABLE IF NOT EXISTS card_modules (
    module_id      INTEGER PRIMARY KEY REFERENCES modules(id) ON DELETE CASCADE,
    object_synonym TEXT DEFAULT '',
    card_format    INTEGER DEFAULT 0
);
"""

LIBRARY_SCHEMA_SQL = """
-- Встроенные библиотеки источника (src/core/libraries.py): что регистрирует
-- процедура ПриДобавленииПодсистемы(Описание) общего модуля. kind —
-- 'library' или 'configuration' (основная конфигурация регистрируется так же).
-- version_expr — выражение версии, если её не удалось вычислить; root_source —
-- как найдена корневая подсистема ('name' | 'module'), root_note — пометка о
-- корне, общем с другой библиотекой или вложенном в её корень. Пересчитываются целиком после каждой переиндексации.
CREATE TABLE IF NOT EXISTS libraries (
    source_id    TEXT NOT NULL,
    name         TEXT NOT NULL,
    name_cf      TEXT NOT NULL,
    short_name   TEXT DEFAULT '',
    version      TEXT DEFAULT '',
    version_expr TEXT DEFAULT '',
    kind         TEXT NOT NULL DEFAULT 'library',
    subsystem    TEXT DEFAULT '',
    root_source  TEXT DEFAULT '',
    root_note  TEXT DEFAULT '',
    module_name  TEXT DEFAULT '',
    PRIMARY KEY (source_id, name_cf)
) WITHOUT ROWID;
-- Принадлежность объекта библиотеке (через рекурсивный состав её корневой
-- подсистемы). role: 'library' — код библиотеки, 'override' — модуль
-- *Переопределяемый (точка переопределения, по смыслу прикладной код), 'own' —
-- библиотека самой линейки (версия = версии конфигурации). library=none
-- скрывает только 'library'.
CREATE TABLE IF NOT EXISTS object_library (
    object_id  INTEGER NOT NULL REFERENCES metadata_objects(id) ON DELETE CASCADE,
    library_cf TEXT NOT NULL,
    role       TEXT NOT NULL DEFAULT 'library',
    PRIMARY KEY (object_id, library_cf)
) WITHOUT ROWID;
"""
SCHEMA_SQL += LIBRARY_SCHEMA_SQL



class IndexRemovedError(sqlite3.OperationalError):
    """Индекс проекта удалён, пока запрос его читал (delete_project под
    нагрузкой). Штатная ситуация, а не сбой: MCP и Web UI отвечают «проект
    удалён» без трассировки в логе. Наследник sqlite3.OperationalError —
    прежние `except sqlite3.OperationalError` продолжают его ловить. Путь к
    файлу хранится в .path, но в текст не попадает: внутренний путь сервера
    в ответе агенту ни к чему."""

    def __init__(self, path: str):
        super().__init__("индекс удалён — проект удалён во время запроса")
        self.path = path


class _Rows:
    """Результат запроса читающего соединения, уже целиком прочитанный:
    fetchone/fetchall/итерация, как у sqlite3.Cursor."""

    def __init__(self, rows: list, description):
        self._rows = rows
        self._pos = 0
        self.description = description

    def fetchone(self):
        if self._pos >= len(self._rows):
            return None
        self._pos += 1
        return self._rows[self._pos - 1]

    def fetchall(self) -> list:
        rows, self._pos = self._rows[self._pos:], len(self._rows)
        return rows

    def __iter__(self):
        while self._pos < len(self._rows):
            yield self.fetchone()


class _ReaderConnection:
    """Читающее соединение, которое можно безопасно закрыть из другого потока.

    Database.close() закрывает читающие соединения всех потоков (иначе на
    Windows index.db оставался занят). Но sqlite3.Connection.close(), пока
    другой поток выполняет на нём запрос, роняет процесс (segfault в
    CPython): так падал сервер при удалении проекта под нагрузкой MCP.
    Поэтому запрос выполняется и дочитывается целиком под блокировкой
    соединения, а close() ждёт её — не дольше одного запроса. Флаг
    закрытия ставится до ожидания: новые запросы на этом соединении уже не
    начинаются, иначе поток, выполняющий запросы подряд, перехватывал бы
    блокировку раньше close() (Lock не справедлив), и тот ждал бы вечно.

    closed_error — исключение для запроса на уже закрытом соединении. Поток
    мог получить соединение из read_conn до retire() и выполнить запрос
    после: тогда это IndexRemovedError («проект удалён»), а не
    ProgrammingError «Cannot operate on a closed database», которая
    уходила агенту как непредвиденная ошибка."""

    def __init__(self, conn: sqlite3.Connection, closed_error=None, on_idle=None):
        self._conn = conn
        self._lock = threading.Lock()
        self._closed = False
        self._active = 0
        self._idle_since = time.monotonic()
        self._shared = False
        self._idle = threading.Condition(self._lock)
        self._on_idle = on_idle
        self._lease_local = threading.local()
        self._closed_error = closed_error or (
            lambda: sqlite3.ProgrammingError("Cannot operate on a closed database."))

    def execute(self, sql: str, params=()) -> _Rows:
        try:
            with self._idle:
                if self._closed and not getattr(self._lease_local, 'count', 0):
                    raise self._closed_error()
                self._active += 1
                try:
                    cur = self._conn.execute(sql, params)
                    try:
                        rows = _Rows(cur.fetchall(), cur.description)
                    finally:
                        cur.close()
                finally:
                    self._active -= 1
                    if not self._active:
                        self._idle_since = time.monotonic()
                    self._idle.notify_all()
        finally:
            if self._on_idle is not None:
                self._on_idle()
        return rows

    def acquire(self) -> bool:
        with self._lock:
            if self._closed and not getattr(self._lease_local, 'count', 0):
                return False
            self._active += 1
            self._lease_local.count = getattr(self._lease_local, 'count', 0) + 1
            return True

    def leased_by_current_thread(self) -> bool:
        return bool(getattr(self._lease_local, 'count', 0))

    @property
    def active(self) -> int:
        with self._lock:
            return self._active

    def release(self) -> None:
        with self._idle:
            if self._active:
                self._active -= 1
                if not self._active:
                    self._idle_since = time.monotonic()
                self._lease_local.count = max(0, getattr(self._lease_local, 'count', 0) - 1)
                self._idle.notify_all()
        if self._on_idle is not None:
            self._on_idle()

    def refuse_new(self) -> None:
        """Новые запросы на этом соединении больше не начнутся."""
        with self._lock:
            self._closed = True

    def close(self, timeout: float | None = None) -> bool:
        """Закрыть соединение, дождавшись активных запросов (аренда чтения).

        timeout — предел ожидания активных запросов (R11); None — ждать без
        предела. По истечении соединение не закрывается, чтобы не оборвать
        идущий на другом потоке запрос (на Windows это оставило бы файл
        индекса занятым), и возвращается False.
        """
        with self._idle:
            self._closed = True
            deadline = None if timeout is None else time.monotonic() + timeout
            while self._active:
                if deadline is None:
                    self._idle.wait()
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._idle.wait(timeout=remaining)
            self._conn.close()          # повторный close() sqlite3 безвреден
            return True

    def __getattr__(self, name):
        return getattr(self._conn, name)


class Database:
    """Per-project SQLite database wrapper."""

    # Потоки Web UI/MCP могут обращаться к одному индексу. Держим максимум
    # восемь лениво открываемых читателей на индекс; вытесненный поток при
    # следующем запросе получит новое соединение.
    MAX_READERS = 8
    READER_IDLE_SEC = READER_IDLE_SEC

    def __init__(self, db_path: str):
        self.db_path = db_path
        lock_key = self._schema_lock_key(db_path)
        with _SCHEMA_LOCKS_GUARD:
            self._schema_lock = _SCHEMA_LOCKS.setdefault(lock_key, threading.RLock())
        self.rebuild_marker_path = db_path + '.reindex-required'
        # True, если connect() удалил индекс со старой схемой. ProjectManager
        # пересобирает его из XML, чтобы не показывать пустую БД.
        self.stale_schema_recreated = False
        self.stale_schema_removal_failed = False
        self.conn: sqlite3.Connection | None = None  # the single writer
        self._local = threading.local()               # per-thread readers (Этап 4/D7)
        # Все выданные читающие соединения — чтобы close() закрыл и те, что
        # открыты в других потоках (пул SDK, Web UI, TestClient). Иначе на
        # Windows файл индекса оставался занятым: rmtree в delete_project и
        # очистка временных каталогов падали с WinError 32. Поколение
        # растёт при каждом close(): поток, чьё соединение закрыли извне,
        # замечает это в read_conn и открывает новое.
        self._readers: OrderedDict[_ReaderConnection, None] = OrderedDict()
        self._readers_lock = threading.Condition()
        self._generation = 0
        # Индекс удаляется (delete_project): читающие соединения больше не
        # открываются — ни к старому файлу, который сейчас удаляет rmtree
        # (на Windows он бы стал занят), ни к новому пустому.
        self._retired = False
        # (st_dev, st_ino) файла индекса при открытии — см. file_replaced().
        self._file_id: tuple[int, int] | None = None
        self._pool_lease_released = None

    @staticmethod
    def _schema_lock_key(db_path: str) -> str:
        return os.path.normcase(os.path.abspath(db_path)) if db_path not in (':memory:', '') else db_path

    @classmethod
    def forget_schema_lock(cls, db_path: str) -> None:
        """Удалить блокировку пути после удаления проекта и его индекса."""
        key = cls._schema_lock_key(db_path)
        with _SCHEMA_LOCKS_GUARD:
            _SCHEMA_LOCKS.pop(key, None)

    def _open_conn(self) -> sqlite3.Connection:
        """Open one connection with the PRAGMAs/functions every connection
        needs, whether it's the writer or a per-thread reader. WAL mode
        (already on) is what lets several connections to the same file
        coexist — one writing, the rest reading — without blocking."""
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.row_factory = sqlite3.Row
            # D5: str.casefold does full Unicode case folding (unlike SQLite's
            # built-in NOCASE, which is ASCII-only). *_cf columns are filled with
            # str.casefold() at insert time; параметр для сравнения с ними
            # приводится в Python до SQL (casefold(?) на каждой строке стоил
            # втрое больше времени). Функция в SQL остаётся для колонок без _cf
            # (casefold(a.type_desc)); deterministic=True позволяет SQLite
            # вычислить casefold(?) от параметра один раз на запрос.
            conn.create_function('casefold', 1, lambda s: s.casefold() if s is not None else None,
                                 deterministic=True)
            return conn
        except BaseException:
            conn.close()
            raise

    def connect(self) -> sqlite3.Connection:
        with self._schema_lock:
            self._recreate_if_stale_schema()
            if self.stale_schema_removal_failed:
                raise RuntimeError(f"Не удалось удалить устаревший индекс {self.db_path}; переиндексация остановлена")
            os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
            self.conn = self._open_with_retry()
            self._file_id = self._current_file_id()
            return self.conn

    def _current_file_id(self) -> tuple[int, int] | None:
        """(st_dev, st_ino) файла индекса; None — файла нет. На Windows
        st_ino — настоящий идентификатор файла (Python 3.12+)."""
        try:
            st = os.stat(self.db_path)
        except OSError:
            return None
        return st.st_dev, st.st_ino

    def file_replaced(self) -> bool:
        """Файл индекса удалён или заменён другим с тех пор, как этот
        Database его открыл (другой процесс, ariadna-index рядом с сервером,
        docker volume rm, ручное удаление). Соединения тогда читают старый
        файл: на Linux удалённый файл остаётся доступным через открытые
        дескрипторы, и поиск отдавал бы данные, которых уже нет.

        Один os.stat. Если st_ino недоступен (0 — старый Python на Windows),
        сравнивается только наличие файла."""
        if self._file_id is None or self.db_path in (':memory:', ''):
            return False
        current = self._current_file_id()
        if current is None:
            return True
        if current[1] == 0 or self._file_id[1] == 0:
            return False
        return current != self._file_id

    def read_conn(self, *, lease: bool = False) -> '_ReaderConnection':
        """Per-thread read connection (Этап 4/D7): search/call-graph/
        diagnostics reads no longer share the single writer connection
        object across threads — each thread gets its own, opened lazily
        and cached, so a background reindex on the writer doesn't
        serialize concurrent reads through the same Connection object.
        Callers must never write through this connection."""
        conn = getattr(self._local, 'conn', None)
        if conn is not None and conn.leased_by_current_thread():
            if not lease or conn.acquire():
                return conn
        if conn is not None and getattr(self._local, 'generation', None) == self._generation:
            with self._readers_lock:
                if not conn._closed and conn in self._readers:
                    self._readers.move_to_end(conn)
                    if not lease or conn.acquire():
                        return conn
                    self._readers.pop(conn, None)
        if self._retired:
            raise IndexRemovedError(self.db_path)
        # Соединения нет или его закрыл close() из другого потока.
        if not os.path.exists(self.db_path) and self.db_path not in (':memory:', ''):
            if self._generation > 0:
                # Этот Database уже закрывали, а файла нет: индекс удалили
                # (delete_project, удаление снаружи). Создать его заново
                # здесь — значит оставить пустой index.db удалённого проекта.
                raise IndexRemovedError(self.db_path)
            # Nothing to read yet — make sure the writer has created
            # the file/schema first rather than racing it here.
            with self._schema_lock:
                self.connect()
                self.init_schema()
        # Открыть и зарегистрировать — под той же блокировкой, что retire() и
        # close(): иначе соединение, открытое между проверкой _retired и
        # регистрацией, пережило бы закрытие, и на Windows rmtree удаляемого
        # индекса падал бы с WinError 32. Открытие — миллисекунды.
        with self._readers_lock:
            if self._retired:
                raise IndexRemovedError(self.db_path)
            self._trim_idle_readers_locked()
            while len(self._readers) >= self.MAX_READERS:
                oldest = next((candidate for candidate in self._readers
                               if candidate.active == 0), None)
                if oldest is not None:
                    # Не закрывать читателя, чей слот кэша потока вытесняется:
                    # вызывающий код мог сохранить соединение на всю операцию
                    # с несколькими SQL. _ReaderConnection сериализует execute(),
                    # поэтому общий читатель безопасно обслуживает другой поток,
                    # не ломая уже выданные ссылки. close()/retire() по-прежнему
                    # закрывают все соединения на границе жизненного цикла.
                    self._readers.move_to_end(oldest)
                    if lease and not oldest.acquire():
                        continue
                    oldest._shared = True
                    self._local.generation = self._generation
                    self._local.conn = oldest
                    return oldest
                self._readers_lock.wait()
                if self._retired:
                    raise IndexRemovedError(self.db_path)
            conn = _ReaderConnection(self._open_with_retry(), self._closed_reader_error,
                                     self._notify_reader_available)
            if lease:
                conn.acquire()
            self._readers[conn] = None
            self._local.generation = self._generation
        self._local.conn = conn
        return conn

    @contextmanager
    def read_lease(self, *, trim_pool: bool = True):
        """Удерживать читателя на время нескольких запросов одной операции."""
        conn = self.read_conn(lease=True)
        try:
            yield conn
        finally:
            conn.release()
            if trim_pool and self._pool_lease_released is not None:
                self._pool_lease_released()

    def _notify_reader_available(self) -> None:
        with self._readers_lock:
            self._readers_lock.notify_all()

    def trim_idle_readers(self, now: float | None = None) -> int:
        """Закрыть просроченные свободные читатели, оставив один тёплый."""
        with self._readers_lock:
            return self._trim_idle_readers_locked(now)

    def _trim_idle_readers_locked(self, now: float | None = None) -> int:
        now = time.monotonic() if now is None else now
        cutoff = now - max(0.0, self.READER_IDLE_SEC)
        idle = [reader for reader in self._readers
                if reader.active == 0 and reader._idle_since <= cutoff and not reader._closed]
        # Сохраняем самый недавно использованный открытый читатель как тёплый.
        keep = max((reader for reader in self._readers
                    if reader.active == 0 and not reader._closed),
                   key=lambda reader: reader._idle_since, default=None)
        closed = 0
        for reader in idle:
            if reader is keep:
                continue
            self._readers.pop(reader, None)
            reader.close()
            closed += 1
        return closed

    def close_thread_reader(self) -> None:
        """Освободить читающее соединение завершающегося фонового потока."""
        conn = getattr(self._local, 'conn', None)
        if conn is not None:
            # Проверка и удаление из реестра идут под той же блокировкой, что
            # выдача соединения другому потоку. Так между проверкой _shared и
            # close() никто не получит уже закрываемый объект.
            with self._readers_lock:
                shared = conn._shared
                if not shared:
                    self._readers.pop(conn, None)
                self._local.conn = None
                self._readers_lock.notify_all()
            # Соединение, разделённое между потоками, остаётся в пуле Database
            # до close()/retire(): один поток не может закрыть чужую ссылку.
            if not shared:
                conn.close()

    def _closed_reader_error(self) -> sqlite3.Error:
        if self._retired:
            return IndexRemovedError(self.db_path)
        return sqlite3.ProgrammingError("Cannot operate on a closed database.")

    def _open_with_retry(self, attempts: int = 3) -> sqlite3.Connection:
        """Этап U0/U13: opening a *new* reader occasionally fails with
        `unable to open database file` under load (seen once in the audit —
        a search returned HTTP 500 and did not reproduce on eight retries).
        It's transient — SQLite is opening the WAL/-shm sidecars while the
        indexer holds them — so a couple of short retries turn a 500 into a
        slightly slower successful request. Only the open is retried; a
        genuinely missing/corrupt file still raises after the last attempt."""
        delay = 0.05
        for attempt in range(1, attempts + 1):
            try:
                return self._open_conn()
            except sqlite3.OperationalError:
                if attempt == attempts:
                    raise
                time.sleep(delay)
                delay *= 3
        raise AssertionError("unreachable")   # pragma: no cover

    @staticmethod
    def has_current_schema(conn: sqlite3.Connection) -> bool:
        """Есть ли в индексе таблица с текстами модулей."""
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='module_text'"
        ).fetchone() is not None

    def read_module_text(self, module_id: int) -> str | None:
        """Текст, из которого построены FTS и границы процедур модуля."""
        row = self.read_conn().execute(
            "SELECT content FROM module_text WHERE module_id=?", (module_id,)
        ).fetchone()
        return zlib.decompress(row[0]).decode('utf-8') if row is not None else None

    def _recreate_if_stale_schema(self):
        # Не проверять существующую схему одновременно с её первичной
        # публикацией другим Database для того же пути.
        with self._schema_lock:
            self._recreate_if_stale_schema_locked()

    def _recreate_if_stale_schema_locked(self):
        """
        No migrations (per IMPROVEMENT_PLAN): the index is fully rebuilt
        from source on reindex, so a DB created under an older schema is
        just deleted and recreated empty rather than ALTERed in place.
        Проверка таблицы module_text распознаёт индексы, построенные без
        исходного текста модулей.
        """
        self.stale_schema_removal_failed = False
        if self.db_path in (':memory:', '') or not os.path.exists(self.db_path):
            return
        try:
            probe = sqlite3.connect(self.db_path)
            try:
                has_calls_table = probe.execute(
                    "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='calls'"
                ).fetchone()[0]
                has_new_schema = self.has_current_schema(probe)
                has_progress_phase = probe.execute(
                    "SELECT COUNT(*) FROM pragma_table_info('index_state') WHERE name='progress_phase'"
                ).fetchone()[0]
            finally:
                probe.close()
        except sqlite3.Error:
            return
        if has_calls_table and (not has_progress_phase or not has_new_schema):
            # Сначала сохранить необходимость перестроения, затем удалить
            # старый индекс. После остановки процесса ProjectManager увидит
            # маркер и возобновит построение при следующем открытии.
            with open(self.rebuild_marker_path, 'w', encoding='utf-8') as marker:
                marker.write('Index schema changed; rebuild from XML sources is required.\n')
            removals = []
            for suffix in ('', '-wal', '-shm'):
                path = Path(self.db_path + suffix)
                removals.append(remove_path_safely(path, path.parent.parent, recursive=False))
            self.stale_schema_recreated = all(removals)
            self.stale_schema_removal_failed = not self.stale_schema_recreated

    @property
    def rebuild_required(self) -> bool:
        return os.path.exists(self.rebuild_marker_path)

    def clear_rebuild_marker(self):
        path = Path(self.rebuild_marker_path)
        return remove_path_safely(path, path.parent.parent, recursive=False)

    def init_schema(self):
        with self._schema_lock:
            if self._retired:
                raise IndexRemovedError(self.db_path)
            if not self.conn:
                self.connect()
            self.conn.executescript(SCHEMA_SQL)
            self.conn.commit()

    def reset(self):
        """Clear all data, keep schema."""
        if not self.conn:
            self.connect()
        for table in ['object_library', 'libraries', 'card_chunks', 'card_fts', 'card_modules', 'form_attributes', 'object_properties',
                      'object_queries', 'object_query_refs', 'help_pages',
                      'module_stat', 'object_stat', 'graph_state', 'factory_cache', 'calls_resolved', 'calls', 'procedures', 'module_text_fts',
                      'module_text', 'form_events', 'modules',
                       'subsystem_content', 'forms', 'attributes', 'metadata_objects',
                       'unreadable_files', 'sources', 'index_state', 'parser_state']:
            self.conn.execute(f"DELETE FROM {table}")
        self.conn.execute("DELETE FROM object_help_fts")
        for fts in ('metadata_fts', 'attributes_fts', 'procedures_fts'):
            try:
                self.conn.execute(f"INSERT INTO {fts}({fts}) VALUES('rebuild')")
            except Exception:
                pass
        self.conn.commit()

    def retire(self, timeout: float | None = None):
        """Закрыть навсегда: файл индекса удаляется. В отличие от close(),
        read_conn потом не открывает новые соединения, а бросает
        OperationalError."""
        with self._readers_lock:
            self._retired = True
        self.close(timeout=timeout)

    def close(self, timeout: float | None = None):
        if self.conn:
            self.conn.close()
            self.conn = None
        self.close_readers(timeout=timeout)

    def close_readers(self, timeout: float | None = None):
        """Закрыть все читатели этого индекса и сбросить их поколение.

        timeout — предел ожидания активного запроса каждого читателя (R11);
        по истечении соединение не закрывается, а имя индекса пишется в лог.
        """
        # Читающие соединения всех потоков: открыты с check_same_thread=False,
        # поэтому закрывать их отсюда можно. Их потоки при следующем
        # read_conn увидят новое поколение и откроют соединение заново.
        with self._readers_lock:
            readers = list(self._readers)
            self._readers.clear()
            self._generation += 1
        # Сначала запретить новые запросы на всех соединениях, потом ждать
        # каждое: ожидание — самый долгий из текущих запросов, а не их сумма.
        for reader in readers:
            reader.refuse_new()
        for reader in readers:
            try:
                if not reader.close(timeout=timeout):
                    # R11: активный запрос не завершился — в лог имя индекса,
                    # соединение оставлено открытым (закрыть его посреди запроса
                    # на другом потоке нельзя).
                    logger.error("Читатель индекса %s не завершил запрос за %.0f с — "
                                 "соединение не закрыто", self.db_path, timeout)
            except sqlite3.Error:
                pass
        self._local.conn = None
        with self._readers_lock:
            self._readers_lock.notify_all()

    def get_stats(self) -> dict:
        # Read-only — uses this thread's own connection (Этап 4/D7) so
        # polling status during a background reindex never contends with
        # the writer connection the indexer thread is using.
        with self.read_lease() as conn:
            return self._get_stats(conn)

    def _get_stats(self, conn: '_ReaderConnection') -> dict:
        stats = {}
        for table in ['metadata_objects', 'attributes', 'forms', 'modules',
                       'procedures', 'calls', 'sources']:
            row = conn.execute(f"SELECT COUNT(*) as cnt FROM {table}").fetchone()
            stats[table] = row['cnt']
        kinds = conn.execute(
            "SELECT kind, COUNT(*) as cnt FROM metadata_objects GROUP BY kind ORDER BY cnt DESC"
        ).fetchall()
        stats['kinds'] = {r['kind']: r['cnt'] for r in kinds}
        state = conn.execute("SELECT * FROM index_state WHERE id=1").fetchone()
        stats['status'] = state['status'] if state else 'empty'
        stats['updated_at'] = state['updated_at'] if state else ''
        stats['index_duration_sec'] = state['index_duration_sec'] if state else 0
        stats['progress_current'] = state['progress_current'] if state else 0
        stats['progress_total'] = state['progress_total'] if state else 0
        stats['progress_phase'] = state['progress_phase'] if state else ''
        stats['unreadable_files'] = conn.execute(
            "SELECT COUNT(*) FROM unreadable_files").fetchone()[0]
        return stats

    def unreadable_files(self) -> list[dict]:
        """Нечитаемые файлы объектов метаданных (таблица unreadable_files):
        индекс неполный, объекты из них — с прошлой индексации."""
        with self.read_lease() as conn:
            rows = conn.execute(
                """SELECT source_id, full_name, path, error FROM unreadable_files
                   ORDER BY source_id, full_name""").fetchall()
        return [dict(r) for r in rows]

    def get_kind_counts(self) -> dict[str, int]:
        """Разбивка объектов по видам, без остальной статистики (Этап U0).

        Дашборду из get_stats() нужна, по сути, только она: остальные числа
        уже лежат в реестре (ProjectInfo.index_stats) и достаются бесплатно.
        А COUNT(*) по calls и procedures — это полный проход по полутора
        миллионам и полумиллиону строк, из-за которого страница проекта во
        время индексации открывалась десятки секунд. Здесь один GROUP BY по
        metadata_objects (десятки тысяч строк).
        """
        with self.read_lease() as conn:
            rows = conn.execute(
                "SELECT kind, COUNT(*) as cnt FROM metadata_objects GROUP BY kind ORDER BY cnt DESC"
            ).fetchall()
        return {r['kind']: r['cnt'] for r in rows}

    def get_index_progress(self) -> dict:
        """Только строка index_state — без COUNT(*) по таблицам (Этап U0).

        Дашборд опрашивает прогресс раз в 1.5 секунды, и делать это через
        get_stats() нельзя: тот считает COUNT(*) по семи таблицам, среди
        которых calls (на крупной конфигурации это ~1.5 млн строк). Во время самой
        индексации, когда индексатор пишет пачками при synchronous=OFF,
        такой полный проход занимает десятки секунд — опрос прогресса
        подвисал ровно тогда, когда прогресс и нужен, и страница выглядела
        замершей. Здесь читается одна строка по первичному ключу.
        """
        with self.read_lease() as conn:
            state = conn.execute("SELECT * FROM index_state WHERE id=1").fetchone()
        if state is None:
            return {'status': 'empty', 'progress_current': 0,
                    'progress_total': 0, 'progress_phase': '', 'updated_at': ''}
        return {
            'status': state['status'],
            'progress_current': state['progress_current'],
            'progress_total': state['progress_total'],
            'progress_phase': state['progress_phase'],
            'updated_at': state['updated_at'],
        }

    def get_parser_states(self, conn: sqlite3.Connection | None = None) -> dict[str, dict]:
        """{source_id: строка parser_state}. reindex читает писателем,
        diagnose_index передаёт своё читающее соединение (read_conn)."""
        conn = conn or self.conn or self.read_conn()
        return {r['source_id']: dict(r) for r in conn.execute("SELECT * FROM parser_state")}

    def mark_graph_dirty(self):
        """Входы графа вызовов изменились — следующий reindex пересчитает
        calls_resolved. Без commit: фиксируется вместе с самой правкой."""
        if not self.conn:
            self.connect()
        self.conn.execute("""INSERT INTO graph_state (id, dirty) VALUES (1, 1)
                             ON CONFLICT(id) DO UPDATE SET dirty = 1""")

    def graph_dirty(self) -> bool:
        """Граф ждёт пересчёта (нет строки — тоже)."""
        if not self.conn:
            self.connect()
        row = self.conn.execute("SELECT dirty FROM graph_state WHERE id = 1").fetchone()
        return not row or bool(row[0])

    def set_graph_dirty(self, dirty: bool):
        """Вернуть флаг, поставленный на время записи (ProjectManager._index_source)."""
        if not self.conn:
            self.connect()
        self.conn.execute("UPDATE graph_state SET dirty = ? WHERE id = 1", (int(dirty),))
        self.conn.commit()

    def graph_is_current(self, resolver: str) -> bool:
        if not self.conn:
            self.connect()
        row = self.conn.execute("SELECT resolver, dirty FROM graph_state WHERE id = 1").fetchone()
        return bool(row and resolver and not row[1] and row[0] == resolver)

    def set_graph_resolved(self, resolver: str):
        if not self.conn:
            self.connect()
        self.conn.execute("""INSERT INTO graph_state (id, resolver, dirty) VALUES (1, ?, 0)
                             ON CONFLICT(id) DO UPDATE SET resolver = excluded.resolver, dirty = 0""",
                          (resolver,))
        self.conn.commit()

    def set_parser_fingerprint(self, source_id: str, fingerprint: str,
                               full_reparse_reason: str = ''):
        """Записать отпечаток, которым только что разобран источник;
        full_reparse_reason — если разбор был полным из-за смены парсера."""
        now = datetime.now().isoformat()
        if not self.conn:
            self.connect()
        self.conn.execute(
            """INSERT INTO parser_state (source_id, fingerprint, updated_at)
               VALUES (?, ?, ?)
               ON CONFLICT(source_id) DO UPDATE SET fingerprint=excluded.fingerprint,
                                                    updated_at=excluded.updated_at""",
            (source_id, fingerprint, now))
        if full_reparse_reason:
            self.conn.execute(
                "UPDATE parser_state SET last_full_reparse_at=?, last_full_reparse_reason=? "
                "WHERE source_id=?", (now, full_reparse_reason, source_id))
        self.conn.commit()

    def update_state(self, *, updated_at=None, **kwargs):
        now = updated_at or datetime.now().isoformat()
        if self._retired:
            raise IndexRemovedError(self.db_path)
        if not self.conn:
            self.connect()
        existing = self.conn.execute("SELECT id FROM index_state WHERE id=1").fetchone()
        if not existing:
            self.conn.execute("INSERT INTO index_state (id, created_at, updated_at) VALUES (1, ?, ?)", (now, now))
        fields = ', '.join(f'{key}=?' for key in (*kwargs, 'updated_at'))
        self.conn.execute(f"UPDATE index_state SET {fields} WHERE id=1", (*kwargs.values(), now))
        self.conn.commit()
