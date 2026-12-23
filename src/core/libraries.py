"""
Встроенные библиотеки 1С в индексе: стандартные подсистемы, интернет-поддержка и
другие, встроенные в конфигурацию.

Источник истины — код базы, а не имена объектов. Каждая библиотека (и
основная конфигурация) регистрирует себя процедурой общего модуля
ОбновлениеИнформационнойБазы<Суффикс>:

    Процедура ПриДобавленииПодсистемы(Описание) Экспорт
        Описание.Имя    = "СтандартныеПодсистемы";
        Описание.Версия = "3.1.10.100";
        ...

Отсюда — имя и версия. Состав библиотеки — рекурсивный состав её корневой
подсистемы (subsystem_content): подсистема верхнего уровня с тем же именем,
что у библиотеки, а если такой нет — единственная подсистема верхнего
уровня, в составе дерева которой лежит модуль регистрации.

Основная конфигурация отличается от библиотеки так (любой признак):
  - имя или версия присвоены из метаданных (Метаданные.Имя / .Версия);
  - имя совпадает с именем конфигурации (Configuration.xml);
  - версия совпадает с версией конфигурации — по правилам стандартных подсистем версия
    основной конфигурации в ПриДобавленииПодсистемы равна Метаданные.Версия,
    иначе обновление не завершится.

Модули *Переопределяемый в составе библиотеки — «точка переопределения»
(role='override'): по смыслу это прикладной код, фильтр library=none их
оставляет. Объекты вне состава подсистем библиотеке не приписываются —
по префиксам имён ничего не угадывается.

Таблицы libraries и object_library пересчитываются целиком после каждой
переиндексации (refresh_libraries) — это несколько запросов, без разбора
выгрузки.
"""

from __future__ import annotations

import logging
import re
import zlib
from dataclasses import dataclass, field

logger = logging.getLogger('ariadna')

# Процедура регистрации подсистемы (RU / EN варианты встроенного языка).
REGISTRATION_PROCEDURES = ('придобавленииподсистемы', 'onaddsubsystem')
# Префикс имени модуля регистрации; остаток — краткое имя библиотеки.
UPDATE_MODULE_PREFIXES = ('обновлениеинформационнойбазы', 'infobaseupdate')
# Модули-точки переопределения.
OVERRIDE_MARKERS = ('переопределяем', 'overridable')

ROLE_LIBRARY = 'library'
ROLE_OVERRIDE = 'override'
KIND_LIBRARY = 'library'
KIND_CONFIGURATION = 'configuration'
# Значение фильтра library: без кода библиотек (точки переопределения остаются).
FILTER_NONE = ('none', 'нет')

_NAME_PROPS = ('имя', 'name')
_VERSION_PROPS = ('версия', 'version')
_META_NAME = ('метаданные.имя', 'metadata.name')
_META_VERSION = ('метаданные.версия', 'metadata.version')
_ASSIGN = re.compile(r'^\s*([\w]+)\s*\.\s*(\w+)\s*=\s*(.+?)\s*$', re.S)
_STRING = re.compile(r'^"((?:[^"]|"")*)"$')


@dataclass
class Registration:
    """Что присвоено в ПриДобавленииПодсистемы."""
    name: str = ''
    version: str = ''
    name_from_metadata: bool = False
    version_from_metadata: bool = False


@dataclass
class LibraryFilter:
    """Разобранный параметр library: mode 'in' (имена библиотек) или 'none'."""
    mode: str
    names_cf: list[str] = field(default_factory=list)

    def condition(self, object_expr: str) -> tuple[str, list]:
        """SQL-условие на объект метаданных (object_expr — выражение с его id,
        например m.id или m.object_id) и параметры к нему."""
        if self.mode == 'none':
            return (f"NOT EXISTS (SELECT 1 FROM object_library ol_f WHERE ol_f.object_id = {object_expr} "
                    f"AND ol_f.role = '{ROLE_LIBRARY}')", [])
        marks = ','.join('?' * len(self.names_cf))
        return (f"EXISTS (SELECT 1 FROM object_library ol_f WHERE ol_f.object_id = {object_expr} "
                f"AND ol_f.library_cf IN ({marks}))", list(self.names_cf))


