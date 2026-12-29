"""
Search engine: FTS5 queries + LIKE fallback for Cyrillic.
Works against a per-project SQLite database.

Source awareness
----------------
All search methods accept an optional ``source_id`` filter and include
``source_id`` + ``source_label`` in every result row, so the UI/CLI can
distinguish objects with identical ``full_name`` coming from different
sources (main config vs extensions).
"""

import logging
import re
import sqlite3
from typing import NamedTuple
from functools import wraps

from .db import Database
from .register_info import RECORDS, VALUE_TYPE, query_hints
from .standard_attributes import standard_attributes_line
from .metadata_model import canonicalize_kind

logger = logging.getLogger('ariadna')


# Пределы search_code: каждый модуль-кандидат перечитывается с диска (FTS
# без хранимого текста), поэтому без них один частый запрос читал бы тысячи
# файлов. Сработавший предел поиск сообщает (search_code_limited), а
# инструмент MCP — пользователю, вместо «показано всё».
SEARCH_CODE_FTS_MODULES = 50         # модулей-кандидатов из FTS
SEARCH_CODE_FALLBACK_MODULES = 300   # модулей в резервном просмотре без FTS
ATTRIBUTES_BRIEF = 30        # реквизитов в краткой карточке объекта
KEY_ATTRIBUTES_BRIEF = 60    # но измерений и ресурсов регистра — до стольких
SEARCH_CODE_MAX_PER_MODULE = 5       # вхождений из одного модуля
RECORDED_BY_BRIEF = 15               # документов-регистраторов в detail="brief"
SUBSYSTEM_CONTENT_BRIEF = 50         # объектов состава подсистемы в detail="brief"

# Ранжированный поиск объектов метаданных (search_metadata): вопрос своими
# словами — «сколько должны пайщикам», «где сейчас техника» — по основам слов
# (cards.card_fts_query), с весом синонима выше имени и с учётом реквизитов
# объекта: «расход горючего», «себестоимость» — это ресурсы регистра, а не
# его синоним. Подобрано на наборе вопросов к данным (docs/hybrid-search.md).
METADATA_FTS_WEIGHTS = (1.0, 3.0, 6.0, 1.0)      # full_name, name, synonym, comment
ATTRIBUTE_FTS_WEIGHTS = (2.0, 4.0, 0.5, 1.0)     # name, synonym, type_desc, comment
METADATA_ATTRIBUTE_WEIGHT = 0.5                  # доля лучшего реквизита в ранге объекта
METADATA_HELP_WEIGHT = 0.15                      # доля встроенной справки объекта в его ранге
METADATA_HELP_POOL = 100                         # кандидатов из справки (object_help_fts)
HELP_BRIEF_CHARS = 600                           # справка в карточке detail=brief
HELP_FULL_CHARS = 6000                           # и в detail=full
METADATA_DATA_KIND_BOOST = 1.3                   # объекты, в которых лежат данные
METADATA_DATA_KINDS = ('РегистрНакопления', 'РегистрСведений', 'РегистрБухгалтерии',
                       'РегистрРасчета', 'Документ', 'Справочник', 'ПланВидовХарактеристик',
                       'ПланСчетов', 'Перечисление')
# Одноимённые объекты разных видов (Справочник.Номенклатура и
# ОпределяемыйТип.Номенклатура): сначала те, в которых лежат данные, в порядке
# METADATA_DATA_KINDS.
_DATA_KIND_ORDER = ('CASE m.kind ' + ' '.join(f"WHEN '{k}' THEN {i}" for i, k in enumerate(METADATA_DATA_KINDS))
                    + f' ELSE {len(METADATA_DATA_KINDS)} END')
# Объект, в имени которого есть каждое слово запроса («поступление товаров» —
# ПоступлениеТоваровУслуг): имя одно слитное слово, полнотекстовый индекс его
# по частям не находит. Прибавка к рангу (BM25 отрицательный — меньше лучше).
METADATA_NAME_WORDS_SCORE = -12.0
# search_attributes своими словами: доля ранга объекта-владельца в ранге
# реквизита («расход горючего» у регистра «Выполненные работы»).
ATTRIBUTE_OWNER_WEIGHT = 0.5
METADATA_POOL = 200                              # кандидатов-объектов из FTS
METADATA_ATTRIBUTE_POOL = 400                    # кандидатов-реквизитов из FTS


class CodeSearchResult(NamedTuple):
    """Результат search_code_limited: вхождения и оговорки к ним."""
    results: list[dict]
    truncated: bool       # сработал один из пределов SEARCH_CODE_*
    unreadable: int       # модулей-кандидатов, чей файл не удалось прочитать
    readable: int         # модулей-кандидатов, прочитанных с диска
    # Какой предел числа модулей сработал: SEARCH_CODE_FTS_MODULES (обычный
    # путь) или SEARCH_CODE_FALLBACK_MODULES (резервный); None — ни один.
    modules_cap: int | None = None
    per_module_capped: bool = False   # в каком-то модуле строк больше SEARCH_CODE_MAX_PER_MODULE
    # Вхождения найдены через FTS: кандидаты — модули со словом, которое
    # НАЧИНАЕТСЯ с запроса. Модуль, где запрос есть только внутри
    # идентификатора («Остатки» в «ТоварыНаСкладахОстатки»), туда не попадает,
    # а резервный просмотр включается только при пустом ответе FTS.
    prefix_only: bool = False


def _fts_rows(conn, sql: str, params) -> list:
    """Выполнить запрос с FTS5 MATCH. Ошибку разбора выражения fts5 не
    выпускать наружу: вызывающий получает пустой список и идёт своим
    резервным путём (LIKE / просмотр модулей). Прочие ошибки SQLite —
    как есть."""
    try:
        return conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError as e:
        if 'fts5' not in str(e):
            raise
        logger.warning("Ошибка FTS5, используется резервный поиск: %s", e)
        return []


def resolve_module_ids(conn, module_name: str, source_id: str | None = None) -> list[int]:
    """Ids of the modules that best match a user-typed module name.

    Ranked, and only the best-ranked group is returned: exact name
    ("ОбщийМодуль.ОбщегоНазначения.Модуль", or a bare common-module name
    in an index built from a configuration report before 1.3) → a common module's short name
    ("ОбщегоНазначения") → a whole dotted segment ("Номенклатура.МодульМенеджера")
    → plain substring, shortest name first. A bare substring match alone
    would let "ОбщегоНазначения" resolve to "ОтчетыОбщегоНазначения".
    """
    q = (module_name or '').strip().replace('\\', '/').casefold()
    if not q:
        return []
    conds = ["name_cf LIKE '%' || :q || '%'"]
    params: dict = {'q': q}
    if source_id:
        conds.append("source_id = :sid")
        params['sid'] = source_id
    rows = conn.execute(
        f"""SELECT id, CASE
                WHEN name_cf = :q THEN 0
                WHEN name_cf = 'общиймодуль.' || :q || '.модуль' THEN 1
                WHEN name_cf LIKE :q || '.%' OR name_cf LIKE '%.' || :q
                     OR name_cf LIKE '%.' || :q || '.%' THEN 2
                ELSE 3 END AS rnk
            FROM modules WHERE {' AND '.join(conds)}
            ORDER BY rnk, length(name), name""", params).fetchall()
    if not rows:
        return []
    best = rows[0]['rnk']
    return [r['id'] for r in rows if r['rnk'] == best]


