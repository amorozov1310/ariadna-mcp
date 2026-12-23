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

Имя и версия вычисляются без выполнения кода (_evaluate): строковый литерал;
локальная переменная, которой выше присвоен литерал; вызов функции общего
модуля или того же модуля, все «Возврат» которой дают один литерал (один
уровень, внутри функции — литерал или переменная); у имени — ещё ведущий
литерал конкатенации («"X" + ?(…)»). Невычисленная версия остаётся пустой,
выражение сохраняется (version_expr) и показывается в статусе.

Основная конфигурация — только регистрация, одно из имён которой совпадает
с именем конфигурации (Configuration.xml), или берущая Метаданные.Имя /
Метаданные.Версия. Остальные — библиотеки, в том числе с версией, равной
версии конфигурации (встроенные библиотеки самой линейки).

Корневая подсистема библиотеки (root_source — как найдена):
  - 'name' — подсистема любого уровня, чьё имя по основам слов совпадает с
    именем библиотеки («БиблиотекаРаспознаванияДокументов» ↔
    «РаспознаваниеДокументов»; служебные слова «Библиотека», «Интеграции»,
    «Подсистемы» не учитываются), в дереве которой лежит модуль регистрации;
    из нескольких — самая верхняя;
  - 'module' — подсистема, в составе которой лежит модуль регистрации.
    Подсистемы-сборники (в составе модули регистрации нескольких библиотек)
    пропускаются; от служебной подсистемы (БазоваяФункциональность…,
    ВнешнийИнтерфейс, Служебные…) поднимаемся к родителю, пока в его дереве
    нет модулей регистрации других библиотек.
Корни двух библиотек совпали — у обеих пометка «состав общий с …».
Состав — рекурсивный состав корня без поддеревьев, которые сами — корни
других библиотек (ВетИС внутри ГосИС принадлежит своей библиотеке).

Модули *Переопределяемый в составе библиотеки — «точка переопределения»
(role='override'): по смыслу это прикладной код, фильтр library=none их
оставляет. Объекты вне состава подсистем библиотеке не приписываются —
по префиксам имён ничего не угадывается.

Таблицы libraries и object_library пересчитываются целиком после каждой
переиндексации (refresh_libraries) — несколько запросов, без разбора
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
# Окончания имени модуля регистрации, не входящие в краткое имя.
UPDATE_MODULE_SUFFIXES = ('служебный', 'internal')
# Модули-точки переопределения.
OVERRIDE_MARKERS = ('переопределяем', 'overridable')
# Служебные подсистемы внутри корня библиотеки: от них поднимаемся к родителю.
SERVICE_SUBSYSTEMS = ('базоваяфункциональность', 'внешнийинтерфейс', 'служебн', 'core', 'internal')
# Слова имени, не различающие библиотеки (при сравнении с именем подсистемы).
NAME_NOISE = {'библиотека', 'библиотеки', 'интеграции', 'интеграция', 'с', '1', '1с', 'подсистемы',
              'library', 'integration', 'subsystems'}
STEM = 6

ROLE_LIBRARY = 'library'
ROLE_OVERRIDE = 'override'
# Объект библиотеки самой линейки (версия = версии конфигурации): помечается,
# но фильтр library=none его не скрывает.
ROLE_OWN = 'own'
KIND_LIBRARY = 'library'
KIND_CONFIGURATION = 'configuration'
# Значение фильтра library: без кода библиотек (точки переопределения остаются).
FILTER_NONE = ('none', 'нет')

