"""Проверка переданного текста BSL — нового или исправленного кода, которого в индексе ещё нет.

Три источника замечаний:
  * bsl-analyzer (если установлен) — синтаксис, транзакции, запрос в цикле, проглоченные ошибки;
  * справка платформы — существование методов и доступность в режиме совместимости (как check_platform_calls);
  * индекс проекта — методы общих модулей и модулей менеджеров, объекты метаданных, значения
    перечислений, таблицы и поля в текстах запросов.
Код не выполняется и никуда не отправляется.
"""

import re
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, field

from . import bsl_analyzer
from .bsl_parser import _BSL_TOKEN, _RE_MODULE_VAR_DECL, BSLParser, _form_context_vars, without_deletions
from .bsl_reference import module_context_vars
from .metadata_model import indexed_manager_objects
from .platform_check import _diagnosis, _Preprocessor, _regions, _sites, _Vocabulary
from .platform_help import COLLECTION_KINDS
from .query_check import IndexNames, check_query, is_query, near, unwrap

MAX_CODE = 200_000
_ENUMS = {'перечисления', 'enums'}
_REPLACE = {'стрзаменить', 'strreplace'}


@dataclass
class CodeCheck:
    findings: list[tuple[int, str, str]] = field(default_factory=list)   # (строка, уровень, текст)
    unchecked: int = 0                                                   # вызовы, тип получателя которых неизвестен
    done: list[str] = field(default_factory=list)
    not_done: list[str] = field(default_factory=list)


class _Declarations:
    """Процедуры модулей из индекса по требованию: на крупной конфигурации их сотни тысяч."""

    def __init__(self, conn, own_module: str, own: dict[str, bool]):
        self.conn, self.own_module, self.own = conn, own_module, own
        self.cache: dict[str, dict[str, bool] | None] = {}

    def _load(self, module):
        if module not in self.cache:
            procedures = None
            for name, export in self.conn.execute(
                    """SELECT p.name_cf, p.is_export FROM modules m LEFT JOIN procedures p ON p.module_id=m.id
                       WHERE m.name_cf=?""", (module,)):
                procedures = {} if procedures is None else procedures
                if name:
                    procedures[name] = procedures.get(name, False) or bool(export)
            if module == self.own_module:
                procedures = {**(procedures or {}), **self.own}
            self.cache[module] = procedures
        return self.cache[module]

    def __contains__(self, module): return self._load(module) is not None

    def __getitem__(self, module): return self._load(module) or {}


class _Globals:
    """Экспортные методы глобальных общих модулей."""

    def __init__(self, conn): self.conn = conn

    def __contains__(self, name):
        return self.conn.execute(
            """SELECT 1 FROM procedures p JOIN modules m ON m.id=p.module_id
               WHERE p.name_cf=? AND p.is_export AND m.is_global LIMIT 1""", (name,)).fetchone() is not None


def resolve_module(conn, name: str):
    """Модуль индекса по имени из поиска («ОбщегоНазначения» или полное имя); None — нет такого."""
    key = name.strip().casefold()
    return conn.execute(
        """SELECT m.id, m.name, m.name_cf, m.module_type, m.object_id, o.kind FROM modules m
           LEFT JOIN metadata_objects o ON o.id=m.object_id
           WHERE m.name_cf IN (?, ?) ORDER BY m.source_id LIMIT 1""",
        (key, f'общиймодуль.{key}.модуль')).fetchone()


def check_code(conn, code: str, *, module=None, help_index=None, mode: str = '') -> CodeCheck:
    result = CodeCheck()
    code = code.replace('\r\n', '\n').replace('\r', '\n')
    _analyzer(code, result)
    _names(conn, without_deletions(code), module, help_index, mode, result)
    result.findings = sorted(dict.fromkeys(result.findings))
    return result


def _analyzer(code, result):
    path = bsl_analyzer.find()
    if path is None:
        result.not_done.append('синтаксис и опасные приёмы: анализатор кода не установлен на сервере')
        return
    found, reason = bsl_analyzer.analyze(code, path)
    if found is None:
        result.not_done.append(f'синтаксис и опасные приёмы: {reason}')
        return
    result.done.append('синтаксис и опасные приёмы')
    result.findings += found