class SearchEngine:
    """Search over indexed 1C configuration metadata."""

    def __init__(self, db: Database, glossary=None):
        self.db = db
        # Словарь проекта (glossary.Glossary) — слова пользователей → объекты и
        # процедуры; None — без словаря (движок построен не через ProjectManager).
        self.glossary = glossary
        # Этап 4/D7: no longer forces the writer connection open — every
        # query here uses db.read_conn() (a per-thread reader), which
        # bootstraps the schema itself on a brand-new db_path if needed.

    # ============================================
    # SOURCE HELPERS
    # ============================================

    def list_sources(self) -> list[dict]:
        """Return all sources registered in this project's index."""
        conn = self.db.read_conn()
        rows = conn.execute(
            """SELECT id, label, source_type, config_name, config_version, indexed_at
               FROM sources ORDER BY source_type DESC, label"""
        ).fetchall()
        return [dict(r) for r in rows]

    def _source_labels(self) -> dict[str, str]:
        """{source_id: label} lookup — used to decorate result rows."""
        conn = self.db.read_conn()
        rows = conn.execute("SELECT id, label FROM sources").fetchall()
        return {r['id']: (r['label'] or r['id']) for r in rows}

    def _attach_source_labels(self, rows: list[dict]) -> list[dict]:
        """Add source_label to each row using source_id."""
        if not rows:
            return rows
        labels = self._source_labels()
        for r in rows:
            sid = r.get('source_id')
            if sid and 'source_label' not in r:
                r['source_label'] = labels.get(sid, sid)
        return rows

    # ============================================
    # ВСТРОЕННЫЕ БИБЛИОТЕКИ (src/core/libraries.py)
    # ============================================

    def list_libraries(self, source_id: str | None = None) -> list[dict]:
        """Библиотеки и основная конфигурация, зарегистрированные в источниках."""
        from .libraries import list_libraries
        return list_libraries(self.db.read_conn(), source_id)

    def library_filter(self, value: str | None):
        """Параметр library → (LibraryFilter | None, текст ошибки | None)."""
        from .libraries import resolve_filter
        return resolve_filter(self.db.read_conn(), value)

    def attach_libraries(self, rows: list[dict], by: str, name_key: str) -> list[dict]:
        """Пометить строки выдачи библиотекой их объекта: поля library
        (обозначение — краткое имя библиотеки) и library_role ('override' у точек переопределения).
        by='object' — name_key содержит full_name объекта, 'module' — имя модуля."""
        from .libraries import ROLE_OVERRIDE, object_libraries
        keys = [(r.get(name_key), r.get('source_id')) for r in rows if r.get(name_key)]
        found = object_libraries(self.db.read_conn(), keys, by)
        for r in rows:
            hit = found.get((r.get(name_key), r.get('source_id')))
            if hit:
                r['library'] = hit[0]
                if hit[1] == ROLE_OVERRIDE:
                    r['library_role'] = ROLE_OVERRIDE
        return rows

    # ============================================
    # SEARCH METHODS
    # ============================================

    def search_metadata(self, query: str, kind: str | None = None,
                         source_id: str | None = None, limit: int = 20,
                         offset: int = 0, library=None) -> list[dict]:
        """Full-text search over metadata objects. Filter by source_id optionally.

        ``kind`` accepts either the internal RU canonical name or its EN
        alias, any case (D11/Этап 2) — e.g. "Catalog" == "справочник" == "Справочник".

        Порядок выдачи: объект с именем, равным запросу, затем с таким
        синонимом (Справочник.схПоля — «Поля»); из словаря проекта; объекты,
        в имени которых есть каждое слово запроса («поступление товаров» —
        ПоступлениеТоваровУслуг); объекты, где есть
        все слова запроса (как раньше); затем ранжированный поиск по основам
        слов с учётом реквизитов (_ranked_metadata) — для вопросов своими
        словами. Резервный LIKE — только если не нашлось ничего.
        """
        conn = self.db.read_conn()
        kind = canonicalize_kind(kind) if kind else kind
        filters, filter_params = [], []
        if kind:
            filters.append("m.kind = ?")
            filter_params.append(kind)
        if source_id:
            filters.append("m.source_id = ?")
            filter_params.append(source_id)
        if library is not None:
            cond, cond_params = library.condition('m.id')
            filters.append(cond)
            filter_params.extend(cond_params)
        columns = "m.full_name, m.kind, m.name, m.synonym, m.comment, m.source_id"
        need = offset + limit

        q_cf = query.strip().casefold()
        exact = conn.execute(
            f"""SELECT {columns} FROM metadata_objects m
                WHERE (m.name_cf = ? OR m.full_name_cf = ? OR m.synonym_cf = ?)
                {''.join(' AND ' + f for f in filters)}
                ORDER BY m.synonym_cf = ?, {_DATA_KIND_ORDER}, m.full_name LIMIT ?""",
            [q_cf, q_cf, q_cf] + filter_params + [q_cf, need]).fetchall()

        where = ' AND '.join(["metadata_fts MATCH ?"] + filters)
        precise = _fts_rows(
            conn,
            f"""SELECT {columns}
                FROM metadata_fts f JOIN metadata_objects m ON m.id = f.rowid
                WHERE {where}
                ORDER BY rank LIMIT ?""",
            [self._fts_query(query)] + filter_params + [need])

        rows, seen = [], set()
        named_ids = self._objects_named_by(query, ''.join(' AND ' + f for f in filters), filter_params)
        named = []
        if named_ids:
            marks = ','.join('?' * len(named_ids))
            # Ближе к запросу — короче имя: ПоступлениеТоваров раньше ПоступлениеТоваровИзПереработки.
            named = conn.execute(
                f"""SELECT {columns} FROM metadata_objects m WHERE m.id IN ({marks})
                    ORDER BY length(m.name), {_DATA_KIND_ORDER}, m.full_name""",
                list(named_ids)).fetchall()
        for r in (list(exact) + self._glossary_objects(query, filters, filter_params)
                  + list(named) + list(precise)):
            key = (r['full_name'], r['source_id'])
            if key not in seen:
                seen.add(key)
                rows.append(dict(r))
        if len(rows) < need:
            for r in self._ranked_metadata(query, filters, filter_params):
                key = (r['full_name'], r['source_id'])
                if key not in seen:
                    seen.add(key)
                    rows.append(r)
                    if len(rows) >= need:
                        break
        found = bool(rows)
        rows = rows[offset:offset + limit]

        # LIKE fallback: progressively shorter prefixes (helps with inflection,
        # primarily Russian endings, but works language-agnostically). D5:
        # matched against the case-folded columns so Cyrillic (and EN) case
        # doesn't matter — SQLite's built-in NOCASE only folds ASCII.
        # Только для запроса из одного слова: у фразы обрезается вся строка
        # («сколько телят» → … → «ско»), и находилось случайное («НесКОЛЬко»).
        # Вопросу, на который ничего не нашлось, честнее пустой ответ —
        # агент переформулирует его словами предметной области.
        if not found and len(query.split()) == 1:
            for q in self._like_variants(query):
                q_cf = q.casefold()
                conds = ["(name_cf LIKE '%' || ? || '%' OR "
                         "full_name_cf LIKE '%' || ? || '%' OR "
                         "synonym_cf LIKE '%' || ? || '%')"]
                p: list = [q_cf, q_cf, q_cf]
                if kind:
                    conds.append("kind = ?")
                    p.append(kind)
                if source_id:
                    conds.append("source_id = ?")
                    p.append(source_id)
                if library is not None:
                    cond, cond_params = library.condition('metadata_objects.id')
                    conds.append(cond)
                    p.extend(cond_params)
                w = ' AND '.join(conds)
                p.extend([limit, offset])
                rows = conn.execute(
                    f"""SELECT full_name, kind, name, synonym, comment, source_id
                        FROM metadata_objects WHERE {w}
                        ORDER BY name LIMIT ? OFFSET ?""", p).fetchall()
                if rows:
                    break

        return self.attach_libraries(self._attach_source_labels([dict(r) for r in rows]),
                                      'object', 'full_name')

    def _ranked_metadata(self, query: str, filters: list[str], filter_params: list) -> list[dict]:
        """Объекты по любому из слов запроса (основы и корни, как у карточек
        процедур), BM25 с весами METADATA_FTS_WEIGHTS; к рангу объекта
        добавляется лучший из его реквизитов (METADATA_ATTRIBUTE_WEIGHT), а
        объекты с данными получают METADATA_DATA_KIND_BOOST. Объект, найденный
        только по реквизиту, тоже попадает в выдачу."""
        from .cards import card_fts_query
        match = card_fts_query(query)
        if not match:
            return []
        conn = self.db.read_conn()
        extra = ''.join(' AND ' + f for f in filters)
        a, b, c, d = METADATA_FTS_WEIGHTS
        scored: dict[int, tuple[float, dict]] = {}
        for r in _fts_rows(conn, f"""
                SELECT m.id, m.full_name, m.kind, m.name, m.synonym, m.comment, m.source_id,
                       bm25(metadata_fts, {a}, {b}, {c}, {d}) AS score
                FROM metadata_fts f JOIN metadata_objects m ON m.id = f.rowid
                WHERE metadata_fts MATCH ?{extra}
                ORDER BY score LIMIT ?""", [match] + filter_params + [METADATA_POOL]):
            row = dict(r)
            scored[row.pop('id')] = (row.pop('score'), row)

        a, b, c, d = ATTRIBUTE_FTS_WEIGHTS
        best: dict[int, float] = {}
        for r in _fts_rows(conn, f"""
                SELECT a.object_id, bm25(attributes_fts, {a}, {b}, {c}, {d}) AS score
                FROM attributes_fts f JOIN attributes a ON a.id = f.rowid
                JOIN metadata_objects m ON m.id = a.object_id
                WHERE attributes_fts MATCH ?{extra}
                ORDER BY score LIMIT ?""", [match] + filter_params + [METADATA_ATTRIBUTE_POOL]):
            best[r['object_id']] = min(best.get(r['object_id'], 0.0), r['score'])
        # Встроенная справка (Ext/Help): вопрос словами пользователя находит объект по описанию
        # его назначения — «розничная выручка» → Документ.ОтчетОРозничныхПродажах.
        helped: dict[int, tuple[float, str]] = {}
        for r in _fts_rows(conn, f"""
                SELECT h.rowid AS object_id, bm25(object_help_fts) AS score,
                       snippet(object_help_fts, 0, '', '', '…', 14) AS snip
                FROM object_help_fts h JOIN metadata_objects m ON m.id = h.rowid
                WHERE object_help_fts MATCH ?{extra}
                ORDER BY score LIMIT ?""", [match] + filter_params + [METADATA_HELP_POOL]):
            helped[r['object_id']] = (r['score'], r['snip'])
        missing = [oid for oid in list(best) + list(helped) if oid not in scored]
        if missing:
            marks = ','.join('?' * len(missing))
            for r in conn.execute(
                    f"""SELECT m.id, m.full_name, m.kind, m.name, m.synonym, m.comment, m.source_id
                        FROM metadata_objects m WHERE m.id IN ({marks})""", missing):
                row = dict(r)
                scored[row.pop('id')] = (0.0, row)

        named = self._objects_named_by(query, extra, filter_params)
        missing = [oid for oid in named if oid not in scored]
        if missing:
            marks = ','.join('?' * len(missing))
            for r in conn.execute(
                    f"""SELECT m.id, m.full_name, m.kind, m.name, m.synonym, m.comment, m.source_id
                        FROM metadata_objects m WHERE m.id IN ({marks})""", missing):
                row = dict(r)
                scored[row.pop('id')] = (0.0, row)

        def rank(item):
            oid, (score, row) = item
            # BM25 в SQLite отрицательный: меньше — лучше.
            score += METADATA_ATTRIBUTE_WEIGHT * best.get(oid, 0.0)
            score += METADATA_HELP_WEIGHT * helped.get(oid, (0.0, ''))[0]
            if oid in named:
                score += METADATA_NAME_WORDS_SCORE
            if row['kind'] in METADATA_DATA_KINDS:
                score *= METADATA_DATA_KIND_BOOST
            return score
        for oid, (_, row) in scored.items():
            if oid in helped and helped[oid][1]:
                row['help'] = helped[oid][1]
        return [row for _, (_, row) in sorted(scored.items(), key=rank)]

    def config_help(self, query: str, source_id: str | None = None, limit: int = 5, offset: int = 0) -> dict:
        """Встроенная справка: {'page'} — страница по точному имени, иначе {'found', 'exact'}."""
        from .config_help import has_pages, read_pages, search_pages
        conn = self.db.read_conn()
        if not has_pages(conn):
            return {'empty': True}
        if page := read_pages(conn, query, source_id, canonicalize_kind):
            return {'page': self._attach_source_labels([page])[0]}
        found, exact = search_pages(conn, _fts_rows, query, source_id, limit, offset)
        return {'found': self._attach_source_labels(found), 'exact': exact}

    def _objects_named_by(self, query: str, extra: str, filter_params: list) -> set[int]:
        """Объекты, в имени которых есть каждое слово запроса (по основе):
        «поступление товаров» → ПоступлениеТоваровУслуг. Только для запроса из
        двух и более слов: одно слово и так находится по имени через FTS."""
        from .cards import card_fts_terms, query_stems, _WORD, QUERY_STOPWORDS
        words = [w for w in _WORD.findall(query.casefold())
                 if len(w) >= 3 and w not in QUERY_STOPWORDS]
        if len(words) < 2:
            return set()
        keys = [min(query_stems(w) or [w], key=len) for w in dict.fromkeys(words)]
        conds = ' AND '.join(["m.name_cf LIKE '%' || ? || '%'"] * len(keys))
        rows = self.db.read_conn().execute(
            f"SELECT m.id FROM metadata_objects m WHERE {conds}{extra} LIMIT ?",
            keys + filter_params + [METADATA_POOL]).fetchall()
        return {r['id'] for r in rows}

    def get_object_details(self, full_name: str,
                            source_id: str | None = None) -> dict | None:
        """
        Get full details of an object by full_name.

        If ``source_id`` is given, returns that exact source's version.
        If not given and multiple sources hold this object, returns the
        first one (main > extension) AND includes ``matches`` list so
        callers can offer a source picker.
        """
        conn = self.db.read_conn()

        # Find all matching rows across sources (to detect ambiguity)
        matches = conn.execute(
            """SELECT m.*, s.label as source_label, s.source_type
               FROM metadata_objects m
               LEFT JOIN sources s ON s.id = m.source_id
               WHERE m.full_name = ?
               ORDER BY CASE s.source_type WHEN 'main' THEN 0 ELSE 1 END,
                        s.label""",
            (full_name,)).fetchall()

        # LIKE fallback if no exact match (D5: case-insensitive)
        if not matches:
            matches = conn.execute(
                """SELECT m.*, s.label as source_label, s.source_type
                   FROM metadata_objects m
                   LEFT JOIN sources s ON s.id = m.source_id
                   WHERE m.full_name_cf LIKE '%' || ? || '%'
                   ORDER BY CASE s.source_type WHEN 'main' THEN 0 ELSE 1 END,
                            s.label""",
                (full_name.casefold(),)).fetchall()

        if not matches:
            return None

        # Pick the requested source, or the first match
        if source_id:
            obj = next((m for m in matches if m['source_id'] == source_id), None)
            if obj is None:
                return None
        else:
            obj = matches[0]

        obj_id = obj['id']

        attrs = conn.execute(
            """SELECT name, kind, type_desc, synonym, comment FROM attributes
               WHERE object_id = ? AND kind NOT IN ('ТабличнаяЧасть', 'ЗначениеПеречисления')
               ORDER BY kind, name""", (obj_id,)).fetchall()

        ts_rows = conn.execute(
            "SELECT name FROM attributes WHERE object_id = ? AND kind = 'ТабличнаяЧасть' ORDER BY name",
            (obj_id,)).fetchall()

        tabular_sections = {}
        for ts in ts_rows:
            ts_name = ts['name']
            ts_attrs = conn.execute(
                """SELECT name, kind, type_desc, synonym FROM attributes
                   WHERE object_id = ? AND name LIKE ? AND kind != 'ТабличнаяЧасть'
                   ORDER BY name""",
                (obj_id, f'ТЧ.{ts_name}.%')).fetchall()
            tabular_sections[ts_name] = [dict(a) for a in ts_attrs]

        forms = conn.execute(
            "SELECT name FROM forms WHERE object_id = ? ORDER BY name", (obj_id,)).fetchall()

        enum_values = conn.execute(
            """SELECT name, synonym FROM attributes
               WHERE object_id = ? AND kind = 'ЗначениеПеречисления' ORDER BY name""",
            (obj_id,)).fetchall()

        module = conn.execute(
            """SELECT name, is_server, is_client, is_global, is_privileged, server_call
               FROM modules WHERE object_id = ?""", (obj_id,)).fetchone()

        # Для запроса к данным (register_info): свойства регистра, движения
        # документа и, для регистра, документы, которые делают по нему движения.
        properties: dict[str, list[str]] = {}
        for r in conn.execute("SELECT key, value FROM object_properties WHERE object_id = ? "
                              "ORDER BY rowid", (obj_id,)):
            properties.setdefault(r['key'], []).append(r['value'])
        # Сначала самые специализированные: документ, который пишет в
        # немногие регистры, скорее «тот самый» для этого регистра, а ввод
        # остатков и ручные операции пишут почти во всё — они в конце.
        recorded_by = [r['full_name'] for r in conn.execute(
            """SELECT m.full_name,
                      (SELECT COUNT(*) FROM object_properties q
                       WHERE q.object_id = p.object_id AND q.key = p.key) AS registers
               FROM object_properties p
               JOIN metadata_objects m ON m.id = p.object_id
               WHERE p.key = ? AND p.value = ?
               GROUP BY m.full_name ORDER BY registers, m.full_name""",
            (RECORDS, obj['full_name']))]

        # Подсистема: состав и дочерние подсистемы (прямые, на один уровень:
        # «Подсистема.X.Подсистемы.Y» / «….Subsystems.Y»).
        content = [r['content_name'] for r in conn.execute(
            "SELECT content_name FROM subsystem_content WHERE subsystem_id = ? ORDER BY id", (obj_id,))]
        children = []
        if obj['kind'] == 'Подсистема':
            prefix = obj['full_name_cf'] + '.'
            for r in conn.execute(
                    """SELECT full_name, full_name_cf, synonym FROM metadata_objects
                       WHERE source_id = ? AND kind = 'Подсистема' AND full_name_cf LIKE ? || '%'
                       ORDER BY full_name""", (obj['source_id'], prefix)):
                if r['full_name_cf'][len(prefix):].count('.') == 1:
                    children.append({'full_name': r['full_name'], 'synonym': r['synonym']})

        obj_dict = dict(obj)
        # Ambiguity info (multiple sources have this full_name)
        other_matches = [
            {'source_id': m['source_id'], 'source_label': m['source_label'] or m['source_id'],
             'source_type': m['source_type']}
            for m in matches
        ]

        return {
            'object': obj_dict,
            'attributes': [dict(a) for a in attrs],
            'tabular_sections': tabular_sections,
            'forms': [dict(f) for f in forms],
            'enum_values': [dict(e) for e in enum_values],
            'module': dict(module) if module else None,
            'properties': properties,
            'recorded_by': recorded_by,
            'subsystem_content': content,
            'child_subsystems': children,
            'source_id': obj['source_id'],
            'source_label': obj['source_label'] or obj['source_id'],
            'matches': other_matches,       # all sources that have this full_name
            'glossary': self._glossary_for_object(obj['full_name']),
            'help': self._object_help(obj['id']),
        }

    def _object_help(self, object_id: int) -> str:
        row = self.db.read_conn().execute(
            "SELECT text FROM object_help_fts WHERE rowid = ?", (object_id,)).fetchone()
        return row[0] if row else ''

    def knowledge_sources(self, kind: str | None = 'Отчет', full_name: str | None = None,
                          source_id: str | None = None, include_query: bool = False,
                          limit: int = 50, offset: int = 0) -> list[dict]:
        """Сырьё для знаний о базе: отчёты с запросами схем или регистры с отчётами,
        которые ими пользуются (src/core/knowledge_sources.py)."""
        from .knowledge_sources import sources
        return sources(self.db.read_conn(), kind, full_name, source_id, include_query, limit, offset)

    def search_attributes(self, query: str, type_filter: str | None = None,
                          source_id: str | None = None, limit: int = 30,
                          offset: int = 0) -> list[dict]:
        """Реквизиты по имени, синониму или типу. Порядок: из словаря проекта;
        реквизиты объектов со всеми словами запроса; реквизиты форм
        (kind «РеквизитФормы», object_full_name — форма) со всеми словами;
        затем, для вопроса своими словами, — ранжированный поиск реквизитов
        объектов по любому слову (_ranked_attributes). Постранично по общему
        списку."""
        need = offset + limit
        rows: list[dict] = []
        seen: set[tuple] = set()

        def add(items):
            for r in items:
                key = (r['object_full_name'], r['name'], r.get('source_id'))
                if key not in seen and len(rows) < need:
                    seen.add(key)
                    rows.append(r)

        add(self._glossary_attributes(query, source_id))
        add(self._precise_attributes(query, source_id, need))
        if len(rows) < need:
            add(self._form_attributes(query, source_id, need, 0))
        if len(rows) < need:
            add(self._ranked_attributes(query, source_id))
        rows = rows[offset:offset + limit]
        if type_filter:
            rows = [r for r in rows if type_filter.lower() in (r.get('type_desc') or '').lower()]
        return self._attach_source_labels(rows)

    # ---------------------------------------------------------- словарь
    def _glossary_for_object(self, full_name: str) -> list[dict]:
        """Записи словаря об объекте и о его реквизитах (для карточки объекта)."""
        if self.glossary is None:
            return []
        key = full_name.casefold()
        return [{'target': e.target, 'terms': e.terms, 'note': e.note}
                for e in self.glossary.entries()
                if e.target.casefold() == key or e.target.casefold().startswith(key + '.')]

    def _glossary_matches(self, query: str, kinds: tuple[str, ...]):
        if self.glossary is None or not query.strip():
            return []
        return self.glossary.match(query, kinds)

    def _glossary_objects(self, query: str, filters: list[str], filter_params: list) -> list[dict]:
        """Объекты из словаря (и объекты реквизитов из словаря) — с пометкой
        glossary: совпавший термин."""
        from .glossary import TARGET_ATTRIBUTE, TARGET_OBJECT
        rows = []
        conn = self.db.read_conn()
        for entry, term in self._glossary_matches(query, (TARGET_OBJECT, TARGET_ATTRIBUTE)):
            name = entry.target if entry.target_kind == TARGET_OBJECT else entry.target.rsplit('.', 1)[0]
            for r in conn.execute(
                    f"""SELECT m.full_name, m.kind, m.name, m.synonym, m.comment, m.source_id
                        FROM metadata_objects m WHERE m.full_name_cf = ?
                        {''.join(' AND ' + f for f in filters)}""",
                    [name.casefold()] + filter_params):
                rows.append({**dict(r), 'glossary': term})
        return rows

    def _glossary_attributes(self, query: str, source_id: str | None) -> list[dict]:
        from .glossary import TARGET_ATTRIBUTE
        rows = []
        for entry, term in self._glossary_matches(query, (TARGET_ATTRIBUTE,)):
            attr = self.find_attribute(entry.target, source_id)
            if attr:
                rows.append({**attr, 'glossary': term})
        return rows

    def find_attribute(self, target: str, source_id: str | None = None) -> dict | None:
        """Реквизит по полному имени: «РегистрНакопления.X.Сумма»,
        «Документ.X.ТЧ.Товары.Цена» (реквизит табличной части) или
        «Справочник.X.Форма.Y.Реквизит» (реквизит формы). Строка в виде выдачи
        search_attributes или None."""
        conn = self.db.read_conn()
        parts = target.split('.')
        src = ' AND m.source_id = ?' if source_id else ''
        extra = [source_id] if source_id else []
        for cut in range(len(parts) - 1, 1, -1):
            owner, name = '.'.join(parts[:cut]), '.'.join(parts[cut:])
            r = conn.execute(
                f"""SELECT a.name, a.kind, a.type_desc, a.synonym,
                           m.full_name AS object_full_name, m.source_id
                    FROM attributes a JOIN metadata_objects m ON m.id = a.object_id
                    WHERE m.full_name_cf = ? AND a.name_cf = ?{src} LIMIT 1""",
                [owner.casefold(), name.casefold()] + extra).fetchone()
            if r:
                return dict(r)
            r = conn.execute(
                f"""SELECT fa.name, 'РеквизитФормы' AS kind, fa.type_desc, fa.title AS synonym,
                           m.name AS object_full_name, m.source_id
                    FROM form_attributes fa JOIN modules m ON m.id = fa.module_id
                    WHERE m.name_cf = ? AND fa.name_cf = ?{src} LIMIT 1""",
                [owner.casefold(), name.casefold()] + extra).fetchone()
            if r:
                return dict(r)
        return None

    def resolve_glossary_target(self, target: str) -> tuple[str, str] | None:
        """Цель записи словаря — как она называется в индексе: (полное имя,
        вид: object | attribute | procedure) или None, если такого нет.
        Объект — «Справочник.X»; реквизит — «Объект.Реквизит» (и реквизит
        табличной части или формы); процедура — «Модуль.Процедура», модуль
        можно коротким именем общего модуля."""
        from .glossary import TARGET_ATTRIBUTE, TARGET_OBJECT, TARGET_PROCEDURE
        target = target.strip().strip('.')
        if not target:
            return None
        conn = self.db.read_conn()
        r = conn.execute("SELECT full_name FROM metadata_objects WHERE full_name_cf = ? LIMIT 1",
                         (target.casefold(),)).fetchone()
        if r:
            return r['full_name'], TARGET_OBJECT
        if '.' in target:
            module, proc = target.rsplit('.', 1)
            ids = resolve_module_ids(conn, module)
            if ids:
                r = conn.execute(
                    """SELECT m.name AS module, p.name AS proc FROM procedures p
                       JOIN modules m ON m.id = p.module_id
                       WHERE p.module_id = ? AND p.name_cf = ?""", (ids[0], proc.casefold())).fetchone()
                if r:
                    return f"{r['module']}.{r['proc']}", TARGET_PROCEDURE
        attr = self.find_attribute(target)
        if attr:
            return f"{attr['object_full_name']}.{attr['name']}", TARGET_ATTRIBUTE
        return None

    def _glossary_procedure_ids(self, query: str) -> list[tuple[int, str]]:
        """(id процедуры, термин) для записей словаря о процедурах."""
        from .glossary import TARGET_PROCEDURE
        out = []
        conn = self.db.read_conn()
        for entry, term in self._glossary_matches(query, (TARGET_PROCEDURE,)):
            module, proc = entry.target.rsplit('.', 1)
            for r in conn.execute(
                    """SELECT p.id FROM procedures p JOIN modules m ON m.id = p.module_id
                       WHERE m.name_cf = ? AND p.name_cf = ?""", (module.casefold(), proc.casefold())):
                out.append((r['id'], term))
        return out

    def _form_attributes(self, query: str, source_id: str | None, limit: int,
                         offset: int) -> list[dict]:
        """Реквизиты форм: каждое слово запроса — подстрока имени, заголовка
        или типа (без учёта регистра). Сначала точное имя, затем имя с
        начала запроса, затем по форме."""
        words = query.casefold().split()
        if not words or limit <= 0:
            return []
        conds = ["fa.search_cf LIKE '%' || ? || '%'"] * len(words)
        params: list = list(words)
        if source_id:
            conds.append("m.source_id = ?")
            params.append(source_id)
        whole = query.strip().casefold()
        params += [whole, whole, limit, offset]
        rows = self.db.read_conn().execute(
            f"""SELECT fa.name, 'РеквизитФормы' AS kind, fa.type_desc, fa.title AS synonym,
                      m.name AS object_full_name, m.source_id
               FROM form_attributes fa JOIN modules m ON m.id = fa.module_id
               WHERE {' AND '.join(conds)}
               ORDER BY fa.name_cf = ? DESC, fa.name_cf LIKE ? || '%' DESC, m.name, fa.name
               LIMIT ? OFFSET ?""", params).fetchall()
        return [dict(r) for r in rows]

    def _ranked_attributes(self, query: str, source_id: str | None) -> list[dict]:
        """Реквизиты по любому из слов запроса (основы, как у карточек), BM25
        с весами ATTRIBUTE_FTS_WEIGHTS; к рангу добавляется ранг объекта-
        владельца по тем же словам (ATTRIBUTE_OWNER_WEIGHT), реквизиты объектов
        с данными — с METADATA_DATA_KIND_BOOST."""
        from .cards import card_fts_query
        match = card_fts_query(query)
        if not match:
            return []
        conn = self.db.read_conn()
        src = ' AND m.source_id = ?' if source_id else ''
        extra = [source_id] if source_id else []
        a, b, c, d = METADATA_FTS_WEIGHTS
        owners = {r['id']: r['score'] for r in _fts_rows(conn, f"""
                SELECT m.id, bm25(metadata_fts, {a}, {b}, {c}, {d}) AS score
                FROM metadata_fts f JOIN metadata_objects m ON m.id = f.rowid
                WHERE metadata_fts MATCH ?{src} ORDER BY score LIMIT ?""",
                [match] + extra + [METADATA_POOL])}
        a, b, c, d = ATTRIBUTE_FTS_WEIGHTS
        rows = []
        for r in _fts_rows(conn, f"""
                SELECT a.name, a.kind, a.type_desc, a.synonym, a.object_id,
                       m.full_name AS object_full_name, m.source_id, m.kind AS object_kind,
                       bm25(attributes_fts, {a}, {b}, {c}, {d}) AS score
                FROM attributes_fts f JOIN attributes a ON a.id = f.rowid
                JOIN metadata_objects m ON m.id = a.object_id
                WHERE attributes_fts MATCH ?{src} ORDER BY score LIMIT ?""",
                [match] + extra + [METADATA_ATTRIBUTE_POOL]):
            row = dict(r)
            score = row.pop('score') + ATTRIBUTE_OWNER_WEIGHT * owners.get(row.pop('object_id'), 0.0)
            if row.pop('object_kind') in METADATA_DATA_KINDS:
                score *= METADATA_DATA_KIND_BOOST
            rows.append((score, row))
        return [row for _, row in sorted(rows, key=lambda x: x[0])]

    def _precise_attributes(self, query: str, source_id: str | None, limit: int) -> list[dict]:
        """Реквизиты, где есть все слова запроса; без результата у запроса из
        одного слова — LIKE по подстроке."""
        conn = self.db.read_conn()
        fts_query = self._fts_query(query)

        conds = ["attributes_fts MATCH ?"]
        params: list = [fts_query]
        if source_id:
            conds.append("m.source_id = ?")
            params.append(source_id)
        where = ' AND '.join(conds)
        params.append(limit)

        rows = _fts_rows(
            conn,
            f"""SELECT a.name, a.kind, a.type_desc, a.synonym,
                      m.full_name as object_full_name, m.source_id
               FROM attributes_fts f
               JOIN attributes a ON a.id = f.rowid
               JOIN metadata_objects m ON m.id = a.object_id
               WHERE {where}
               ORDER BY rank LIMIT ?""", params)

        # LIKE fallback (D5: case-insensitive); у фразы обрезка по символам
        # находила случайное — см. search_metadata.
        if not rows and len(query.split()) == 1:
            conds = ["(a.name_cf LIKE '%' || ? || '%' OR "
                     "casefold(a.synonym) LIKE '%' || casefold(?) || '%' OR "
                     "casefold(a.type_desc) LIKE '%' || casefold(?) || '%')"]
            p: list = [query.casefold(), query, query]
            if source_id:
                conds.append("m.source_id = ?")
                p.append(source_id)
            w = ' AND '.join(conds)
            p.append(limit)
            rows = conn.execute(
                f"""SELECT a.name, a.kind, a.type_desc, a.synonym,
                          m.full_name as object_full_name, m.source_id
                   FROM attributes a
                   JOIN metadata_objects m ON m.id = a.object_id
                   WHERE {w}
                   ORDER BY m.full_name, a.name LIMIT ?""", p).fetchall()
        return [dict(r) for r in rows]

    def find_references(self, object_name: str, source_id: str | None = None,
                         limit: int = 50, offset: int = 0, library=None) -> list[dict]:
        """Find where an object type is referenced in attribute types."""
        conn = self.db.read_conn()
        # D5: case-insensitive — type_desc isn't materialized into a _cf
        # column (only name/full_name/synonym per Этап 2), so casefold()
        # is applied to the source column directly at query time.
        conds = ["casefold(a.type_desc) LIKE '%' || casefold(?) || '%'"]
        params: list = [object_name]
        if source_id:
            conds.append("m.source_id = ?")
            params.append(source_id)
        if library is not None:
            cond, cond_params = library.condition('m.id')
            conds.append(cond)
            params.extend(cond_params)
        w = ' AND '.join(conds)
        # The LIKE above is a substring match, so "Номенклатура" also hits
        # СправочникСсылка.НоменклатураПоставщиков — types naming exactly
        # this object sort first.
        params.extend([object_name, object_name, limit, offset])

        rows = conn.execute(
            f"""SELECT a.name as attr_name, a.kind, a.type_desc,
                      m.full_name as object_full_name, m.source_id
               FROM attributes a JOIN metadata_objects m ON m.id = a.object_id
               WHERE {w}
               ORDER BY CASE WHEN casefold(a.type_desc) LIKE '%.' || casefold(?)
                              OR casefold(a.type_desc) LIKE '%.' || casefold(?) || ',%'
                         THEN 0 ELSE 1 END,
                        m.full_name, a.name LIMIT ? OFFSET ?""", params).fetchall()
        return self.attach_libraries(self._attach_source_labels([dict(r) for r in rows]),
                                      'object', 'object_full_name')

    def list_objects(self, kind: str | None = None,
                      source_id: str | None = None, limit: int = 100,
                      offset: int = 0) -> list[dict]:
        """List objects, optionally filtered by kind and/or source.

        ``kind`` accepts the RU canonical name or its EN alias, any case.
        """
        conn = self.db.read_conn()
        conds = []
        params: list = []
        if kind:
            conds.append("kind = ?")
            params.append(canonicalize_kind(kind))
        if source_id:
            conds.append("source_id = ?")
            params.append(source_id)
        where = ('WHERE ' + ' AND '.join(conds)) if conds else ''
        params.extend([limit, offset])
        rows = conn.execute(
            f"""SELECT full_name, kind, name, synonym, comment, source_id
                FROM metadata_objects {where}
                ORDER BY kind, name LIMIT ? OFFSET ?""", params).fetchall()
        return self._attach_source_labels([dict(r) for r in rows])

    def get_index_status(self) -> dict:
        return self.db.get_stats()

    # ============================================
    # CODE SEARCH (Phase 2)
    # ============================================

    def search_procedures(self, query: str, module_filter: str | None = None,
                          export_only: bool = False, source_id: str | None = None,
                          limit: int = 30, offset: int = 0, *, exact: bool = False,
                          library=None, api_only: bool = False) -> list[dict]:
        """Search procedures/functions by name (D5: case-insensitive).

        Параметры приводятся через casefold в Python до SQL: casefold(?) в
        запросе вызывал Python-функцию на каждой из ~500 тыс. строк и
        утраивал время вызова на индексе крупной конфигурации (scripts/bench_search_procedures.py).

        Без exact LIKE-условие по имени заставляет SQLite сканировать все
        процедуры (сотни тысяч строк) и сортировать совпадения — на это
        уходит почти всё время вызова (issue #120). Точные совпадения
        выбираются отдельно по idx_proc_name_cf: порядок выдачи тот же
        (сначала точное имя, затем LIKE-совпадения, внутри группы — по
        модулю и имени), поэтому ответ не меняется, а запросы с частым
        именем («ПриСозданииНаСервере») не платят за полный просмотр.

        api_only — только методы программного интерфейса (src/core/api_level.py):
        уровень считается по тексту модуля, поэтому совпадения отбираются в
        Python по порядку выдачи, до заполнения страницы.
        """
        from .api_level import API, attach_levels
        conn = self.db.read_conn()
        query_cf = query.casefold()
        if limit <= 0:
            return []
        need = offset + limit

        extra_conds = []
        extra_params: list = []
        if module_filter:
            module_cf = module_filter.casefold()
            if exact:
                extra_conds.append("m.name_cf IN (?, ?)")
                extra_params.extend([module_cf, f'общиймодуль.{module_cf}.модуль'])
            else:
                extra_conds.append("m.name_cf LIKE '%' || ? || '%'")
                extra_params.append(module_cf)
        if export_only or api_only:
            extra_conds.append("p.is_export = 1")
        if source_id:
            extra_conds.append("m.source_id = ?")
            extra_params.append(source_id)
        if library is not None:
            cond, cond_params = library.condition('m.object_id')
            extra_conds.append(cond)
            extra_params.extend(cond_params)
        extra = (' AND ' + ' AND '.join(extra_conds)) if extra_conds else ''

        columns = ("p.name, p.kind, p.is_export, p.directive, p.start_line, p.end_line, "
                   "p.params, p.signature, m.id as module_id, m.name as module_name, m.module_type, m.source_id")

        def finish(rows: list[dict]) -> list[dict]:
            for r in rows:
                r.pop('module_id', None)
            return self.attach_libraries(self._attach_source_labels(rows), 'module', 'module_name')

        if api_only:
            # Порядок тот же, что у двух запросов ниже: точное имя, затем совпадения.
            cond = "p.name_cf = ?" if exact else "p.name_cf LIKE '%' || ? || '%'"
            found: list[dict] = []
            matches = [dict(r) for r in conn.execute(
                f"""SELECT {columns}
                    FROM procedures p JOIN modules m ON m.id = p.module_id
                    WHERE {cond}{extra}
                    ORDER BY p.name_cf != ?, m.name, p.name""",
                [query_cf] + extra_params + [query_cf])]
            for start in range(0, len(matches), 200):
                found += [r for r in attach_levels(self.db, matches[start:start + 200])
                          if r['api_level'] == API]
                if len(found) >= need:
                    break
            return finish(found[offset:need])

        exact_rows: list = []
        if not exact:
            # Точные совпадения — по индексу; они идут первыми в выдаче, и
            # если их уже достаточно, LIKE-просмотр не нужен вовсе.
            exact_rows = conn.execute(
                f"""SELECT {columns}
                    FROM procedures p JOIN modules m ON m.id = p.module_id
                    WHERE p.name_cf = ?{extra}
                    ORDER BY m.name, p.name LIMIT ?""",
                [query_cf] + extra_params + [need]).fetchall()
            if len(exact_rows) >= need:
                return finish(attach_levels(self.db, [dict(r) for r in exact_rows[offset:offset + limit]]))

        taken = exact_rows[offset:] if offset < len(exact_rows) else []
        remaining = limit - len(taken)
        skip = max(0, offset - len(exact_rows))
        conds = ["p.name_cf = ?" if exact else "p.name_cf LIKE '%' || ? || '%'"] + extra_conds
        params: list = [query_cf] + extra_params
        if not exact:
            # Вторая часть выдачи — только не-точные совпадения: точные уже взяты.
            conds.append("p.name_cf != ?")
            params.append(query_cf)
        where = ' AND '.join(conds)
        params.extend([remaining, skip])
        rows = conn.execute(
            f"""SELECT {columns}
                FROM procedures p JOIN modules m ON m.id = p.module_id
                WHERE {where}
                ORDER BY m.name, p.name LIMIT ? OFFSET ?""", params).fetchall()
        return finish(attach_levels(self.db, [dict(r) for r in taken] + [dict(r) for r in rows]))

    def get_module_outline(self, module_name: str,
                            source_id: str | None = None) -> dict | None:
        """Get module structure: procedures with directives and line numbers
        (D5: case-insensitive)."""
        conn = self.db.read_conn()
        ids = resolve_module_ids(conn, module_name, source_id)
        if not ids:
            return None
        mod = conn.execute(
            """SELECT m.*, s.label as source_label
               FROM modules m LEFT JOIN sources s ON s.id = m.source_id
               WHERE m.id = ?""", (ids[0],)).fetchone()
        if not mod:
            return None

        procs = conn.execute("""
            SELECT name, kind, is_export, directive, start_line, end_line, params
            FROM procedures WHERE module_id = ? ORDER BY start_line""",
            (mod['id'],)).fetchall()

        from .api_level import attach_levels
        return {
            'module': dict(mod),
            'procedures': attach_levels(self.db, [
                {**dict(p), 'module_id': mod['id'], 'module_type': mod['module_type']} for p in procs]),
            'source_id': mod['source_id'],
            'source_label': mod['source_label'] or mod['source_id'],
        }

    def get_procedure_context(self, module_name: str, procedure_name: str,
                              source_id: str | None = None) -> dict | str:
        """Всё о процедуре, кроме кода, — для get_procedure_context: объявление,
        строки, объект и его синоним, область и строки комментария над
        объявлением (из текста модуля в индексе), кто вызывает (сначала по числу мест
        вызова) и что
        вызывает (разрешённые вызовы и неразрешённые имена). Строка — ошибка
        «не найдено» с подсказкой."""
        from .api_level import SKIPPED_MODULE_TYPES, ModuleLevels
        from .cards import _regions, doc_comment_lines
        conn = self.db.read_conn()
        ids = resolve_module_ids(conn, module_name, source_id)
        if not ids:
            return (f"Module '{module_name}' not found. Find the module with "
                    f"search_procedures(query=\"{procedure_name}\") — its output starts with the module name.")
        mod = conn.execute(
            """SELECT m.*, s.label AS source_label, o.full_name AS object_full_name,
                      o.synonym AS object_synonym
               FROM modules m LEFT JOIN sources s ON s.id = m.source_id
               LEFT JOIN metadata_objects o ON o.id = m.object_id
               WHERE m.id = ?""", (ids[0],)).fetchone()
        proc = conn.execute(
            "SELECT * FROM procedures WHERE module_id = ? AND name_cf = ?",
            (mod['id'], procedure_name.strip().casefold())).fetchone()
        if not proc:
            return (f"Procedure '{procedure_name}' not found in module {mod['name']}. "
                    f"List its procedures with get_module_outline(module_name=\"{mod['name']}\").")

        region, comment = '', []
        content = self.db.read_module_text(mod['id'])
        lines = content.splitlines() if content is not None else []
        if lines:
            regions = _regions(lines)
            if 0 < proc['start_line'] <= len(regions):
                region = regions[proc['start_line'] - 1]
            comment = doc_comment_lines(lines, proc['start_line'])
        api_level = (ModuleLevels(content).level(proc['start_line'])
                     if proc['is_export'] and mod['module_type'] not in SKIPPED_MODULE_TYPES else '')

        callers = [dict(r) for r in conn.execute(
            """SELECT m.name AS module_name, p.name AS procedure_name, COUNT(*) AS sites,
                      MIN(c.line) AS line
               FROM calls_resolved r JOIN calls c ON c.id = r.call_id
               JOIN procedures p ON p.id = c.caller_id JOIN modules m ON m.id = p.module_id
               WHERE r.callee_id = ?
               GROUP BY p.id ORDER BY sites DESC, m.name, p.name""", (proc['id'],))]
        callees = [dict(r) for r in conn.execute(
            """SELECT m.name AS module_name, p.name AS procedure_name, COUNT(*) AS sites,
                      MIN(c.line) AS line
               FROM calls c JOIN calls_resolved r ON r.call_id = c.id
               JOIN procedures p ON p.id = r.callee_id JOIN modules m ON m.id = p.module_id
               WHERE c.caller_id = ?
               GROUP BY p.id ORDER BY MIN(c.line)""", (proc['id'],))]
        unresolved = [dict(r) for r in conn.execute(
            """SELECT c.callee_name AS name, COUNT(*) AS sites, MIN(c.line) AS line
               FROM calls c
               WHERE c.caller_id = ? AND c.callee_kind != 'manager_object' AND NOT EXISTS
                     (SELECT 1 FROM calls_resolved r WHERE r.call_id = c.id)
               GROUP BY c.callee_name ORDER BY MIN(c.line)""", (proc['id'],))]
        entry = self.glossary.for_target(f"{mod['name']}.{proc['name']}") if self.glossary else None
        return {
            'module': dict(mod),
            'procedure': dict(proc),
            'glossary': {'terms': entry.terms, 'note': entry.note} if entry else None,
            'source_label': mod['source_label'] or mod['source_id'],
            'region': region,
            'api_level': api_level,
            'comment': comment,
            'file_readable': bool(lines),
            'callers': callers,
            'callees': callees,
            'unresolved': unresolved,
        }

    def search_code(self, query: str, file_pattern: str | None = None,
                    source_id: str | None = None, limit: int = 30,
                    offset: int = 0, library=None) -> list[dict]:
        """Вхождения query в тексте модулей — см. search_code_limited(); здесь
        только результаты, без признака сработавшего предела (Web UI)."""
        return self.search_code_limited(query, file_pattern=file_pattern, source_id=source_id,
                                        limit=limit, offset=offset, library=library).results

    def search_code_limited(self, query: str, file_pattern: str | None = None,
                            source_id: str | None = None, limit: int = 30,
                            offset: int = 0, library=None) -> CodeSearchResult:
        """
        Full-text search over the raw source of every indexed BSL module
        (Этап 3 / D6) — finds assignments, query text (SELECT ...),
        comments, anything, not just recognized call sites the way the old
        implementation (grep over calls.context) did.

        Each result is one occurrence: module, matched line number, and
        ±1 line of context, computed from where the match actually sits in
        the module's text (module_text_fts stores the whole file).

        truncated — сработал ли один из пределов SEARCH_CODE_*: тогда
        вхождения за пределами просмотренных модулей (или сверх
        SEARCH_CODE_MAX_PER_MODULE в одном модуле) не показаны.
        unreadable/readable — сколько модулей-кандидатов не удалось и
        удалось прочитать с диска: пустой результат при недоступной
        выгрузке — это не «ничего не найдено».
        """
        conn = self.db.read_conn()
        query = query.strip()
        if not query:
            return CodeSearchResult([], False, 0, 0)

        fts_query = self._fts_query(query)
        conds = ["module_text_fts MATCH ?"]
        params: list = [fts_query]
        if source_id:
            conds.append("m.source_id = ?")
            params.append(source_id)
        if file_pattern:
            conds.append("m.file_path LIKE ?")
            params.append(f'%{file_pattern}%')
        if library is not None:
            cond, cond_params = library.condition('m.object_id')
            conds.append(cond)
            params.extend(cond_params)
        where = ' AND '.join(conds)

        # No "ORDER BY rank": module_text_fts uses detail=none (size
        # contingency — see db.py), which doesn't support bm25()/rank.
        # На одну строку больше предела — чтобы знать, что он сработал.
        cap = SEARCH_CODE_FTS_MODULES
        rows = _fts_rows(conn, f"""
            SELECT f.rowid as module_id, m.name as module_name,
                   m.file_path, m.source_id
            FROM module_text_fts f
            JOIN modules m ON m.id = f.rowid
            WHERE {where}
            ORDER BY m.name LIMIT ?""", params + [cap + 1])
        fts_capped = len(rows) > cap
        modules_cap = cap if fts_capped else None

        results, per_module_capped, unreadable, readable = self._extract_code_matches(
            rows[:cap], query, limit, offset=offset)
        prefix_only = bool(results)

        # Fallback (D5: case-insensitive) — covers queries FTS5's unicode61
        # tokenizer won't prefix-match (e.g. leading punctuation).
        # Просматриваем сжатый текст модулей, поэтому число кандидатов ограничено.
        if not results:
            conds = ["file_path != ''"]
            p: list = []
            if source_id:
                conds.append("source_id = ?")
                p.append(source_id)
            if file_pattern:
                conds.append("file_path LIKE ?")
                p.append(f'%{file_pattern}%')
            if library is not None:
                cond, cond_params = library.condition('modules.object_id')
                conds.append(cond)
                p.extend(cond_params)
            w = ' AND '.join(conds)
            cap = SEARCH_CODE_FALLBACK_MODULES
            rows = conn.execute(f"""
                SELECT id as module_id, name as module_name, file_path, source_id
                FROM modules WHERE {w} LIMIT ?""", p + [cap + 1]).fetchall()
            results, fb_per_module, fb_unreadable, fb_readable = self._extract_code_matches(
                rows[:cap], query, limit, offset=offset)
            fb_modules_cap = cap if len(rows) > cap else None
            if results:
                modules_cap, per_module_capped = fb_modules_cap, fb_per_module
            else:
                # Пустой ответ при сработавшем пределе любого из путей — тоже
                # неполный: вхождение может быть в непросмотренном модуле.
                modules_cap = fb_modules_cap or modules_cap
                per_module_capped = per_module_capped or fb_per_module
            # Резервный путь просматривает модули шире FTS-кандидатов, поэтому
            # его счётчики и описывают итог.
            unreadable, readable = fb_unreadable, fb_readable

        return CodeSearchResult(self.attach_libraries(self._attach_source_labels(results),
                                                       'module', 'module_name'),
                                bool(modules_cap) or per_module_capped, unreadable, readable,
                                modules_cap=modules_cap, per_module_capped=per_module_capped,
                                prefix_only=prefix_only)

    def _extract_code_matches(self, rows, query: str, limit: int,
                               max_per_module: int | None = None,
                               offset: int = 0) -> tuple[list[dict], bool, int, int]:
        """Locate each occurrence of ``query`` (case-insensitive) inside the
        matched modules' text and build a module:line + ±1 line context
        result for it — the line number is computed from the match's
        character offset in the text stored in the index.

        ``offset`` skips that many matches (across all candidate modules,
        in the same scan order) before collecting into ``results`` —
        there's no SQL LIMIT/OFFSET here since matches are found by
        scanning file text, not a query.

        Каждая строка с вхождениями — одна запись. Возвращает (вхождения,
        в каком-то модуле строк с вхождениями больше
        max_per_module — по умолчанию SEARCH_CODE_MAX_PER_MODULE — и лишние
        пропущены, модулей не прочитано, модулей прочитано). Считаются только
        модули, до которых дошёл просмотр.
        """
        if max_per_module is None:
            max_per_module = SEARCH_CODE_MAX_PER_MODULE
        needle = query.casefold()
        if not needle:
            return [], False, 0, 0

        results = []
        skipped = 0
        capped = False
        unreadable = readable = 0
        for row in rows:
            content = self.db.read_module_text(row['module_id'])
            if content is None:
                unreadable += 1
                continue
            readable += 1
            hay = content.casefold()
            lines = content.split('\n')

            start = 0
            hits = 0
            while hits < max_per_module and len(results) < limit:
                idx = hay.find(needle, start)
                if idx == -1:
                    break
                hits += 1
                # Одна строка — одна запись: остальные вхождения на той же
                # строке дали бы дубли с тем же модуль:строка и контекстом
                # (запрос `"`), и max_per_module считает строки, а не вхождения.
                eol = hay.find('\n', idx)
                start = len(hay) if eol == -1 else eol + 1
                if skipped < offset:
                    skipped += 1
                    continue
                line_no = content.count('\n', 0, idx) + 1
                line_idx = line_no - 1
                ctx = '\n'.join(lines[max(0, line_idx - 1):min(len(lines), line_idx + 2)])
                results.append({
                    'module_id': row['module_id'],
                    'module_name': row['module_name'],
                    'file_path': row['file_path'],
                    'source_id': row['source_id'],
                    'line': line_no,
                    'context': ctx,
                })
            if hits >= max_per_module and hay.find(needle, start) != -1:
                capped = True
            if len(results) >= limit:
                break
        return results, capped, unreadable, readable

    # ============================================
    # FTS HELPERS
    # ============================================

    def _fts_query(self, query: str) -> str:
        """Запрос FTS5: каждое слово — строка в кавычках с префиксом.

        Слова выделяются так же, как их режет токенизатор unicode61 (\\w+ с
        Unicode), остальное — разделители. Голая пунктуация в MATCH — это
        синтаксическая ошибка fts5 («Справочник.Номенклатура» падала на
        точке), а в кавычках fts5 не разбирает операторы (NOT, NEAR, `:`).
        Точное совпадение подстроки там, где оно важно (search_code), всё
        равно проверяется по исходному запросу целиком.
        """
        words = re.findall(r'\w+', query)
        if not words:
            return '""'
        return ' '.join(f'"{w}"*' for w in words)

    def _like_variants(self, query: str) -> list[str]:
        """
        Generate progressive-prefix fallback variants for LIKE search.

        When FTS5 returns no hits (e.g. unusual punctuation or the index
        tokenizer didn't match the user's morphology), we retry with
        progressively shorter prefixes, wrapping each in ``%...%`` for LIKE.

        Works for both English and Russian — the shortening is a raw
        character-by-character trim that doesn't depend on a locale.
        It matters more for Russian because inflection changes word
        endings (запись → записи → записью), but the same mechanism
        rescues rare English misses too. Stops at 2 chars minimum.

        Example: "Поле" → ["Поле", "Пол", "По"]
                 "Account" → ["Account", "Accoun", "Accou", "Acco", "Acc", "Ac"]
        """
        query = query.strip()
        variants = [query]
        while len(query) > 2:
            query = query[:-1]
            variants.append(query)
        return variants