_NAME_PROPS = ('имя', 'name')
_VERSION_PROPS = ('версия', 'version')
_META_NAME = ('метаданные.имя', 'metadata.name')
_META_VERSION = ('метаданные.версия', 'metadata.version')
_ASSIGN = re.compile(r'(?:^|\n)\s*([\w]+(?:\s*\.\s*\w+)?)\s*=\s*([^\n=][\s\S]*)$')
_STRING = re.compile(r'^"((?:[^"]|"")*)"$')
_LEADING_STRING = re.compile(r'^"((?:[^"]|"")*)"\s*\+')
_CALL = re.compile(r'^(?:(\w+)\s*\.\s*)?(\w+)\s*\(([^()]*)\)$')
_IDENT = re.compile(r'^\w+$')
_RETURN = re.compile(r'(?:^|\n)\s*(?:возврат|return)\s+([\s\S]+)$', re.I)
_WORDS = re.compile(r'[A-ZА-ЯЁ]?[a-zа-яё]+|[A-ZА-ЯЁ]+(?![a-zа-яё])|\d+')


@dataclass
class Registration:
    """Что присвоено в ПриДобавленииПодсистемы: выражения имени и версии (все
    присваивания по порядку) и присваивания процедуры — для переменных."""
    names: list[str] = field(default_factory=list)
    versions: list[str] = field(default_factory=list)
    assigns: list[tuple[str, str]] = field(default_factory=list)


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


# ============================================
# РАЗБОР И ВЫЧИСЛЕНИЕ БЕЗ ВЫПОЛНЕНИЯ КОДА
# ============================================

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


def _statements(body: str) -> list[str]:
    """Операторы тела (без комментариев), разделённые «;» вне строк."""
    text = '\n'.join(_strip_comment(line) for line in body.splitlines())
    out, cur, in_string = [], [], False
    for ch in text:
        if ch == '"':
            in_string = not in_string
        if ch == ';' and not in_string:
            out.append(''.join(cur))
            cur = []
        else:
            cur.append(ch)
    out.append(''.join(cur))
    return out


def _assignments(body: str) -> list[tuple[str, str]]:
    """(цель, выражение) присваиваний по порядку; цель — «Описание.Имя» или
    «Переменная» без пробелов. Присваивание ищется с начала строки внутри
    оператора: «Если … Тогда\\n Описание.Имя = "X"» тоже даёт присваивание."""
    found = []
    for statement in _statements(body):
        m = _ASSIGN.search(statement)
        if m:
            target = re.sub(r'\s+', '', m.group(1))
            if target.casefold() in ('если', 'if', 'иначеесли', 'elsif'):
                continue
            found.append((target, ' '.join(m.group(2).split())))
    return found


def _returns(body: str) -> list[str]:
    """Выражения всех «Возврат …» тела."""
    found = []
    for statement in _statements(body):
        m = _RETURN.search(statement)
        if m:
            found.append(' '.join(m.group(1).split()))
    return found


def _param_name(params: str) -> str:
    """Имя первого параметра процедуры: «Знач Описание = Неопределено» → Описание."""
    first = (params or '').split(',')[0].split('=')[0].split()
    if first and first[0].casefold() in ('знач', 'val'):
        first = first[1:]
    return first[0] if first else 'Описание'


def parse_registration(body: str, param: str = 'Описание') -> Registration | None:
    """Выражения имени и версии из тела ПриДобавленииПодсистемы; None — имя
    не присваивается."""
    param_cf = param.casefold()
    reg = Registration(assigns=_assignments(body))
    for target, value in reg.assigns:
        obj, _, prop = target.casefold().partition('.')
        if obj != param_cf:
            continue
        if prop in _NAME_PROPS:
            reg.names.append(value)
        elif prop in _VERSION_PROPS:
            reg.versions.append(value)
    return reg if reg.names else None


def _literal(value: str) -> str:
    return value.replace('""', '"').strip()


