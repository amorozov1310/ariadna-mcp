"""Проверка доработок: опасные приёмы и несуществующие имена в коде, который писали вы, а не поставщик.

На типовой конфигурации анализатор находит сотни замечаний, и править их никто не станет. Поэтому:
  * расширения проверяются целиком, кроме исправлений поставщика (EF_…);
  * основная конфигурация — только процедуры, которых нет в базе проекта (типовой) или которые отличаются от неё,
    причём замечание к строке, которая есть и в типовой, не показывается;
  * база не задана — основная конфигурация не проверяется, если не попросить all_code.

Правила отобраны ручным просмотром срабатываний на реальных доработках: спорные («возможно не инициализирована»,
«не все пути возвращают значение», «выполнение внешнего кода», присваивание «Отказ») сюда не входят. Вызовы методов общих модулей
и платформы проверяют find_broken_calls и check_platform_calls.
"""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from . import bsl_analyzer
from .bsl_parser import without_deletions
from .code_check import _metadata_names
from .query_check import IndexNames

# Полная проверка крупной типовой (десятки тысяч модулей) — минуты и никому не нужный отчёт.
MAX_MODULES = 4000
VENDOR_PATCH = re.compile(r'^EF_', re.I)

# Правило → текст замечания; None — взять текст анализатора (в нём подробности).
RULES = {code: None for code in bsl_analyzer.ERRORS - {
    # Платформа эти случаи допускает или анализатор не различает клиент и сервер.
    'GlobalPropertyNotWritable', 'ReadOnlyPropertyAssignment'}}
RULES.update({
    'LatinAndCyrillicSymbolInWord': 'латинская буква внутри русского слова',
    'IdenticalExpressions': None,
    'IfElseDuplicatedCondition': 'условие уже проверено выше: эта ветка не выполнится',
    'SelfAssign': 'присваивание переменной самой себе',
    'UnreachableCode': 'недостижимый код',
    'FunctionShouldHaveReturn': 'функция без «Возврат» всегда вернёт Неопределено',
    'BeginTransactionBeforeTryCatch': 'после НачатьТранзакцию() нет «Попытка»: при ошибке транзакция останется открытой',
    'CommitTransactionOutsideTryCatch': 'ЗафиксироватьТранзакцию() вне «Попытка»: ошибка фиксации не отменит транзакцию',
    'PairingBrokenTransaction': 'НачатьТранзакцию() без фиксации и отмены в этой процедуре',
    'CreateQueryInCycle': 'запрос выполняется в цикле',
    'LocalCallWithQueryInCycle': 'в цикле вызывается метод, который выполняет запрос',
    'MissingCodeTryCatchEx': 'пустое «Исключение»: ошибка пропадёт без следа',
    'TimeoutsInExternalResources': 'соединение без таймаута: зависнет вместе с внешним сервисом',
    'UsingHardcodeSecretInformation': 'пароль или ключ записан прямо в коде',
    'MissingTemporaryFileDeletion': 'временный файл не удаляется',
    'IncorrectUseOfStrTemplate': 'число параметров СтрШаблон() не совпадает с шаблоном',
    'DeletingCollectionItem': 'удаление элемента коллекции при её обходе',
    'IteratorCollidesCollection': 'переменная цикла названа так же, как сама коллекция',
    'ObjectModifiedInOnWrite': 'объект изменяется в ПриЗаписи: изменение не сохранится',
    'InvalidVirtualTableParameters': None,
    'CalculationRegisterVirtualTableWithoutRecorder': None,
    'IncorrectUseLikeInQuery': None,
    'WrongUseFunctionProceedWithCall': None,
})