def _lease_search_operation(method):
    """Удерживать Database reader на время всей публичной операции поиска."""
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with self.db.read_lease():
            return method(self, *args, **kwargs)
    return wrapped


for _method_name, _method in tuple(vars(SearchEngine).items()):
    if not _method_name.startswith('_') and callable(_method):
        setattr(SearchEngine, _method_name, _lease_search_operation(_method))


# ============================================
# FORMATTERS (compact text for MCP responses)
# ============================================

def library_suffix(row: dict) -> str:
    from .libraries import suffix
    return suffix(row)


def _src_suffix(row: dict) -> str:
    lbl = row.get('source_label') or row.get('source_id')
    return f"  @{lbl}" if lbl else ''


def format_search_results(results: list[dict], max_items: int = 20, start_index: int = 1) -> str:
    if not results:
        return "No results found."
    lines = [f"Found {len(results)} result(s):"]
    for i, r in enumerate(results[:max_items], start_index):
        full_name = r.get('full_name', r.get('object_full_name', ''))
        synonym = r.get('synonym', '')
        name = r.get('name', '') or r.get('attr_name', '')
        if 'object_full_name' in r and name:
            # Attribute rows (search_attributes / find_references): without
            # the attribute name two hits on one object print identically.
            full_name = f"{full_name}.{name}"
        type_desc = r.get('type_desc', '')
        comment = r.get('comment', '')
        if r.get('glossary'):
            comment = f"словарь: «{r['glossary']}»" + (f"; {comment}" if comment else '')
        elif r.get('help'):
            comment = f"справка: «{' '.join(r['help'].split())}»"
        parts = [f"{i}. {full_name}"]
        if synonym and synonym != name:
            parts.append(f"({synonym})")
        if type_desc:
            parts.append(f"[{type_desc}]")
        if comment:
            parts.append(f"— {comment[:200] if r.get('help') and not r.get('glossary') else comment[:80]}")
        parts.append(_src_suffix(r) + library_suffix(r))
        lines.append(' '.join(p for p in parts if p))
    if len(results) > max_items:
        lines.append(f"... and {len(results) - max_items} more")
    return '\n'.join(lines)