def _names(conn, code, module, help_index, mode, result):
    index = IndexNames(conn)
    if index.known:
        result.done.append('имена по конфигурации (модули, объекты, запросы)')
    else:
        result.not_done.append('имена объектов и полей: в индексе нет основной конфигурации')
    if help_index is None:
        result.not_done.append('методы платформы: справка не загружена')
    else:
        result.done.append(f'методы платформы (справка {help_index.version})')

    parsed = BSLParser().parse(code)
    procedures = [{'start_line': p.start_line, 'end_line': p.end_line, 'directive': p.directive, 'params': p.params}
                  for p in sorted(parsed.procedures, key=lambda p: p.start_line)]
    own = {p.name.casefold(): p.is_export for p in parsed.procedures}
    own_module = module['name_cf'] if module else ''
    declarations = _Declarations(conn, own_module, own)
    objects = indexed_manager_objects(conn)
    vocabulary = _Vocabulary(help_index) if help_index is not None else None
    globals_ = _Globals(conn)

    bindings, form_attributes = set(), set()
    if module:
        bindings.update(module_context_vars(module['kind'], module['module_type']))
        if module['module_type'] == 'МодульОбъекта':
            bindings.update(r[0] for r in conn.execute(
                "SELECT name_cf FROM attributes WHERE object_id=? AND instr(name_cf, '.')=0", (module['object_id'],)))
        elif module['module_type'] == 'МодульФормы':
            form_attributes = {r[0] for r in conn.execute(
                'SELECT name_cf FROM form_attributes WHERE module_id=?', (module['id'],))}
    lines = code.splitlines(keepends=True)
    header_end = procedures[0]['start_line'] - 1 if procedures else len(lines)
    for line in lines[:header_end]:
        if match := _RE_MODULE_VAR_DECL.match(line.lstrip()):
            bindings.update(part.split()[0].casefold() for part in match[1].split(',') if part.strip())

    preprocessor = _Preprocessor()
    for first, body, params, directive, context in _regions(lines, procedures):
        visible = bindings | _form_context_vars(directive, form_attributes)
        for call in _sites(body, first, params, visible, context, preprocessor, objects):
            if (message := _module_call(call, declarations, own_module, index)) is not None:
                if message:
                    result.findings.append((call.line, 'error', message))
                continue
            if vocabulary is None:
                continue
            message = _diagnosis(call, own_module, declarations, globals_, objects, vocabulary, mode)
            level, _, text = message.partition(' — ')
            if not message or 'объект метаданных' in text:
                continue                    # объекты метаданных сверяются ниже, и не только в вызовах
            if level == 'Не проверено':
                result.unchecked += 1
            elif not call.receiver and not module and level == 'Ошибка':
                result.findings.append((call.line, 'warning', (
                    f'{call.text} — в справке платформы и среди переданных процедур такого метода нет. '
                    'Если это процедура вашего модуля, передайте module_name')))
            else:
                result.findings.append((call.line, 'error' if level == 'Ошибка' else 'warning', f'{call.text} — {text}'))
    if index.known:
        result.findings += _metadata_names(code, index)


def _module_call(call, declarations, own_module, index):
    """'' — вызов общего модуля верен, текст — ошибка, None — это не вызов общего модуля."""
    if len(call.receiver) != 1 or call.binding is not None or call.split_receiver:
        return None
    key = f'общиймодуль.{call.receiver[0]}.модуль'
    if key not in declarations:
        return None
    procedures = declarations[key]
    if call.name not in procedures:
        hint = near(call.name, [n for n, export in procedures.items() if export])
        return (f'{call.text} — в общем модуле нет такого метода'
                + (f'. Похожие: {", ".join(hint)}' if hint else ''))
    if not procedures[call.name] and key != own_module:
        return f'{call.text} — метод общего модуля без «Экспорт», из другого модуля его не вызвать'
    return ''


def _metadata_names(code, index):
    """`Справочники.Х`, `Перечисления.Х.Значение` в коде и тексты запросов."""
    tokens = [m for m in _BSL_TOKEN.finditer(code) if not m[0].startswith('//')]
    words = [m[0].casefold() for m in tokens]
    newlines = [m.start() for m in re.finditer('\n', code)]
    line = lambda position: bisect_right(newlines, position - 1) + 1     # noqa: E731
    # Имена, вместо которых в текст запроса подставят другое: СтрЗаменить(Текст, "ИмяТаблицы", …).
    placeholders = {p for i, m in enumerate(tokens) if m[0].startswith('"') and len(m[0]) < 200
                    and any(w in _REPLACE for w in words[max(0, i - 12):i])
                    for p in re.findall(r'\w+', words[i])}
    assigned = {words[i] for i in range(len(words) - 1)
                if words[i + 1] == '=' and (not i or words[i - 1] in (';', 'тогда', 'then', 'цикл', 'do', ')'))}
    found = []
    for i, word in enumerate(words):
        if word.startswith('"'):
            text = unwrap(tokens[i][0])
            if is_query(text):
                found += [(line(tokens[i].start() + position), level, message)
                          for position, level, message in check_query(text, index, frozenset(placeholders))]
            continue
        if (word not in COLLECTION_KINDS or word in assigned or i and words[i - 1] == '.'
                or words[i + 1:i + 2] != ['.'] or i + 2 >= len(words) or not words[i + 2].isidentifier()
                or words[i + 3:i + 4] == ['(']):
            continue
        kind = index.kinds.get(COLLECTION_KINDS[word])
        if not kind:
            continue
        name = f'{kind}.{tokens[i + 2][0]}'
        obj = index.object(name)
        if obj is None:
            hint = index.similar(kind, tokens[i + 2][0])
            found.append((line(tokens[i].start()), 'error', f'В конфигурации нет {name}'
                          + (f'. Похожие: {", ".join(hint)}' if hint else '')))
        elif (word in _ENUMS and words[i + 3:i + 4] == ['.'] and words[i + 4:i + 5]
              and words[i + 4].isidentifier() and words[i + 5:i + 6] != ['(']):
            values = obj['parts'].get('ЗначениеПеречисления', set())
            if values and words[i + 4] not in values:
                hint = near(words[i + 4], values)
                found.append((line(tokens[i].start()), 'error', f'У {name} нет значения {tokens[i + 4][0]}'
                              + (f'. Похожие: {", ".join(hint)}' if hint else '')))
    return found


def group_by_level(findings):
    grouped = defaultdict(list)
    for item in findings:
        grouped[item[1]].append(item)
    return grouped