def _strip_comment(line: str) -> str:
    """Строка без комментария `//` (вне строковых литералов)."""
    in_string = False
    i = 0
    while i < len(line):
        ch = line[i]
        if ch == '"':
            in_string = not in_string
        elif not in_string and line.startswith('//', i):
            return line[:i]
        i += 1
    return line


def _param_name(params: str) -> str:
    """Имя первого параметра процедуры: «Знач Описание = Неопределено» → Описание."""
    first = (params or '').split(',')[0].split('=')[0].split()
    if first and first[0].casefold() in ('знач', 'val'):
        first = first[1:]
    return first[0] if first else 'Описание'


def parse_registration(body: str, param: str = 'Описание') -> Registration | None:
    """Имя и версия из тела ПриДобавленииПодсистемы; None — имя не присвоено.
    Берётся первое присваивание каждого свойства."""
    text = '\n'.join(_strip_comment(line) for line in body.splitlines())
    param_cf = param.casefold()
    reg = Registration()
    seen_name = seen_version = False
    for statement in text.split(';'):
        m = _ASSIGN.match(statement.strip().splitlines()[-1] if statement.strip() else '')
        if not m or m.group(1).casefold() != param_cf:
            continue
        prop, value = m.group(2).casefold(), ' '.join(m.group(3).split())
        literal = _STRING.match(value)
        # Учитывается только распознанное значение: «Если Описание.Имя = "X" Тогда»
        # или выражение не делают свойство «уже присвоенным».
        if prop in _NAME_PROPS and not seen_name:
            if literal:
                reg.name, seen_name = literal.group(1).replace('""', '"').strip(), True
            elif value.casefold() in _META_NAME:
                reg.name_from_metadata = seen_name = True
        elif prop in _VERSION_PROPS and not seen_version:
            if literal:
                reg.version, seen_version = literal.group(1).replace('""', '"').strip(), True
            elif value.casefold() in _META_VERSION:
                reg.version_from_metadata = seen_version = True
    if not reg.name and not reg.name_from_metadata:
        return None
    return reg


def _short_module_name(module_name: str) -> str:
    """«ОбщийМодуль.X.Модуль» → «X»."""
    parts = module_name.split('.')
    return parts[1] if len(parts) >= 3 else module_name


def _short_library_name(module_short: str) -> str:
    cf = module_short.casefold()
    for prefix in UPDATE_MODULE_PREFIXES:
        if cf.startswith(prefix) and len(cf) > len(prefix):
            return module_short[len(prefix):]
    return ''


def _top_level(full_name: str) -> str:
    """«Подсистема.А.Подсистемы.Б» → «Подсистема.А»."""
    return '.'.join(full_name.split('.')[:2])


def _content_cf(content_name: str) -> str:
    """Элемент состава подсистемы → full_name_cf объекта (вид — по-русски,
    как в metadata_objects.full_name)."""
    from .xml_metadata import _KIND_RU
    head, dot, tail = content_name.partition('.')
    return (_KIND_RU.get(head, head) + dot + tail).casefold()


def _is_override(kind: str, name: str) -> bool:
    if kind != 'ОбщийМодуль':
        return False
    cf = name.casefold()
    return any(marker in cf for marker in OVERRIDE_MARKERS)


