"""Сверка текстов запросов с индексом: существуют ли таблицы, виртуальные таблицы, поля и
значения перечислений. Без выполнения запроса.

Правило: сомневаемся — молчим. Поле считается ошибочным, только если известны все таблицы, на которые
может указывать псевдоним; временные таблицы, вложенные запросы и собираемые из частей имена не проверяются.
"""

import re
from dataclasses import dataclass

from .metadata_model import canonicalize_kind

_TOKEN = re.compile(r'//[^\n]*|"(?:[^"]|"")*"|&\w+|\w+|[^\s\w]')
_CONTINUATION = re.compile(r'\n[ \t]*\|')
_QUERY = re.compile(r'(?<!\w)(?:выбрать|select)(?!\w)', re.I)
_FROM = re.compile(r'(?<!\w)(?:из|from)(?!\w)', re.I)

# Виды таблиц запроса, объекты которых есть в индексе.
_TABLE_KINDS = {k.casefold(): k for k in (
    'Справочник', 'Документ', 'Перечисление', 'ПланВидовХарактеристик', 'ПланСчетов', 'ПланВидовРасчета',
    'ПланОбмена', 'БизнесПроцесс', 'Задача', 'РегистрСведений', 'РегистрНакопления', 'РегистрБухгалтерии',
    'РегистрРасчета', 'ЖурналДокументов', 'Константа', 'КритерийОтбора')}
_SOURCE = {'из', 'from', 'соединение', 'join'}
_AS = {'как', 'as'}
_CLAUSES = _SOURCE | set("""выбрать select где where сгруппировать group упорядочить order имеющие having
    итоги totals поместить into по on by объединить union индексировать index для for автоупорядочивание
    autoorder левое left правое right полное full внутреннее inner внешнее outer добавить уничтожить drop
    первые top различные distinct разрешенные allowed обновления update и and или or не not""".split())

_RESULT_CLAUSES = {'упорядочить', 'order', 'итоги', 'totals', 'индексировать', 'index'}

_REF = {'ссылка', 'ref', 'версияданных', 'dataversion', 'пометкаудаления', 'deletionmark',
        'представление', 'presentation', 'предопределенный', 'predefined',
        'имяпредопределенныхданных', 'predefineddataname', 'моментвремени', 'pointintime',
        'типзначения', 'точкамаршрута', 'routepoint'}
_CATALOG = {'код', 'code', 'наименование', 'description', 'родитель', 'parent', 'владелец', 'owner',
            'этогруппа', 'isfolder'}
_STANDARD = {
    'Справочник': _REF | _CATALOG,
    'Документ': _REF | {'дата', 'date', 'номер', 'number', 'проведен', 'posted'},
    'Перечисление': _REF | {'порядок', 'order'},
    'ПланВидовХарактеристик': _REF | _CATALOG | {'типзначения', 'valuetype'},
    'ПланОбмена': _REF | _CATALOG | {'номеротправленного', 'sentno', 'номерпринятого', 'receivedno',
                                     'этотузел', 'thisnode'},
}
_LINE = {'ссылка', 'ref', 'номерстроки', 'linenumber', 'моментвремени', 'pointintime'}
_RECORD = {'период', 'period', 'регистратор', 'recorder', 'номерстроки', 'linenumber', 'активность',
           'active', 'виддвижения', 'recordtype', 'моментвремени', 'pointintime'}
_PERIODS = {'период' + s for s in ('', 'секунда', 'минута', 'час', 'день', 'неделя', 'декада', 'месяц',
                                   'квартал', 'полугодие', 'год')}
_BALANCE = ('остаток',)
_TURNOVER = ('оборот', 'приход', 'расход')
_BOTH = ('начальныйостаток', 'конечныйостаток') + _TURNOVER
# Виртуальная таблица → (вид регистра, суффиксы ресурсов, свои поля).
_VIRTUAL = {
    ('РегистрНакопления', 'остатки'): (_BALANCE, set()),
    ('РегистрНакопления', 'обороты'): (_TURNOVER, _PERIODS | _RECORD),
    ('РегистрНакопления', 'остаткииобороты'): (_BOTH, _PERIODS | _RECORD),
    ('РегистрСведений', 'срезпоследних'): (('',), _RECORD),
    ('РегистрСведений', 'срезпервых'): (('',), _RECORD),
}
# Есть у вида регистра, но состав полей зависит от плана счетов или графика — поля не сверяются.
_VIRTUAL_NAMES = {
    'РегистрНакопления': {'остатки', 'обороты', 'остаткииобороты', 'balance', 'turnovers', 'balanceandturnovers'},
    'РегистрСведений': {'срезпоследних', 'срезпервых', 'slicelast', 'slicefirst'},
    'РегистрБухгалтерии': {'остатки', 'обороты', 'остаткииобороты', 'оборотыдткт', 'движенияссубконто',
                           'субконто', 'balance', 'turnovers', 'balanceandturnovers', 'drcrturnovers',
                           'recordswithextdimensions', 'extdimensions'},
    'РегистрРасчета': {'фактическийпериоддействия', 'данныеграфика', 'actualactionperiod', 'scheduledata'},
    'Задача': {'задачипоисполнителю', 'tasksbyperformer'},
}