def _evaluate(expr: str, assigns: list[tuple[str, str]], resolve_call=None,
              allow_prefix: bool = False) -> tuple[str | None, str]:
    """Значение выражения без выполнения кода → (значение | None, как получено):
    'literal', 'variable', 'call', 'prefix', 'metadata' (значение None — берёт
    вызывающий из Configuration.xml) или 'expr' (не вычислено).
    resolve_call(модуль | None, функция) → [(выражение Возврат, присваивания функции)]
    или None; внутри функции вызовы не раскрываются (один уровень)."""
    e = ' '.join(expr.split())
    lit = _STRING.match(e)
    if lit:
        return _literal(lit.group(1)), 'literal'
    if e.casefold().replace(' ', '') in _META_NAME + _META_VERSION:
        return None, 'metadata'
    if _IDENT.match(e):
        for target, value in reversed(assigns):
            if target.casefold() == e.casefold():
                lit = _STRING.match(value)
                return (_literal(lit.group(1)), 'variable') if lit else (None, 'expr')
        return None, 'expr'
    call = _CALL.match(e)
    if call and resolve_call is not None:
        bodies = resolve_call(call.group(1), call.group(2))
        if bodies:
            values = {_evaluate(ret, fn_assigns)[0] for ret, fn_assigns in bodies}
            if len(values) == 1 and None not in values:
                return values.pop(), 'call'
        return None, 'expr'
    if allow_prefix:
        lead = _LEADING_STRING.match(e)
        if lead:
            return _literal(lead.group(1)), 'prefix'
    return None, 'expr'


def _short_module_name(module_name: str) -> str:
    """«ОбщийМодуль.X.Модуль» → «X»."""
    parts = module_name.split('.')
    return parts[1] if len(parts) >= 3 else module_name


def _short_library_name(module_short: str) -> str:
    cf = module_short.casefold()
    for prefix in UPDATE_MODULE_PREFIXES:
        if cf.startswith(prefix) and len(cf) > len(prefix):
            short = module_short[len(prefix):]
            for tail in UPDATE_MODULE_SUFFIXES:
                if short.casefold().endswith(tail) and len(short) > len(tail):
                    short = short[:-len(tail)]
            return short
    return ''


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


def _stems(name: str) -> frozenset[str]:
    """Основы слов имени (CamelCase) без служебных: для сравнения имени
    библиотеки с именем подсистемы."""
    words = [w.casefold() for w in _WORDS.findall(name)]
    return frozenset(w[:STEM] for w in words if w not in NAME_NOISE)


def _module_text(conn, module_id: int) -> list[str] | None:
    blob = conn.execute("SELECT content FROM module_text WHERE module_id = ?", (module_id,)).fetchone()
    return zlib.decompress(blob[0]).decode('utf-8').split('\n') if blob else None


def _procedure_body(conn, source_id: str, module_name_cf: str, procedure_cf: str) -> str | None:
    row = conn.execute(
        """SELECT m.id, p.start_line, p.end_line FROM procedures p JOIN modules m ON m.id = p.module_id
           WHERE m.source_id = ? AND m.name_cf = ? AND p.name_cf = ?""",
        (source_id, module_name_cf, procedure_cf)).fetchone()
    if row is None:
        return None
    lines = _module_text(conn, row[0])
    return '\n'.join(lines[max(0, row[1] - 1):row[2]]) if lines else None


@dataclass
class _Found:
    """Регистрация в общем модуле источника."""
    module_name: str
    module_object_id: int | None
    reg: Registration
    resolve_call: object


def _registrations(conn, source_id: str) -> list[_Found]:
    marks = ','.join('?' * len(REGISTRATION_PROCEDURES))
    rows = conn.execute(
        f"""SELECT m.id, m.name, m.object_id, p.start_line, p.end_line, p.params
            FROM procedures p JOIN modules m ON m.id = p.module_id
            WHERE m.source_id = ? AND m.name_cf LIKE 'общиймодуль.%' AND p.name_cf IN ({marks})
            ORDER BY m.name""", [source_id, *REGISTRATION_PROCEDURES]).fetchall()
    found = []
    for module_id, module_name, object_id, start, end, params in rows:
        lines = _module_text(conn, module_id)
        if lines is None:
            continue
        reg = parse_registration('\n'.join(lines[max(0, start - 1):end]), _param_name(params))
        if reg is None:
            continue

        def resolve_call(module, function, _own=module_name.casefold()):
            target = f'общиймодуль.{module}.модуль'.casefold() if module else _own
            body = _procedure_body(conn, source_id, target, function.casefold())
            if body is None:
                return None
            fn_assigns = _assignments(body)
            return [(ret, fn_assigns) for ret in _returns(body)]
        found.append(_Found(module_name, object_id, reg, resolve_call))
    return found