_BEGIN = re.compile(r'(?<![\w.])(?:НачатьТранзакцию|BeginTransaction)\s*\(', re.I)
_COMMIT = re.compile(r'(?<![\w.])(?:ЗафиксироватьТранзакцию|CommitTransaction)\s*\(', re.I)
_ROLLBACK = re.compile(r'(?<![\w.])(?:ОтменитьТранзакцию|RollbackTransaction)\s*\(', re.I)
_TRY = re.compile(r'^(?:Попытка|Try)(?!\w)', re.I)
_NOT_QUERY = re.compile(r'Построител|Компоновк|Builder|Composer', re.I)
_NETWORK = re.compile(r'HTTP|FTP|WS|Прокси|Proxy', re.I)
# Одна латинская буква, похожая на русскую, вплотную к строчной русской: «Cотрудник». «httpОтвет» и «МассаP» — задуманы.
_LOOKALIKE = re.compile(r'(?<![A-Za-z])[ACEHKMOPTXBaceopxy](?=[а-яё])')
_IN_QUOTES = re.compile(r"'([^']+)'")
_IN_GUILLEMETS = re.compile(r'«([^»]+)»')


@dataclass(frozen=True)
class Finding:
    level: str
    source: str
    module: str
    procedure: str
    line: int
    text: str


@dataclass
class ChangesCheck:
    findings: list[Finding] = field(default_factory=list)
    modules: int = 0
    procedures: int = 0                                     # доработанных процедур основной конфигурации
    checked: list[str] = field(default_factory=list)        # что проверялось
    not_done: list[str] = field(default_factory=list)
    base: str = ''
    versions_differ: bool = False


@dataclass
class _Module:
    id: int
    source: str
    name: str
    text: str
    procedures: list[tuple[str, int, int, str]]             # (имя, первая строка, последняя, параметры)
    only: frozenset | None = None                           # процедуры в нижнем регистре; None — весь модуль
    base_id: int = 0

    def __post_init__(self): self.lines = self.text.split('\n')

    def at(self, line: int):
        return next((p for p in self.procedures if p[1] <= line <= p[2]), None)

    def body(self, procedure) -> str:
        return '\n'.join(x.split('//')[0] for x in self.lines[procedure[1] - 1:procedure[2]])

    def near(self, line: int, step: int, count: int) -> list[str]:
        """Ближайшие строки кода (без пустых и комментариев) после (step=1) или до (step=-1) строки."""
        out, number = [], line + step
        while 0 < number <= len(self.lines) and len(out) < count:
            text = self.line(number)
            if text and not text.startswith('//'):
                out.append(text)
            number += step
        return out

    def line(self, number: int) -> str:
        return ' '.join(self.lines[number - 1].split()) if 0 < number <= len(self.lines) else ''


def _load(db, module_id: int, source: str, name: str, **extra) -> _Module | None:
    text = db.read_module_text(module_id)
    if text is None:
        return None
    rows = db.read_conn().execute(
        'SELECT name, start_line, end_line, params FROM procedures WHERE module_id=? ORDER BY start_line', (module_id,))
    return _Module(module_id, source, name, text.replace('\r\n', '\n').replace('\r', '\n'),
                   [tuple(r) for r in rows], **extra)