@dataclass(frozen=True)
class Table:
    name: str                       # как показывать в замечании
    fields: frozenset[str] | None   # None — состав неизвестен


class IndexNames:
    """Имена объектов и полей из индекса; читаются по мере надобности."""

    def __init__(self, conn):
        self.conn = conn
        # Без основной конфигурации (только расширение) отсутствие имени ничего не доказывает.
        self.known = bool(conn.execute(
            "SELECT 1 FROM sources WHERE source_type='main' AND config_name != '' LIMIT 1").fetchone()
            and conn.execute('SELECT 1 FROM metadata_objects LIMIT 1').fetchone())
        # Имя вида может быть составным («ОбщийРеквизит»): такие реквизиты есть у многих объектов сразу.
        self.common = frozenset(r[0] for r in conn.execute(
            "SELECT name_cf FROM metadata_objects WHERE kind='ОбщийРеквизит'"))
        self._objects = {}
        # Виды, представленные в индексе: про остальные (последовательности и т. п.) сказать нечего.
        self.kinds = {r[0].casefold(): r[0] for r in conn.execute('SELECT DISTINCT kind FROM metadata_objects')}

    def object(self, full_name: str) -> dict | None:
        """{'parts': {вид: {имена}}, 'props': {ключ: значение}} или None — объекта нет."""
        key = full_name.casefold()
        if key not in self._objects:
            ids = [r[0] for r in self.conn.execute(
                'SELECT id FROM metadata_objects WHERE full_name_cf=?', (key,))]
            data = {'parts': {}, 'props': {}} if ids else None
            for oid in ids:
                for kind, name in self.conn.execute(
                        'SELECT kind, name_cf FROM attributes WHERE object_id=?', (oid,)):
                    data['parts'].setdefault(kind, set()).add(name)
                for prop, value in self.conn.execute(
                        'SELECT key, value FROM object_properties WHERE object_id=?', (oid,)):
                    data['props'].setdefault(prop, value)
            self._objects[key] = data
        return self._objects[key]

    def similar(self, kind: str, name: str) -> list[str]:
        """Похожие имена того же вида: сначала общее начало, иначе — вхождение."""
        cf = name.casefold()
        for pattern in (cf[:max(5, len(cf) * 2 // 3)] + '%', '%' + cf + '%'):
            rows = self.conn.execute(
                'SELECT DISTINCT full_name FROM metadata_objects WHERE kind=? AND name_cf LIKE ? '
                'ORDER BY length(name) LIMIT 3', (kind, pattern)).fetchall()
            if rows:
                return [r[0] for r in rows]
        return []


def near(name: str, names, limit: int = 3) -> list[str]:
    from difflib import get_close_matches
    return get_close_matches(name.casefold(), [n for n in names if n], n=limit, cutoff=0.72)


def is_query(text: str) -> bool:
    return bool(_QUERY.search(text) and _FROM.search(text))


def unwrap(literal: str) -> str:
    """Строковый литерал BSL → текст той же длины: позиции и строки не сдвигаются."""
    text = _CONTINUATION.sub(lambda m: '\n' + ' ' * (len(m[0]) - 1), literal)
    return ' ' + text[1:].removesuffix('"').replace('""', '" ')


def _virtual(name: str, kind: str, obj: dict, table: str, index: IndexNames) -> Table:
    spec = _VIRTUAL.get((kind, table.casefold()))
    if spec is None:
        return Table(f'{name}.{table}', None)
    suffixes, own = spec
    parts = obj['parts']
    fields = set(own) | parts.get('Измерение', set()) | index.common
    fields |= {r + s for r in parts.get('Ресурс', ()) for s in suffixes}
    if kind == 'РегистрСведений' or table.casefold() != 'остатки':
        fields |= parts.get('Реквизит', set())
    return Table(f'{name}.{table}', frozenset(fields))


def _table(name: str, kind: str, obj: dict, part: str, index: IndexNames) -> Table | None:
    """Таблица запроса; None — такой части у объекта нет."""
    parts = obj['parts']
    if part:
        if part.casefold() in _VIRTUAL_NAMES.get(kind, ()):
            return _virtual(name, kind, obj, part, index)
        if part.casefold() in parts.get('ТабличнаяЧасть', ()):
            prefix = f'тч.{part.casefold()}.'
            fields = {n[len(prefix):] for names in parts.values() for n in names if n.startswith(prefix)}
            return Table(f'{name}.{part}', frozenset(fields | _LINE) if fields else None)
        # Служебные таблицы (Изменения, ВидыСубконто, ВедущиеВидыРасчета…) в индексе не описаны.
        if part.casefold() in _SERVICE_PARTS or not part[0].isalpha() or part.isascii():
            return Table(f'{name}.{part}', None)
        return None
    if kind in _STANDARD:
        fields = {n for names in parts.values() for n in names if '.' not in n}
        return Table(name, frozenset(fields | _STANDARD[kind] | index.common))
    if kind in ('РегистрСведений', 'РегистрНакопления'):
        fields = {n for names in parts.values() for n in names if '.' not in n}
        return Table(name, frozenset(fields | _RECORD | index.common))
    return Table(name, None)


_SERVICE_PARTS = {'изменения', 'видысубконто', 'ведущиевидырасчета', 'базовыевидырасчета',
                  'вытесняющиевидырасчета', 'точки', 'границы', 'базовые', 'перерасчеты'}


def check_query(text: str, index: IndexNames, placeholders: frozenset[str] = frozenset()):
    """(позиция, уровень, замечание) по тексту одного запроса или пакета."""
    if not index.known:
        return
    text = text.replace('\r', ' ')
    tokens = [m for m in _TOKEN.finditer(text) if not m[0].startswith('//')]
    start = 0
    for i in range(len(tokens) + 1):
        if i == len(tokens) or tokens[i][0] == ';':
            yield from _statement(tokens[start:i], index, placeholders, len(text.rstrip()))
            start = i + 1


def _skip_parens(words, i):
    depth = 0
    while i < len(words):
        depth += (words[i] == '(') - (words[i] == ')')
        i += 1
        if not depth:
            break
    return i


def _statement(tokens, index, placeholders, text_end):
    words = [m[0].casefold() for m in tokens]
    raw = [m[0] for m in tokens]
    aliases: dict[str, list[Table]] = {}
    unknown: set[str] = set()       # имя может означать и то, состав чего неизвестен
    columns: set[str] = set()       # псевдонимы выбранных полей: видны в УПОРЯДОЧИТЬ ПО и ИТОГИ
    refs: list[tuple[int, str]] = []    # («Псевдоним.Поле», раздел запроса)
    clause = ['']                   # раздел запроса на каждой глубине скобок
    skip = set()                    # позиции, занятые путями таблиц
    n = len(words)

    def ident(i):
        return i < n and (words[i][0].isalpha() or words[i][0] == '_')

    def alias_after(i):
        if i < n and words[i] in _AS and ident(i + 1):
            return words[i + 1]
        return words[i] if ident(i) and words[i] not in _CLAUSES else ''

    for i, word in enumerate(words):
        before = words[i - 1] if i else ''
        if word == '(':
            clause.append('')
            continue
        if word == ')':
            if len(clause) > 1:
                clause.pop()
            if clause[-1] == 'из' and (name := alias_after(i + 1)):
                unknown.add(name)       # вложенный запрос
                skip.add(i + 2 if words[i + 1] in _AS else i + 1)
            continue
        if before != '.' and word in _CLAUSES:
            if word in _SOURCE:
                clause[-1] = 'из'
            elif word in ('где', 'where', 'сгруппировать', 'group', 'упорядочить', 'order', 'имеющие', 'having',
                          'итоги', 'totals', 'выбрать', 'select', 'объединить', 'union', 'индексировать', 'index',
                          'для', 'for'):
                clause[-1] = word
            elif word in ('по', 'on', 'by') and clause[-1] == 'из':
                clause[-1] = 'по'
            continue
        if before in _AS and i not in skip and ident(i):
            columns.add(word)
        if not ident(i) or before == '.' or i in skip:
            continue
        in_from = clause[-1] == 'из' and before in _SOURCE | {',', '('}
        kind = _TABLE_KINDS.get(word) or _TABLE_KINDS.get(canonicalize_kind(raw[i]).casefold())
        if kind and i + 2 < n and words[i + 1] == '.' and ident(i + 2):
            end = i + 3
            path = [raw[i + 2]]
            while end + 1 < n and words[end] == '.' and ident(end + 1):
                path.append(raw[end + 1])
                end += 2
            # Имя собирается из частей: литерал обрывается сразу после него или имя подставят СтрЗаменить.
            partial = (tokens[end - 1].end() >= text_end or words[end:end + 1] == ['.']
                       or any(p.casefold() in placeholders for p in path)
                       or words[end:end + 1] in (['%'], ['#'], ['['], ['{']))
            if in_from or before == '(' and i > 1 and words[i - 2] in ('значение', 'value') \
                    or before in ('ссылка', 'refs'):
                skip.update(range(i, end))
                name = f'{kind}.{path[0]}'
                obj = None if partial else index.object(name)
                position = tokens[i].start()
                if partial:
                    pass
                elif obj is None:
                    hint = index.similar(kind, path[0])
                    yield position, 'error', (f'В запросе: в конфигурации нет {name}'
                                              + (f'. Похожие: {", ".join(hint)}' if hint else ''))
                elif not in_from:
                    yield from _value(kind, name, path, obj, position)
                if in_from:
                    after = _skip_parens(words, end) if words[end:end + 1] == ['('] else end
                    alias = alias_after(after)
                    if alias:
                        skip.add(after + 1 if words[after] in _AS else after)
                    table = None
                    if obj is not None:
                        part = path[1] if len(path) > 1 else ''
                        table = _table(name, kind, obj, part, index)
                        if table is None:
                            yield position, 'error', f'В запросе: у {name} нет таблицы {part}'
                        elif message := _register_misuse(name, kind, obj, part):
                            yield position, 'error', message
                            table = None
                    if table is None or table.fields is None:
                        unknown.add(alias or path[-1].casefold())
                    else:
                        aliases.setdefault(alias or path[-1].casefold(), []).append(table)
            continue
        if in_from and before != '(':
            alias = alias_after(i + 1)      # временная таблица
            unknown.update({alias or word, word})
            if alias:
                skip.add(i + 2 if words[i + 1] in _AS else i + 1)
            continue
        if i + 2 < n and words[i + 1] == '.' and ident(i + 2):
            refs.append((i, clause[-1]))

    seen = set()
    for i, part in refs:
        if (words[i] in aliases and words[i] not in unknown
                and not (part in _RESULT_CLAUSES and words[i] in columns)):
            field, tables = words[i + 2], aliases[words[i]]
            if field in placeholders or tokens[i + 2].end() >= text_end or any(field in t.fields for t in tables):
                continue
            if (words[i], field) in seen:
                continue
            seen.add((words[i], field))
            names = ' и '.join(dict.fromkeys(t.name for t in tables))
            hint = near(field, set().union(*(t.fields for t in tables)))
            yield tokens[i + 2].start(), 'error', (f'В запросе: у {names} нет поля {raw[i + 2]}'
                                                   + (f'. Похожие: {", ".join(hint)}' if hint else ''))


def _value(kind, name, path, obj, position):
    """ЗНАЧЕНИЕ(Перечисление.Вид.Значение)."""
    if kind == 'Перечисление' and len(path) == 2 and path[1].casefold() not in ('пустаяссылка', 'emptyref'):
        values = obj['parts'].get('ЗначениеПеречисления', set())
        if values and path[1].casefold() not in values:
            hint = near(path[1], values)
            yield position, 'error', (f'В запросе: у {name} нет значения {path[1]}'
                                      + (f'. Похожие: {", ".join(hint)}' if hint else ''))


def _register_misuse(name, kind, obj, part):
    part, props = part.casefold(), obj['props']
    if (kind == 'РегистрНакопления' and props.get('ВидРегистра') == 'Обороты'
            and part in ('остатки', 'остаткииобороты', 'balance', 'balanceandturnovers')):
        return f'В запросе: {name} — регистр оборотов, таблицы {part} у него нет, есть Обороты'
    if (kind == 'РегистрСведений' and props.get('Периодичность') == 'Непериодический'
            and part in ('срезпоследних', 'срезпервых', 'slicelast', 'slicefirst')):
        return f'В запросе: {name} — непериодический, среза у него нет: читайте саму таблицу'
    return ''