# ============================================
# ПЕРЕСЧЁТ
# ============================================

def refresh_libraries(conn) -> dict[str, list[dict]]:
    """Пересчитать libraries и object_library по всем источникам индекса.
    Возвращает {source_id: [библиотеки]} — для лога. Коммит — за вызывающим."""
    _ensure_tables(conn)
    conn.execute("DELETE FROM object_library")
    conn.execute("DELETE FROM libraries")
    result: dict[str, list[dict]] = {}
    sources = conn.execute("SELECT id, config_name, config_version FROM sources").fetchall()
    for source_id, config_name, config_version in sources:
        result[source_id] = _refresh_source(conn, source_id, config_name or '', config_version or '')
    return result


def _ensure_tables(conn) -> None:
    """Таблицы библиотек прежнего вида (индекс, собранный до правки схемы) —
    пересоздать: данные в них производные."""
    from .db import LIBRARY_SCHEMA_SQL
    columns = {r[1] for r in conn.execute("PRAGMA table_info(libraries)")}
    if columns and not {'version_expr', 'root_source', 'root_note'} <= columns:
        conn.execute("DROP TABLE IF EXISTS object_library")
        conn.execute("DROP TABLE IF EXISTS libraries")
    sql = '\n'.join(line for line in LIBRARY_SCHEMA_SQL.splitlines() if not line.lstrip().startswith('--'))
    for statement in sql.split(';'):
        if statement.strip():
            conn.execute(statement)


def _identify(found: _Found, config_name: str, config_version: str) -> dict | None:
    """Имя, версия и вид одной регистрации."""
    reg = found.reg
    names, from_metadata = [], False
    for expr in reg.names:
        value, how = _evaluate(expr, reg.assigns, found.resolve_call, allow_prefix=True)
        if how == 'metadata':
            from_metadata = True
        elif value:
            names.append(value)
    config_cf = config_name.casefold()
    if config_name and any(n.casefold() == config_cf for n in names):
        name, is_config = next(n for n in names if n.casefold() == config_cf), True
    elif from_metadata:
        name, is_config = config_name, True
    elif names:
        name, is_config = names[0], False
    else:
        return None
    version, version_expr = '', ''
    if reg.versions:
        value, how = _evaluate(reg.versions[0], reg.assigns, found.resolve_call)
        if how == 'metadata':
            version, is_config = config_version, True
        elif value:
            version = value
        else:
            version_expr = reg.versions[0][:120]
    if not name:
        return None
    return {'name': name, 'name_cf': name.casefold(), 'version': version,
            'version_expr': version_expr,
            'kind': KIND_CONFIGURATION if is_config else KIND_LIBRARY,
            'short_name': _short_library_name(_short_module_name(found.module_name)),
            'module_name': found.module_name, 'module_object_id': found.module_object_id,
            'module_cf': f'общиймодуль.{_short_module_name(found.module_name)}'.casefold(),
            'subsystem': '', 'root_source': '', 'root_note': '', 'members': 0, 'overrides': 0,
            'own': not is_config and bool(version) and version == config_version}