def _registrations(conn, source_id: str) -> list[tuple[str, int | None, Registration]]:
    """(имя модуля, object_id модуля, регистрация) по общим модулям источника."""
    marks = ','.join('?' * len(REGISTRATION_PROCEDURES))
    rows = conn.execute(
        f"""SELECT m.id, m.name, m.object_id, p.start_line, p.end_line, p.params
            FROM procedures p JOIN modules m ON m.id = p.module_id
            WHERE m.source_id = ? AND m.name_cf LIKE 'общиймодуль.%' AND p.name_cf IN ({marks})
            ORDER BY m.name""", [source_id, *REGISTRATION_PROCEDURES]).fetchall()
    found = []
    for r in rows:
        blob = conn.execute("SELECT content FROM module_text WHERE module_id = ?", (r[0],)).fetchone()
        if blob is None:
            continue
        lines = zlib.decompress(blob[0]).decode('utf-8').split('\n')
        body = '\n'.join(lines[max(0, r[3] - 1):r[4]])
        reg = parse_registration(body, _param_name(r[5]))
        if reg is not None:
            found.append((r[1], r[2], reg))
    return found


def refresh_libraries(conn) -> dict[str, list[dict]]:
    """Пересчитать libraries и object_library по всем источникам индекса.
    Возвращает {source_id: [библиотеки]} — для лога. Коммит — за вызывающим."""
    conn.execute("DELETE FROM object_library")
    conn.execute("DELETE FROM libraries")
    result: dict[str, list[dict]] = {}
    sources = conn.execute("SELECT id, config_name, config_version FROM sources").fetchall()
    for source_id, config_name, config_version in sources:
        result[source_id] = _refresh_source(conn, source_id, config_name or '', config_version or '')
    return result