def format_object_details(details: dict, detail: str = 'brief') -> str:
    """
    ``detail``: 'brief' (default, Этап 6 token budget) shows counts + the
    first 30 attributes + tabular section names without their column
    contents; 'full' shows everything.
    """
    if not details:
        return "Object not found."
    obj = details['object']
    src = details.get('source_label') or details.get('source_id') or ''
    title_suffix = f"  @{src}" if src else ''
    lines = [f"# {obj['full_name']}{title_suffix}",
             f"Синоним: {obj.get('synonym', '')}"]
    if obj.get('comment'):
        lines.append(f"Комментарий: {obj['comment']}")
    help_text = details.get('help') or ''
    if help_text:
        cap = HELP_FULL_CHARS if detail == 'full' else HELP_BRIEF_CHARS
        shown = help_text[:cap].rstrip()
        more = '' if len(help_text) <= cap else (
            ' … (detail="full" — подробнее)' if detail != 'full' else f' … (справка длиннее: {len(help_text)} символов)')
        lines.append(f"Справка: {shown}{more}")

    # Ambiguity warning
    matches = details.get('matches', [])
    if len(matches) > 1:
        other = [m['source_label'] for m in matches if m['source_id'] != details.get('source_id')]
        if other:
            lines.append(f"⚠ Этот объект есть также в источниках: {', '.join(other)}")

    value_type = (details.get('properties') or {}).get(VALUE_TYPE) or []
    if value_type:
        lines.append(f"Тип: {value_type[0]}")

    resources = [a['name'] for a in details.get('attributes', []) if a['kind'] == 'Ресурс']
    hints = query_hints(obj['full_name'], obj.get('kind', ''), details.get('properties') or {},
                        resources)
    if hints:
        lines.append('')
        lines.extend(hints)
    records = (details.get('properties') or {}).get(RECORDS) or []
    if records:
        lines.append(f"\nДвижения по регистрам ({len(records)}): {', '.join(records)}")
    recorded_by = details.get('recorded_by') or []
    if recorded_by:
        shown = recorded_by if detail == 'full' else recorded_by[:RECORDED_BY_BRIEF]
        more = (f" … и ещё {len(recorded_by) - len(shown)} (detail=\"full\")"
                if len(shown) < len(recorded_by) else '')
        lines.append(f"\nДвижения делают документы ({len(recorded_by)}): {', '.join(shown)}{more}")

    glossary = details.get('glossary') or []
    if glossary:
        lines.append('')
        for g in glossary:
            target = obj['full_name']
            what = 'Словарь' if g['target'].casefold() == target.casefold() \
                else f"Словарь, {g['target'][len(target) + 1:]}"
            note = f" — {g['note']}" if g.get('note') else ''
            lines.append(f"{what}: {', '.join('«' + t + '»' for t in g['terms'])}{note}")

    if details.get('module'):
        m = details['module']
        flags = []
        if m.get('is_server'): flags.append('Сервер')
        if m.get('is_client'): flags.append('Клиент')
        if m.get('is_global'): flags.append('Глобальный')
        if m.get('is_privileged'): flags.append('Привилегированный')
        if m.get('server_call'): flags.append('ВызовСервера')
        if flags:
            lines.append(f"Флаги: {', '.join(flags)}")
    standard = standard_attributes_line(obj.get('kind', ''), details.get('properties') or {})
    if standard:
        lines.append(f"\n{standard}")
    attrs = details.get('attributes', [])
    if attrs:
        # Сначала измерения и ресурсы — к ним обращается запрос; реквизиты табличных частей — последними.
        order = {'Измерение': 0, 'Ресурс': 1}
        attrs = sorted(attrs, key=lambda a: order.get(a['kind'], 3 if a['name'].startswith('ТЧ.') else 2))
        keys = sum(a['kind'] in order for a in attrs)
        limit = max(ATTRIBUTES_BRIEF, min(keys, KEY_ATTRIBUTES_BRIEF))
        shown_attrs = attrs[:limit] if detail == 'brief' else attrs
        lines.append(f"\nРеквизиты ({len(attrs)}):")
        for a in shown_attrs:
            kind_label = f"[{a['kind']}] " if a['kind'] != 'Реквизит' else ''
            type_info = f" : {a['type_desc']}" if a.get('type_desc') else ''
            lines.append(f"  {kind_label}{a['name']}{type_info}")
        if len(shown_attrs) < len(attrs):
            lines.append(f"  ... and {len(attrs) - len(shown_attrs)} more (detail=\"full\" for all)")
    ts = details.get('tabular_sections', {})
    if ts:
        lines.append(f"\nТабличные части ({len(ts)}):")
        for ts_name, ts_attrs in ts.items():
            if detail == 'brief':
                lines.append(f"  {ts_name} ({len(ts_attrs)} реквизитов, detail=\"full\" для состава)")
                continue
            lines.append(f"  {ts_name}:")
            for a in ts_attrs:
                clean = a['name'].replace(f'ТЧ.{ts_name}.', '')
                type_info = f" : {a['type_desc']}" if a.get('type_desc') else ''
                lines.append(f"    {clean}{type_info}")
    forms = details.get('forms', [])
    if forms:
        lines.append(f"\nФормы ({len(forms)}):")
        for f in forms:
            lines.append(f"  {f['name']}")
    content = details.get('subsystem_content') or []
    if content:
        shown = content if detail == 'full' else content[:SUBSYSTEM_CONTENT_BRIEF]
        lines.append(f"\nСостав ({len(content)}):")
        lines.extend(f"  {c}" for c in shown)
        if len(shown) < len(content):
            lines.append(f"  ... and {len(content) - len(shown)} more (detail=\"full\" for all)")
    children = details.get('child_subsystems') or []
    if children:
        lines.append(f"\nДочерние подсистемы ({len(children)}):")
        for c in children:
            syn = f" ({c['synonym']})" if c.get('synonym') else ''
            lines.append(f"  {c['full_name']}{syn}")
    evs = details.get('enum_values', [])
    if evs:
        lines.append(f"\nЗначения ({len(evs)}):")
        for e in evs:
            syn = f" ({e['synonym']})" if e.get('synonym') and e['synonym'] != e['name'] else ''
            lines.append(f"  {e['name']}{syn}")
    return '\n'.join(lines)