class _Tree:
    """Подсистемы источника: имена, родители, состав, модули регистрации в поддеревьях."""

    def __init__(self, subsystems: dict[int, str], content: dict[int, list[str]],
                 registration_modules: set[str]):
        self.full = subsystems
        self.content = content
        by_cf = {full.casefold(): sid for sid, full in subsystems.items()}
        self.parent: dict[int, int | None] = {}
        self.children: dict[int, list[int]] = {}
        for sid, full in subsystems.items():
            parts = full.split('.')
            parent = by_cf.get('.'.join(parts[:-2]).casefold()) if len(parts) > 2 else None
            self.parent[sid] = parent
            if parent is not None:
                self.children.setdefault(parent, []).append(sid)
        self.regs_direct = {sid: {c for c in content.get(sid, ()) if c in registration_modules}
                            for sid in subsystems}
        self._regs_tree: dict[int, set[str]] = {}

    def ancestors(self, sid: int) -> list[int]:
        out, cur = [], self.parent.get(sid)
        while cur is not None:
            out.append(cur)
            cur = self.parent.get(cur)
        return out

    def in_service_folder(self, sid: int) -> bool:
        return any(self.name(a).casefold().startswith('служебн') for a in self.ancestors(sid))

    def name(self, sid: int) -> str:
        return self.full[sid].rsplit('.', 1)[-1]

    def depth(self, sid: int) -> int:
        return self.full[sid].count('.')

    def subtree(self, sid: int) -> list[int]:
        out, stack = [], [sid]
        while stack:
            cur = stack.pop()
            out.append(cur)
            stack.extend(self.children.get(cur, ()))
        return out

    def regs_tree(self, sid: int) -> set[str]:
        if sid not in self._regs_tree:
            found = set()
            for cur in self.subtree(sid):
                found |= self.regs_direct[cur]
            self._regs_tree[sid] = found
        return self._regs_tree[sid]


def _root_by_name(lib: dict, tree: _Tree) -> int | None:
    stems = _stems(lib['name'])
    if not stems:
        return None
    hits = [sid for sid in tree.full
            if _stems(tree.name(sid)) == stems and lib['module_cf'] in tree.regs_tree(sid)]
    return min(hits, key=tree.depth) if hits else None


def _root_by_module(lib: dict, tree: _Tree) -> int | None:
    # Подсистема-сборник (модули регистрации нескольких библиотек) или папка
    # внутри «Служебных…» — группировка, а не корень библиотеки.
    containers = [sid for sid, regs in tree.regs_direct.items()
                  if lib['module_cf'] in regs and len(regs) == 1 and not tree.in_service_folder(sid)]
    roots = set()
    for sid in containers:
        cur = sid
        while (any(tree.name(cur).casefold().startswith(w) for w in SERVICE_SUBSYSTEMS)
               and tree.parent.get(cur) is not None
               and tree.regs_tree(tree.parent[cur]) <= {lib['module_cf']}):
            cur = tree.parent[cur]
        # Служебная подсистема, выше которой лежат другие библиотеки, — всё
        # равно корень: её состав и есть состав библиотеки.
        roots.add(cur)
    if len(roots) > 1:
        # Несколько мест: оставить те, где нет чужих модулей регистрации.
        clean = {sid for sid in roots if tree.regs_tree(sid) <= {lib['module_cf']}}
        roots = clean if clean else roots
    return roots.pop() if len(roots) == 1 else None