def _refresh_source(conn, source_id: str, config_name: str, config_version: str) -> list[dict]:
    regs = _registrations(conn, source_id)
    if not regs:
        return []
    objects: dict[str, tuple[int, str, str]] = {}
    subsystems: dict[int, str] = {}
    for oid, full_name, kind, name in conn.execute(
            "SELECT id, full_name, kind, name FROM metadata_objects WHERE source_id = ?", (source_id,)):
        objects[full_name.casefold()] = (oid, kind, name)
        if kind == 'Подсистема':
            subsystems[oid] = full_name
    content: dict[int, list[str]] = {}
    for sub_id, item in conn.execute(
            """SELECT c.subsystem_id, c.content_name FROM subsystem_content c
               JOIN metadata_objects o ON o.id = c.subsystem_id WHERE o.source_id = ?""", (source_id,)):
        content.setdefault(sub_id, []).append(_content_cf(item))
    top_level = {full.split('.', 1)[1].casefold(): full for full in subsystems.values()
                 if full.count('.') == 1}

    libraries: list[dict] = []
    seen: set[str] = set()
    for module_name, module_object_id, reg in regs:
        module_short = _short_module_name(module_name)
        name = reg.name or config_name
        version = reg.version or (config_version if reg.version_from_metadata else '')
        name_cf = name.casefold()
        if not name or name_cf in seen:
            if name:
                logger.warning('Источник %s: подсистема «%s» зарегистрирована повторно (%s) — '
                               'учтена первая регистрация', source_id, name, module_name)
            continue
        seen.add(name_cf)
        is_config = (reg.name_from_metadata or reg.version_from_metadata
                     or (config_name and name_cf == config_name.casefold())
                     or (bool(version) and version == config_version))
        lib = {'source_id': source_id, 'name': name, 'name_cf': name_cf,
               'short_name': _short_library_name(module_short), 'version': version,
               'kind': KIND_CONFIGURATION if is_config else KIND_LIBRARY,
               'subsystem': '', 'module_name': module_name, 'members': 0, 'overrides': 0}
        if not is_config:
            root = top_level.get(name_cf)
            if root is None:
                # Корневая подсистема названа иначе, чем библиотека: та
                # подсистема верхнего уровня, в чьём дереве лежит модуль регистрации.
                module_cf = f'общиймодуль.{module_short}'.casefold()
                roots = {_top_level(subsystems[sid]) for sid, items in content.items()
                         if sid in subsystems and module_cf in items}
                root = roots.pop() if len(roots) == 1 else None
            if root:
                lib['subsystem'] = root
                _store_members(conn, lib, root, subsystems, content, objects, module_object_id)
            elif module_object_id is not None:
                # Без корневой подсистемы известен хотя бы модуль регистрации.
                conn.execute("INSERT OR IGNORE INTO object_library (object_id, library_cf, role) "
                             "VALUES (?, ?, ?)", (module_object_id, name_cf, ROLE_LIBRARY))
                lib['members'] = 1
        conn.execute(
            """INSERT INTO libraries (source_id, name, name_cf, short_name, version, kind,
                                      subsystem, module_name)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (source_id, name, name_cf, lib['short_name'], version, lib['kind'],
             lib['subsystem'], module_name))
        libraries.append(lib)
    return libraries


def _store_members(conn, lib: dict, root: str, subsystems: dict[int, str],
                   content: dict[int, list[str]], objects: dict[str, tuple[int, str, str]],
                   module_object_id: int | None) -> None:
    root_cf = root.casefold()
    tree = [sid for sid, full in subsystems.items()
            if full.casefold() == root_cf or full.casefold().startswith(root_cf + '.')]
    members: dict[int, str] = {sid: ROLE_LIBRARY for sid in tree}
    for sid in tree:
        for item_cf in content.get(sid, ()):
            hit = objects.get(item_cf)
            if hit is None:
                continue
            oid, kind, name = hit
            members[oid] = ROLE_OVERRIDE if _is_override(kind, name) else ROLE_LIBRARY
    if module_object_id is not None:
        members.setdefault(module_object_id, ROLE_LIBRARY)
    conn.executemany(
        "INSERT OR REPLACE INTO object_library (object_id, library_cf, role) VALUES (?, ?, ?)",
        [(oid, lib['name_cf'], role) for oid, role in members.items()])
    lib['members'] = len(members)
    lib['overrides'] = sum(1 for role in members.values() if role == ROLE_OVERRIDE)


# ============================================
# ЧТЕНИЕ
# ============================================

def list_libraries(conn, source_id: str | None = None) -> list[dict]:
    """Библиотеки и конфигурации, зарегистрированные в источниках, с числом
    объектов в составе. Сначала основная конфигурация, затем библиотеки по имени."""
    where, params = ('WHERE l.source_id = ?', [source_id]) if source_id else ('', [])
    try:
        rows = conn.execute(
            f"""SELECT l.*, (SELECT COUNT(*) FROM object_library ol
                             JOIN metadata_objects o ON o.id = ol.object_id
                             WHERE ol.library_cf = l.name_cf AND o.source_id = l.source_id) AS members,
                            (SELECT COUNT(*) FROM object_library ol
                             JOIN metadata_objects o ON o.id = ol.object_id
                             WHERE ol.library_cf = l.name_cf AND o.source_id = l.source_id
                               AND ol.role = '{ROLE_OVERRIDE}') AS overrides
                FROM libraries l {where}
                ORDER BY l.source_id, l.kind = '{KIND_LIBRARY}', l.name""", params).fetchall()
    except Exception:
        # Индекс, созданный до появления таблиц, — без библиотек.
        return []
    return [dict(r) for r in rows]


def label(lib: dict) -> str:
    """Короткое обозначение библиотеки в выдаче: суффикс модуля регистрации
    (суффикс после ОбновлениеИнформационнойБазы), иначе имя."""
    return lib.get('short_name') or lib['name']


def format_library(lib: dict) -> str:
    """«СП = СтандартныеПодсистемы 3.1.10.100 (подсистема X, объектов N, переопределяемых M)»."""
    head = lib['name'] + (f" {lib['version']}" if lib.get('version') else '')
    if lib.get('short_name'):
        head = f"{lib['short_name']} = {head}"
    if lib['kind'] == KIND_CONFIGURATION:
        return f"{head} (основная конфигурация)"
    details = []
    if lib.get('subsystem'):
        details.append(f"подсистема {lib['subsystem']}")
    else:
        details.append('корневая подсистема не найдена')
    details.append(f"объектов {lib.get('members', 0)}")
    if lib.get('overrides'):
        details.append(f"переопределяемых {lib['overrides']}")
    return f"{head} ({', '.join(details)})"


def resolve_filter(conn, value: str | None) -> tuple[LibraryFilter | None, str | None]:
    """Параметр library → (фильтр, текст ошибки). Пусто — без фильтра.
    Принимает имя библиотеки (СтандартныеПодсистемы), краткое имя (суффикс
    модуля регистрации) или имя корневой подсистемы; none — без кода библиотек."""
    value = (value or '').strip()
    if not value:
        return None, None
    value_cf = value.casefold()
    if value_cf in FILTER_NONE:
        return LibraryFilter('none'), None
    libs = [l for l in list_libraries(conn) if l['kind'] == KIND_LIBRARY]
    names = sorted({l['name_cf'] for l in libs
                    if value_cf in (l['name_cf'], (l['short_name'] or '').casefold(),
                                    l['subsystem'].split('.', 1)[-1].casefold() if l['subsystem'] else '')})
    if names:
        return LibraryFilter('in', names), None
    if not libs:
        return None, (f"Error: в индексе проекта нет встроенных библиотек (library={value}). "
                      f"Их список — в get_index_status; если его там нет, переиндексируйте проект.")
    known = ', '.join(sorted({label(l) + (f" ({l['name']})" if l.get('short_name') else '') for l in libs}))
    return None, (f"Error: библиотека «{value}» не найдена. Известные: {known}; "
                  f"library=none — без кода библиотек.")


def object_libraries(conn, keys: list[tuple[str, str]], by: str) -> dict[tuple[str, str], tuple[str, str]]:
    """{(имя, source_id): (обозначения библиотек через запятую, роль)} для
    объектов (by='object', имя — full_name) или модулей (by='module', имя —
    modules.name). Роль — 'override', если объект — точка переопределения."""
    if not keys:
        return {}
    try:
        if not conn.execute("SELECT EXISTS(SELECT 1 FROM object_library)").fetchone()[0]:
            return {}
    except Exception:
        return {}
    labels = {(r[0], r[1]): r[2] or r[3] for r in conn.execute(
        "SELECT source_id, name_cf, short_name, name FROM libraries")}
    names = sorted({k[0] for k in keys})
    found: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for i in range(0, len(names), 400):
        chunk = names[i:i + 400]
        marks = ','.join('?' * len(chunk))
        if by == 'module':
            sql = f"""SELECT m.name, m.source_id, ol.library_cf, ol.role
                      FROM modules m JOIN object_library ol ON ol.object_id = m.object_id
                      WHERE m.name IN ({marks})"""
        else:
            sql = f"""SELECT o.full_name, o.source_id, ol.library_cf, ol.role
                      FROM metadata_objects o JOIN object_library ol ON ol.object_id = o.id
                      WHERE o.full_name IN ({marks})"""
        for name, source_id, library_cf, role in conn.execute(sql, chunk):
            found.setdefault((name, source_id), []).append(
                (labels.get((source_id, library_cf), library_cf), role))
    return {key: (', '.join(sorted({lbl for lbl, _ in libs})),
                  ROLE_OVERRIDE if any(role == ROLE_OVERRIDE for _, role in libs) else ROLE_LIBRARY)
            for key, libs in found.items()}


def suffix(row: dict) -> str:
    """Пометка библиотеки в строке текстовой выдачи: «  lib:СП» или
    «  lib:СП (переопределяемый)»."""
    lib = row.get('library')
    if not lib:
        return ''
    return f"  lib:{lib}" + (' (переопределяемый)' if row.get('library_role') == ROLE_OVERRIDE else '')