# ============================================
# DIAGNOSTICS
# ============================================

_UNRESOLVED_GROUPS = ('module_missing', 'method_missing', 'other')


def _module_short_name(name_cf: str) -> str:
    """Имя объекта из имени модуля: 'общиймодуль.x.модуль' / 'справочник.x.…'
    → 'x'; голое имя общего модуля (индекс до 1.3, из отчёта) — само имя."""
    parts = name_cf.split('.')
    return parts[1] if len(parts) > 1 else parts[0]


def _unresolved_breakdown(conn, top_limit: int = 20, hints_limit: int = 3) -> dict:
    """
    Нерезолвленные вызовы common_module/manager по причинам:
      module_missing — модуля с кодом нет в индексе и имя не совпадает ни с
                       одним объектом индекса (внешняя библиотека, не выгруженная
                       подсистема);
      method_missing — модуль есть, процедуры с таким именем в нём нет;
                       defined_in подсказывает, в каких ДРУГИХ модулях она есть;
      other          — всё остальное, с причиной reason: 'resolvable' (и
                       модуль, и процедура есть — устаревший calls_resolved
                       или баг резолвера), 'name_matches' (имя совпадает с
                       объектом другого вида — вероятно, переменная, которую
                       парсер принял за модуль), 'no_module_name'.

    Модуль ищется тем же ключом, что в Indexer.resolve_calls (по всем
    источникам, без учёта регистра), иначе группы расходились бы с тем, что
    резолвер реально мог найти. «Есть» = есть хотя бы одна процедура: строка
    modules без BSL-кода (только из метаданных) для резолвера всё равно пуста.
    """
    # name_cf модуля -> {name_cf процедуры}; только модули с кодом.
    module_procs: dict[str, set[str]] = {}
    # name_cf процедуры -> [(имя модуля, source_id)] — для подсказок.
    proc_homes: dict[str, list[tuple[str, str]]] = {}
    short_names: set[str] = set()
    for r in conn.execute(
            """SELECT m.name AS mname, m.name_cf AS mcf, m.source_id AS src,
                      p.name AS pname, p.name_cf AS pcf
               FROM procedures p JOIN modules m ON m.id = p.module_id"""):
        mcf = r['mcf'] or r['mname'].casefold()
        pcf = r['pcf'] or r['pname'].casefold()
        module_procs.setdefault(mcf, set()).add(pcf)
        if '.' not in mcf:
            module_procs.setdefault(f'общиймодуль.{mcf}.модуль', set()).add(pcf)
        proc_homes.setdefault(pcf, []).append((r['mname'], r['src'] or ''))
        short_names.add(_module_short_name(mcf))

    groups = {g: {'count': 0, 'items': []} for g in _UNRESOLVED_GROUPS}
    total = 0
    for r in conn.execute("""
            SELECT c.callee_kind AS kind, c.callee_module AS module,
                   c.callee_proc AS name, COUNT(*) AS freq
            FROM calls c
            LEFT JOIN calls_resolved cr ON cr.call_id = c.id
            WHERE cr.call_id IS NULL AND c.callee_kind IN ('common_module', 'manager')
            GROUP BY c.callee_kind, c.callee_module, c.callee_proc"""):
        module_cf = (r['module'] or '').casefold()
        proc_cf = (r['name'] or '').casefold()
        key = f'общиймодуль.{module_cf}.модуль' if r['kind'] == 'common_module' else module_cf
        item = {'kind': r['kind'], 'module': r['module'] or '', 'name': r['name'] or '',
                'freq': r['freq']}
        procs = module_procs.get(key)
        if not module_cf:
            group, item['reason'] = 'other', 'no_module_name'
        elif procs is not None and proc_cf in procs:
            group, item['reason'] = 'other', 'resolvable'
        elif procs is not None:
            group = 'method_missing'
            homes = sorted(set(proc_homes.get(proc_cf, [])))
            item['defined_in'] = [{'module': m, 'source_id': src}
                                  for m, src in homes[:hints_limit]]
        elif _module_short_name(module_cf) in short_names:
            group, item['reason'] = 'other', 'name_matches'
        else:
            group = 'module_missing'
        total += r['freq']
        groups[group]['count'] += r['freq']
        groups[group]['items'].append(item)

    result = {'total': total}
    for g, data in groups.items():
        data['items'].sort(key=lambda i: (-i['freq'], i['module'], i['name']))
        result[g] = {
            'count': data['count'],
            'pct': round(100.0 * data['count'] / total, 1) if total else 0.0,
            'top': data['items'][:top_limit],
        }
    return result