def check_changes(db, *, source_id: str = '', main_source: str = 'main', diff=None, base_db=None,
                  base_source: str = 'main', all_code: bool = False, no_base: str = '') -> ChangesCheck:
    """diff и base_db — сравнение с типовой; None — базы нет (почему — no_base)."""
    result = ChangesCheck(base=diff.base_project if diff else '', versions_differ=bool(diff and diff.versions_differ))
    path = bsl_analyzer.find()
    if path is None:
        result.not_done.append('опасные приёмы и синтаксис: анализатор кода не установлен на сервере')
    conn = db.read_conn()
    index = IndexNames(conn)
    if not index.known:
        result.not_done.append('имена объектов и полей: в индексе нет основной конфигурации')
    scope = _scope(db, base_db, result, source_id, main_source, diff, base_source, all_code, no_base)
    if len(scope) > MAX_MODULES:
        result.not_done.append(f'модули после первых {MAX_MODULES} (всего {len(scope)}): уточните source_id')
        scope = scope[:MAX_MODULES]
    result.modules = len(scope)
    result.procedures = sum(len(m.only) for m in scope if m.only is not None)
    found, base, base_found = defaultdict(list), {}, defaultdict(list)
    if path and scope:
        reported, reason = bsl_analyzer.analyze_many({f'own{m.id}': m.text for m in scope}, path)
        if reported is None:
            result.not_done.append(f'опасные приёмы и синтаксис: {reason}')
        else:
            result.checked.append('синтаксис и опасные приёмы')
            for m in scope:
                found[m.id] += _rules(m, reported.get(f'own{m.id}', ()))
    if index.known and scope:
        result.checked.append('объекты, поля запросов и значения перечислений')
        for m in scope:
            found[m.id] += _names(m, index)
    # Типовой модуль нужен, только когда есть с чем сравнивать.
    for m in scope:
        if m.base_id and _own(m, found[m.id], None, ()) and (loaded := _load(base_db, m.base_id, '', m.name, only=m.only)):
            base[m.base_id] = loaded
    if base:
        base_index = IndexNames(base_db.read_conn())
        reported = bsl_analyzer.analyze_many({f'base{i}': m.text for i, m in base.items()}, path)[0] if path else {}
        if reported is None:
            result.not_done.append('опасные приёмы: анализатор не ответил по базе, среди замечаний могут быть типовые')
        for i, m in base.items():
            base_found[i] = _rules(m, (reported or {}).get(f'base{i}', ())) + _names(m, base_index)
    for m in scope:
        result.findings += _own(m, found[m.id], base.get(m.base_id), base_found[m.base_id])
    result.findings.sort(key=lambda f: (f.level != 'error', f.source != main_source, f.source, f.module, f.line, f.text))
    return result


def _scope(db, base_db, result, source_id, main_source, diff, base_source, all_code, no_base) -> list[_Module]:
    rows = db.read_conn().execute(
        "SELECT id, source_id, name FROM modules WHERE file_path != '' ORDER BY source_id, name").fetchall()
    sources = [r[0] for r in db.read_conn().execute('SELECT id FROM sources ORDER BY id')]
    patches = [s for s in sources if s != main_source and s != source_id and VENDOR_PATCH.match(s)]
    if patches and not source_id:
        result.not_done.append(f'исправления поставщика (EF_…): {len(patches)}; одно из них — source_id')
    wanted = [source_id] if source_id else [s for s in sources if s not in patches]
    whole = {s for s in wanted if s != main_source or all_code}
    scope = [m for r in rows if r[1] in whole and (m := _load(db, r[0], r[1], r[2]))]
    if main_source not in wanted or all_code:
        return scope
    if diff is None:
        result.not_done.append(f'основная конфигурация: {no_base}. Весь её код, без отбора доработок, — all_code=true')
        return scope
    own = {r[2]: r[0] for r in rows if r[1] == main_source}
    base_ids = dict(base_db.read_conn().execute('SELECT name, id FROM modules WHERE source_id=?', (base_source,)).fetchall())
    for change in diff.modules():
        module_id = own.get(change.name)
        if module_id is None or change.status == 'removed':
            continue
        if change.status == 'added':
            loaded = _load(db, module_id, main_source, change.name)
        elif names := frozenset(n.casefold() for n in change.added + change.changed):
            loaded = _load(db, module_id, main_source, change.name, only=names, base_id=base_ids.get(change.name, 0))
        else:
            continue
        if loaded:
            scope.append(loaded)
    return scope