def _refresh_source(conn, source_id: str, config_name: str, config_version: str) -> list[dict]:
    libraries: list[dict] = []
    seen: set[str] = set()
    for found in _registrations(conn, source_id):
        lib = _identify(found, config_name, config_version)
        if lib is None:
            continue
        if lib['name_cf'] in seen:
            logger.warning('Источник %s: подсистема «%s» зарегистрирована повторно (%s) — '
                           'учтена первая регистрация', source_id, lib['name'], found.module_name)
            continue
        seen.add(lib['name_cf'])
        libraries.append(lib)
    if not libraries:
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
    tree = _Tree(subsystems, content, {lib['module_cf'] for lib in libraries})

    roots: dict[str, int] = {}
    for lib in libraries:
        if lib['kind'] != KIND_LIBRARY:
            continue
        root = _root_by_name(lib, tree)
        lib['root_source'] = 'name' if root is not None else ''
        if root is None:
            root = _root_by_module(lib, tree)
            lib['root_source'] = 'module' if root is not None else ''
        if root is not None:
            roots[lib['name_cf']] = root
            lib['subsystem'] = subsystems[root]

    by_root: dict[int, list[dict]] = {}
    for lib in libraries:
        if lib['name_cf'] in roots:
            by_root.setdefault(roots[lib['name_cf']], []).append(lib)
    for root, libs in by_root.items():
        outer = [other['name'] for a in tree.ancestors(root) for other in by_root.get(a, ())]
        for lib in libs:
            shared = [other['name'] for other in libs if other is not lib]
            notes = ([f"состав общий с {', '.join(shared)}"] if shared else []) + \
                    ([f"внутри корня {', '.join(outer)}"] if outer else [])
            lib['root_note'] = '; '.join(notes)

    for lib in libraries:
        if lib['kind'] != KIND_LIBRARY:
            pass
        elif lib['name_cf'] in roots:
            root = roots[lib['name_cf']]
            # Поддеревья, которые сами — корни других библиотек, принадлежат им.
            foreign = {sid for name_cf, sid in roots.items() if name_cf != lib['name_cf'] and sid != root}
            _store_members(conn, lib, root, tree, objects, foreign)
        elif lib['module_object_id'] is not None:
            # Без корневой подсистемы известен хотя бы модуль регистрации.
            conn.execute("INSERT OR IGNORE INTO object_library (object_id, library_cf, role) "
                         "VALUES (?, ?, ?)", (lib['module_object_id'], lib['name_cf'],
                                              ROLE_OWN if lib['own'] else ROLE_LIBRARY))
            lib['members'] = 1
        conn.execute(
            """INSERT INTO libraries (source_id, name, name_cf, short_name, version, version_expr,
                                      kind, subsystem, root_source, root_note, module_name)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (source_id, lib['name'], lib['name_cf'], lib['short_name'], lib['version'],
             lib['version_expr'], lib['kind'], lib['subsystem'], lib['root_source'],
             lib['root_note'], lib['module_name']))
    return libraries


def _store_members(conn, lib: dict, root: int, tree: _Tree,
                   objects: dict[str, tuple[int, str, str]], foreign: set[int]) -> None:
    members: dict[int, str] = {}
    base = ROLE_OWN if lib.get('own') else ROLE_LIBRARY
    stack = [root]
    while stack:
        sid = stack.pop()
        members[sid] = base
        for item_cf in tree.content.get(sid, ()):
            hit = objects.get(item_cf)
            if hit is not None:
                oid, kind, name = hit
                members[oid] = ROLE_OVERRIDE if _is_override(kind, name) else base
        stack.extend(child for child in tree.children.get(sid, ()) if child not in foreign)
    if lib['module_object_id'] is not None:
        members.setdefault(lib['module_object_id'], base)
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
                               AND ol.role = '{ROLE_OVERRIDE}') AS overrides,
                       (SELECT s.config_version FROM sources s WHERE s.id = l.source_id) AS config_version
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
    if not lib.get('version') and lib.get('version_expr'):
        head += f" (версия не вычислена: {lib['version_expr']})"
    if lib['kind'] == KIND_CONFIGURATION:
        return f"{head} (основная конфигурация)"
    details = []
    if lib.get('version') and lib['version'] == lib.get('config_version'):
        details.append('версия совпадает с конфигурацией — код линейки, library=none его не скрывает')
    if lib.get('subsystem'):
        details.append(f"подсистема {lib['subsystem']}"
                       + (' (по модулю регистрации)' if lib.get('root_source') == 'module' else ''))
    else:
        details.append('корневая подсистема не найдена')
    if lib.get('root_note'):
        details.append(lib['root_note'])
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