def call_graph_resolution_stats(conn, worst_modules_limit: int = 20,
                                 unresolved_names_limit: int = 20,
                                 min_calls_for_module: int = 5) -> dict:
    """
    Call-graph resolution quality metrics (Этап 7 IMPROVEMENT_PLAN.md):
    what fraction of `calls` edges actually resolved to a procedure in
    `calls_resolved`, broken down overall / by callee_kind / by the
    worst-resolving caller modules — plus the most frequent unresolved
    callee names (candidates for the platform stoplist, or a resolver
    bug) and how many procedures are &Вместо/&Around-style interceptors.
    """
    resolved = conn.execute("SELECT COUNT(DISTINCT call_id) FROM calls_resolved").fetchone()[0]

    by_kind_rows = conn.execute("""
        SELECT CASE c.callee_kind WHEN 'manager_object' THEN 'manager' ELSE c.callee_kind END AS kind,
               COUNT(*) as total,
               COUNT(cr.call_id) as resolved
        FROM calls c
        LEFT JOIN calls_resolved cr ON cr.call_id = c.id
        WHERE c.callee_kind != 'manager_object' OR cr.call_id IS NOT NULL
        GROUP BY kind
        ORDER BY total DESC
    """).fetchall()
    total = sum(r['total'] for r in by_kind_rows)
    by_kind = {}
    for r in by_kind_rows:
        t, res = r['total'], r['resolved']
        by_kind[r['kind'] or '(unknown)'] = {
            'total': t, 'resolved': res,
            'pct': round(100.0 * res / t, 1) if t else 0.0,
        }

    worst_rows = conn.execute("""
        SELECT m.name as module_name, m.source_id,
               COUNT(*) as total, COUNT(cr.call_id) as resolved
        FROM calls c
        JOIN procedures p ON p.id = c.caller_id
        JOIN modules m ON m.id = p.module_id
        LEFT JOIN calls_resolved cr ON cr.call_id = c.id
        WHERE c.callee_kind != 'manager_object' OR cr.call_id IS NOT NULL
        GROUP BY m.id
        HAVING total >= ?
        ORDER BY (CAST(resolved AS REAL) / total) ASC, total DESC
        LIMIT ?
    """, (min_calls_for_module, worst_modules_limit)).fetchall()
    worst_modules = [
        {
            'module': r['module_name'], 'source_id': r['source_id'],
            'total': r['total'], 'resolved': r['resolved'],
            'pct': round(100.0 * r['resolved'] / r['total'], 1) if r['total'] else 0.0,
        }
        for r in worst_rows
    ]

    unresolved_rows = conn.execute("""
        SELECT c.callee_module as module, c.callee_proc as name, COUNT(*) as freq
        FROM calls c
        LEFT JOIN calls_resolved cr ON cr.call_id = c.id
        WHERE cr.call_id IS NULL AND c.callee_kind != 'manager_object'
        GROUP BY c.callee_module, c.callee_proc
        ORDER BY freq DESC
        LIMIT ?
    """, (unresolved_names_limit,)).fetchall()
    top_unresolved = [
        {'module': r['module'], 'name': r['name'], 'freq': r['freq']}
        for r in unresolved_rows
    ]

    override_count = conn.execute(
        "SELECT COUNT(DISTINCT caller_id) FROM calls WHERE callee_kind = 'override'"
    ).fetchone()[0]

    return {
        'total_calls': total,
        'resolved_calls': resolved,
        'resolved_pct': round(100.0 * resolved / total, 1) if total else 0.0,
        'resolved_by_kind': by_kind,
        'worst_modules': worst_modules,
        'top_unresolved': top_unresolved,
        'override_procedures_count': override_count,
        'unresolved_breakdown': _unresolved_breakdown(conn, unresolved_names_limit),
    }