def _rules(m: _Module, reported) -> list[tuple[int, str, str]]:
    out = []
    for line, code, message in reported:
        if code not in RULES or not _worth(m, line, code, message):
            continue
        level = 'error' if code in bsl_analyzer.ERRORS else 'warning'
        text = RULES[code] or message
        if code == 'LocalCallWithQueryInCycle' and (name := _IN_GUILLEMETS.search(message)):
            text = f'в цикле вызывается «{name[1]}», внутри неё запрос'
        if code == 'LatinAndCyrillicSymbolInWord':
            level, text = 'warning', f'{text}: {_IN_QUOTES.search(message)[1]}'
        out.append((line, level, text))
    # Область посреди выражения платформа допускает, анализатор — нет: обе его ошибки в этой строке ложные.
    return [f for f in out if not (f[1] == 'error' and m.line(f[0]).startswith('#'))]


def _worth(m: _Module, line: int, code: str, message: str) -> bool:
    """Отсеять срабатывания, которые при ручной проверке оказывались ложными."""
    procedure = m.at(line)
    if code == 'LatinAndCyrillicSymbolInWord':
        name = _IN_QUOTES.search(message)
        return bool(name and _LOOKALIKE.search(name[1]))
    if code == 'MissingCodeTryCatchEx':
        return 'Отсутствует код' in message                 # «молча подавляет» — часто это «Возврат Ложь», так и задумано
    if code == 'IncorrectUseOfStrTemplate':
        return "''" not in message                          # текст шаблона анализатору неизвестен
    if code == 'TimeoutsInExternalResources':
        return bool(_NETWORK.search(m.line(line)))          # у почтового профиля таймаут есть по умолчанию
    if code == 'CreateQueryInCycle':
        return not _NOT_QUERY.search(m.line(line))          # построитель отчёта тоже «Выполнить»
    if code == 'BeginTransactionBeforeTryCatch':
        # «Попытка» через пару присваиваний или сразу перед началом — не по стандарту, но транзакция закроется.
        return not any(_TRY.match(x) for x in m.near(line, 1, 4) + m.near(line, -1, 1))
    if code == 'PairingBrokenTransaction':
        body = m.body(procedure) if procedure else ''
        # Начало и отмена без фиксации — пробное выполнение, так и задумано.
        if not _BEGIN.search(body) or _COMMIT.search(body) or _ROLLBACK.search(body):
            return False
        # Транзакцию может закрывать другая процедура модуля: у неё фиксаций больше, чем начал.
        return not any(len(_COMMIT.findall(body)) > len(_BEGIN.findall(body))
                       for body in map(m.body, m.procedures))
    return True


def _names(m: _Module, index) -> list[tuple[int, str, str]]:
    text = without_deletions(m.text)
    if m.only is not None:                                  # остальные процедуры — пустыми строками: номера те же
        lines, kept = text.split('\n'), [''] * len(m.lines)
        for name, first, last, _ in m.procedures:
            if name.casefold() in m.only:
                kept[first - 1:last] = lines[first - 1:last]
        text = '\n'.join(kept)
    return list(dict.fromkeys(_metadata_names(text, index)))


def _own(m: _Module, found, base: _Module | None, base_found) -> list[Finding]:
    """Замечания к доработанным процедурам без тех, что есть в той же процедуре типовой."""
    known = Counter()
    if base:
        for line, _, text in base_found:
            if procedure := base.at(line):
                known[procedure[0].casefold(), text, base.line(line)] += 1
    out = []
    for line, level, text in sorted(set(found)):
        procedure = m.at(line)
        name = procedure[0] if procedure else ''
        if m.only is not None and name.casefold() not in m.only:
            continue
        key = (name.casefold(), text, m.line(line))
        if known[key] > 0:
            known[key] -= 1
            continue
        out.append(Finding(level, m.source, m.name, name, line, text))
    return out


def grouped(findings: list[Finding]) -> list[tuple[Finding, list[int]]]:
    """Одинаковые замечания одной процедуры — одной записью со списком строк."""
    groups: dict[tuple, tuple[Finding, list[int]]] = {}
    for f in findings:
        groups.setdefault((f.level, f.source, f.module, f.procedure, f.text), (f, []))[1].append(f.line)
    return list(groups.values())