def diagnose_index(project_manager, project_id: str) -> dict:
    """
    Compare the indexed snapshot of BSL modules with parsed procedures.
    Finds procedures present in source but missing from index.
    Uses a greedy regex (more permissive than the parser) to detect mismatches.

    Also includes call-graph resolution metrics (Этап 7) — see
    call_graph_resolution_stats().
    """
    import re

    pm = project_manager
    project = pm.get_project(project_id)
    db = pm.get_db(project_id)
    conn = db.read_conn()  # read-only (Этап 4/D7)

    # Greedy regex: catches more than the parser (no $ anchor, allows ; and whitespace).
    # «Асинх Процедура» / «Async Function» — тоже объявление.
    RE_GREEDY = re.compile(
        r'^\s*(?:(?:Асинх|Async)\s+)?(Процедура|Функция|Procedure|Function)\s+'
        r'([А-Яа-яA-Za-z0-9_]+)\s*\(',
        re.IGNORECASE | re.MULTILINE
    )

    # 1. Scan all BSL files with greedy regex
    file_procs = {}  # {(module_full_name, proc_name): info}
    for mod in conn.execute("SELECT id, name, file_path FROM modules WHERE file_path != ''"):
        content = db.read_module_text(mod['id'])
        if content is None:
            continue
        for i, line in enumerate(content.split('\n'), 1):
            m = RE_GREEDY.match(line)
            if m:
                proc_name = m.group(2)
                file_procs[mod['name'], proc_name] = {
                    'name': proc_name,
                    'module': mod['name'],
                    'file': mod['file_path'],
                    'line': i,
                    'signature': line.strip()[:150],
                }

    # 2. Get all indexed procedures
    indexed = {}
    rows = conn.execute("""
        SELECT p.name, m.name as module_name
        FROM procedures p JOIN modules m ON m.id = p.module_id
    """).fetchall()
    for r in rows:
        key = (r['module_name'], r['name'])
        indexed[key] = {'name': r['name'], 'module': r['module_name']}

    # 3. Build normalized lookup for fuzzy module matching
    # DB may store "ОбщиеНаСервере" while walker gives "ОбщийМодуль.ОбщиеНаСервере.Модуль"
    indexed_by_proc = {}  # proc_name → set of module name fragments
    for (mod, proc), info in indexed.items():
        indexed_by_proc.setdefault(proc, set()).add(mod)

    file_by_proc = {}
    for (mod, proc), info in file_procs.items():
        file_by_proc.setdefault(proc, set()).add(mod)

    def modules_match(file_mod: str, db_mods: set) -> bool:
        """Check if file module matches any DB module (fuzzy)."""
        for db_mod in db_mods:
            if db_mod == file_mod:
                return True
            # "ОбщиеНаСервере" matches "ОбщийМодуль.ОбщиеНаСервере.Модуль"
            if db_mod in file_mod or file_mod in db_mod:
                return True
        return False

    # 4. Compare
    missing = []
    for (file_mod, proc_name), info in sorted(file_procs.items()):
        if proc_name in indexed_by_proc and modules_match(file_mod, indexed_by_proc[proc_name]):
            continue
        missing.append(info)

    extra = []
    for (db_mod, proc_name), info in sorted(indexed.items()):
        if proc_name in file_by_proc and modules_match(db_mod, {m for m in file_by_proc[proc_name]}):
            continue
        extra.append(info)

    return {
        'total_in_files': len(file_procs),
        'total_indexed': len(indexed),
        'missing_count': len(missing),
        'missing': missing,
        'extra_count': len(extra),
        'extra': extra,
        'graph': call_graph_resolution_stats(conn),
        'parser': _parser_state_report(db, conn, project),
    }


def _parser_state_report(db, conn, project) -> dict:
    """Каким отпечатком парсера разобран каждый источник — чтобы было видно,
    что после правки парсера индекс ещё не переразобран (или уже был)."""
    from .parser_fingerprint import parser_fingerprint
    current = parser_fingerprint()
    states = db.get_parser_states(conn)
    sources = {}
    for s in project.sources:
        st = states.get(s.id) or {}
        sources[s.id] = {
            'fingerprint': st.get('fingerprint', ''),
            'up_to_date': bool(current) and st.get('fingerprint') == current,
            'updated_at': st.get('updated_at', ''),
            'last_full_reparse_at': st.get('last_full_reparse_at', ''),
            'last_full_reparse_reason': st.get('last_full_reparse_reason', ''),
        }
    return {'current': current, 'sources': sources}
