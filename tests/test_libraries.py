"""
Встроенные библиотеки 1С в индексе (src/core/libraries.py).

Фикстура tests/fixtures/xml_ru_lib — синтетическая конфигурация:
  - библиотека СтандартныеПодсистемы (модуль ОбновлениеИнформационнойБазыСП,
    корневая подсистема того же имени, вложенные подсистемы, модуль
    ОбщегоНазначенияПереопределяемый — точка переопределения);
  - библиотека БиблиотекаДемо, чья корневая подсистема названа иначе
    (ДемоИнструменты) — находится по модулю регистрации;
  - основная конфигурация регистрирует два имени (Если/Иначе), одно из них —
    имя из Configuration.xml;
  - «семейство» ДемоСемейство: библиотека, найденная по основам слов имени
    (БиблиотекаИнтеграцииДемоСемейство ↔ ДемоСемейство, версия — из локальной
    переменной), и вложенные библиотеки: ДемоУчет (корень — по модулю
    регистрации, версия — функция того же модуля) и ДемоМаркировка (версию не
    вычислить без выполнения кода);
  - ДемоЛинейкаБазовая — библиотека с версией конфигурации (имя — ведущий
    литерал конкатенации), её модуль ещё и в подсистеме-сборнике
    СлужебныеПодсистемы.ОбъектыДемо;
  - БиблиотекаДемо берёт версию из функции другого общего модуля;
  - прикладные объекты (Справочник.Склады, ОбщийМодуль.СкладСервер);
  - Справочник.Пользователи входит в обе библиотеки и в прикладную подсистему.
"""

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

import pytest

from fixture_zip import zip_dir
from src.core.libraries import _assignments, _evaluate, _returns, parse_registration
from src.core.project_manager import ProjectManager
from src.mcp_server import semantic_search
from src.mcp_server.tools import execute_tool, semantic_search_payload

FIXTURE = Path(__file__).parent / 'fixtures' / 'xml_ru_lib'
CALL = 'ЗначениеРеквизитаОбъекта'


@pytest.fixture(scope='module')
def pm():
    with tempfile.TemporaryDirectory() as tmpdir:
        manager = ProjectManager(tmpdir)
        manager.create_project('p1', 'p1')
        manager.add_source('p1', 'main', 'Main', xml_archive=zip_dir(FIXTURE),
                           xml_archive_filename='x.zip')
        manager.reindex('p1')
        try:
            yield manager
        finally:
            manager.close_all()


def run(pm, tool, **args) -> str:
    return execute_tool(pm, tool, {'project_id': 'p1', **args})


def _libs(pm) -> dict[str, dict]:
    return {lib['name']: lib for lib in pm.get_search('p1').list_libraries()}


# ---------- разбор ПриДобавленииПодсистемы ----------

def _value(body: str, param: str = 'Описание', calls: dict | None = None, what: str = 'names'):
    reg = parse_registration(body, param)
    calls = calls or {}

    def resolve_call(module, function):
        body = calls.get((module, function))
        return None if body is None else [(ret, _assignments(body)) for ret in _returns(body)]
    return _evaluate(getattr(reg, what)[0], reg.assigns, resolve_call, allow_prefix=(what == 'names'))


def test_parse_registration_takes_literals_and_skips_comments():
    body = '''Процедура ПриДобавленииПодсистемы(Описание) Экспорт
        // Описание.Имя = "Закомментировано";
        Если Описание.Имя = "Сравнение" Тогда КонецЕсли;
        Описание.Имя    = "СтандартныеПодсистемы"; // хвост
        Описание.Версия = "3.1.10.100";
    КонецПроцедуры'''
    assert _value(body) == ('СтандартныеПодсистемы', 'literal')
    assert _value(body, what='versions') == ('3.1.10.100', 'literal')


def test_parse_registration_metadata_expressions_and_param_name():
    body = 'Сведения.Имя = Метаданные.Имя;\nСведения.Версия = Метаданные.Версия;'
    assert _value(body, 'Сведения') == (None, 'metadata')
    assert _value(body, 'Сведения', what='versions') == (None, 'metadata')
    body = 'Description.Name = "StandardSubsystems";\nDescription.Version = "3.1.10.1";'
    assert _value(body, 'Description') == ('StandardSubsystems', 'literal')
    # Чужая переменная и отсутствие имени — не регистрация.
    assert parse_registration('Другое.Имя = "X";') is None


def test_version_from_variable_call_and_unresolved():
    body = 'Версия = "1.2.3.4";\nОписание.Имя = "X";\nОписание.Версия = Версия;'
    assert _value(body, what='versions') == ('1.2.3.4', 'variable')
    calls = {('Сервис', 'ВерсияБиблиотеки'): 'Функция ВерсияБиблиотеки() Экспорт\n\tВозврат "2.0.1.1";\nКонецФункции',
             (None, 'Своя'): 'Функция Своя()\n\tВ = "3.0.0.1";\n\tВозврат В;\nКонецФункции',
             (None, 'Две'): 'Функция Две()\nЕсли А Тогда\nВозврат "1";\nКонецЕсли;\nВозврат "2";\nКонецФункции',
             ('Сервис', 'Глубже'): 'Функция Глубже()\n\tВозврат ВерсияБиблиотеки();\nКонецФункции'}
    def version(expr):
        return _value(f'Описание.Имя = "X";\nОписание.Версия = {expr};', calls=calls, what='versions')
    assert version('Сервис.ВерсияБиблиотеки()') == ('2.0.1.1', 'call')
    assert version('Своя()') == ('3.0.0.1', 'call')
    # Разные «Возврат», вложенный вызов (второй уровень), неизвестная функция — не вычисляются.
    assert version('Две()') == (None, 'expr')
    assert version('Сервис.Глубже()') == (None, 'expr')
    assert version('Нет.Такой()') == (None, 'expr')
    # Ведущий литерал конкатенации — только для имени.
    assert _value('Описание.Имя = "Линейка" + ?(Б, "Базовая", "");') == ('Линейка', 'prefix')
    assert version('"1." + "2"') == (None, 'expr')


# ---------- определение библиотек при индексации ----------

def test_versions_and_kinds_detected(pm):
    libs = _libs(pm)
    ssl = libs['СтандартныеПодсистемы']
    assert (ssl['version'], ssl['kind'], ssl['short_name']) == ('3.1.10.100', 'library', 'СП')
    assert (ssl['subsystem'], ssl['root_source']) == ('Подсистема.СтандартныеПодсистемы', 'name')
    assert ssl['module_name'] == 'ОбщийМодуль.ОбновлениеИнформационнойБазыСП.Модуль'
    demo = libs['БиблиотекаДемо']
    # Версия — из функции другого общего модуля; корень назван иначе — по модулю регистрации.
    assert (demo['version'], demo['kind'], demo['short_name']) == ('1.0.5.2', 'library', 'ДБ')
    assert (demo['subsystem'], demo['root_source']) == ('Подсистема.ДемоИнструменты', 'module')
    # Основная конфигурация — по имени из Configuration.xml (второе из двух присваиваний).
    assert libs['ДемоСБиблиотеками']['kind'] == 'configuration'
    assert libs['ДемоСБиблиотеками']['version'] == '2.0.1.1'
    assert 'ДемоКонфигурацияСклада' not in libs


def test_library_family_roots_and_versions(pm):
    libs = _libs(pm)
    family = libs['БиблиотекаИнтеграцииДемоСемейство']
    assert (family['version'], family['subsystem'], family['root_source']) == (
        '5.0.1.1', 'Подсистема.ДемоСемейство', 'name')
    account = libs['БиблиотекаДемоУчета']
    assert (account['version'], account['subsystem'], account['root_source']) == (
        '2.2.0.1', 'Подсистема.ДемоСемейство.Подсистемы.ДемоУчет', 'module')
    assert account['root_note'] == 'внутри корня БиблиотекаИнтеграцииДемоСемейство'
    marking = libs['БиблиотекаДемоМаркировки']
    assert (marking['version'], marking['version_expr']) == ('', 'ДемоСемействоСервис.ВерсияПодсистемы("7")')
    assert marking['subsystem'] == 'Подсистема.ДемоСемейство.Подсистемы.ДемоМаркировка'
    line = libs['ДемоЛинейкаБазовая']
    # Версия = версии конфигурации, но имя другое — библиотека; сборник пропущен.
    assert (line['kind'], line['version'], line['short_name']) == ('library', '2.0.1.1', 'ДемоЛинейка')
    assert (line['subsystem'], line['root_source']) == ('Подсистема.ДемоЛинейкаПодсистемы', 'module')


def _membership(pm) -> dict[str, set[tuple[str, str]]]:
    conn = pm.get_db('p1').read_conn()
    found: dict[str, set[tuple[str, str]]] = {}
    for full_name, library_cf, role in conn.execute(
            """SELECT o.full_name, ol.library_cf, ol.role FROM object_library ol
               JOIN metadata_objects o ON o.id = ol.object_id"""):
        found.setdefault(full_name, set()).add((library_cf, role))
    return found


def test_membership_recursive_override_and_multiple(pm):
    members = _membership(pm)
    ssl = 'стандартныеподсистемы'
    assert members['ОбщийМодуль.ОбщегоНазначения'] == {(ssl, 'library')}
    # Вложенная подсистема и сама корневая — тоже состав библиотеки.
    assert (ssl, 'library') in members['Подсистема.СтандартныеПодсистемы.Подсистемы.БазоваяФункциональность']
    assert (ssl, 'library') in members['Подсистема.СтандартныеПодсистемы']
    assert members['ОбщийМодуль.ОбщегоНазначенияПереопределяемый'] == {(ssl, 'override')}
    assert members['Справочник.Пользователи'] == {(ssl, 'library'), ('библиотекадемо', 'library')}
    # Прикладные объекты и модуль регистрации конфигурации — вне библиотек.
    for name in ('Справочник.Склады', 'ОбщийМодуль.СкладСервер',
                 'ОбщийМодуль.ОбновлениеИнформационнойБазыДемо', 'Подсистема.Склад',
                 'Подсистема.СлужебныеПодсистемы.Подсистемы.ОбъектыДемо'):
        assert name not in members
    # Вложенные корни других библиотек вырезаны из состава внешней.
    family = 'библиотекаинтеграциидемосемейство'
    assert members['ОбщийМодуль.ДемоСемействоСервис'] == {(family, 'library')}
    assert members['ОбщийМодуль.ДемоУчетСервер'] == {('библиотекадемоучета', 'library')}
    assert members['Подсистема.ДемоСемейство.Подсистемы.ДемоМаркировка'] == {('библиотекадемомаркировки', 'library')}


def test_libraries_recomputed_on_reindex(pm):
    before = _membership(pm)
    pm.reindex('p1')
    assert _membership(pm) == before
    assert set(_libs(pm)) == {'СтандартныеПодсистемы', 'БиблиотекаДемо', 'ДемоСБиблиотеками',
                              'БиблиотекаИнтеграцииДемоСемейство', 'БиблиотекаДемоУчета',
                              'БиблиотекаДемоМаркировки', 'ДемоЛинейкаБазовая'}


# ---------- выдача ----------

def test_index_status_and_list_sources_show_versions(pm):
    status = run(pm, 'get_index_status')
    assert 'СП = СтандартныеПодсистемы 3.1.10.100 (подсистема Подсистема.СтандартныеПодсистемы' in status
    assert 'переопределяемых 1' in status
    assert 'Демо = ДемоСБиблиотеками 2.0.1.1 (основная конфигурация)' in status
    assert ('ДемоЛинейка = ДемоЛинейкаБазовая 2.0.1.1 (версия совпадает с конфигурацией — код линейки, '
            'library=none его не скрывает, '
            'подсистема Подсистема.ДемоЛинейкаПодсистемы (по модулю регистрации)') in status
    assert ('ДМ = БиблиотекаДемоМаркировки (версия не вычислена: ДемоСемействоСервис.ВерсияПодсистемы("7")) '
            '(подсистема Подсистема.ДемоСемейство.Подсистемы.ДемоМаркировка, '
            'внутри корня БиблиотекаИнтеграцииДемоСемейство') in status
    sources = run(pm, 'list_sources')
    lines = sources.splitlines()
    # Строка источника не изменилась (её разбирают клиенты), библиотеки — ниже.
    assert lines[1].startswith('  main — Main [main] ДемоСБиблиотеками 2.0.1.1')
    assert lines[2] == ('    libraries: БиблиотекаДемо 1.0.5.2 (ДБ); БиблиотекаДемоМаркировки (ДМ); '
                        'БиблиотекаДемоУчета 2.2.0.1 (ДУ); БиблиотекаИнтеграцииДемоСемейство 5.0.1.1 (ДС); '
                        'ДемоЛинейкаБазовая 2.0.1.1 (ДемоЛинейка); СтандартныеПодсистемы 3.1.10.100 (СП)')
    assert ' — ' not in lines[2] and '[' not in lines[2]


def test_result_items_marked(pm):
    code = run(pm, 'search_code', query=CALL)
    assert 'ОбщийМодуль.ОбщегоНазначения.Модуль:2  @Main  lib:СП' in code
    assert 'ОбщегоНазначенияПереопределяемый.Модуль:3  @Main  lib:СП (переопределяемый)' in code
    assert 'Справочник.Пользователи.МодульМенеджера:2  @Main  lib:ДБ, СП' in code
    assert 'ОбщийМодуль.СкладСервер.Модуль:3  @Main\n' in code
    procs = run(pm, 'search_procedures', query=CALL)
    assert f'ОбщийМодуль.ОбщегоНазначения.Модуль.{CALL}() Экспорт' in procs and 'lib:СП' in procs
    meta = run(pm, 'search_metadata', query='Склады')
    assert 'Справочник.Склады   @Main\n' in meta + '\n'
    refs = run(pm, 'find_references', object_name='Склады')
    assert 'Справочник.Пользователи.ОсновнойСклад [СправочникСсылка.Склады]   @Main  lib:ДБ, СП' in refs


def test_filter_none_keeps_overrides(pm):
    code = run(pm, 'search_code', query=CALL, library='none')
    assert 'СкладСервер' in code and 'ОбщегоНазначенияПереопределяемый' in code
    assert 'ОбщийМодуль.ОбщегоНазначения.Модуль' not in code
    assert 'ДемоСервис' not in code and 'Справочник.Пользователи' not in code
    procs = run(pm, 'search_procedures', query=CALL, library='none')
    assert 'No procedures found.' == procs
    meta = run(pm, 'search_metadata', query='Пользователи', library='none')
    assert 'Справочник.Пользователи' not in meta
    assert run(pm, 'find_references', object_name='Склады', library='none') == 'No results found.'


def test_own_line_library_not_hidden_by_none(pm):
    """Библиотека с версией конфигурации — код самой линейки: метка в выдаче
    есть, а library=none её не скрывает; по имени фильтруется как обычно."""
    members = _membership(pm)
    assert members['ОбщийМодуль.ЛинейкаОбщий'] == {('демолинейкабазовая', 'own')}
    every = run(pm, 'search_procedures', query='ЛинейкаВключена')
    assert 'ЛинейкаОбщий.Модуль.ЛинейкаВключена() Экспорт' in every and 'lib:ДемоЛинейка' in every
    assert run(pm, 'search_procedures', query='ЛинейкаВключена', library='none') == every
    assert 'ЛинейкаВключена' in run(pm, 'search_procedures', query='', library='ДемоЛинейка')
    # Библиотека с другой версией по-прежнему скрывается.
    assert run(pm, 'search_procedures', query='ДемоУчетВключен', library='none') == 'No procedures found.'
    assert 'код линейки, library=none его не скрывает' in run(pm, 'get_index_status')


@pytest.mark.parametrize('value', ['СтандартныеПодсистемы', 'стандартныеподсистемы', 'СП', 'сп'])
def test_filter_by_library_names(pm, value):
    code = run(pm, 'search_code', query=CALL, library=value)
    assert 'ОбщийМодуль.ОбщегоНазначения.Модуль' in code
    assert 'ОбщегоНазначенияПереопределяемый' in code
    assert 'Справочник.Пользователи' in code
    assert 'СкладСервер' not in code and 'ДемоСервис' not in code


@pytest.mark.parametrize('value', ['БиблиотекаДемо', 'ДБ', 'ДемоИнструменты'])
def test_filter_by_root_subsystem_and_short_name(pm, value):
    procs = run(pm, 'search_procedures', query='', library=value)
    assert 'ДемоСервис.Модуль.ДемоПроверка' in procs
    assert 'Справочник.Пользователи.МодульМенеджера.ИмяПользователя' in procs
    assert 'ОбщегоНазначения' not in procs and 'СкладСервер' not in procs


def test_unknown_library_is_error_with_known_list(pm):
    text = run(pm, 'search_metadata', query='Склады', library='НетТакой')
    assert text.startswith('Error: библиотека «НетТакой» не найдена')
    assert 'СП (СтандартныеПодсистемы)' in text and 'ДБ (БиблиотекаДемо)' in text
    # Основная конфигурация — не библиотека.
    assert run(pm, 'search_code', query=CALL, library='ДемоСБиблиотеками').startswith('Error:')


def test_semantic_search_items_and_filter(pm):
    data = semantic_search_payload(pm, {'project_id': 'p1', 'query': 'значение реквизита объекта'})
    by_module = {i['module_name']: i for i in data['items']}
    assert by_module['ОбщийМодуль.ОбщегоНазначения.Модуль']['library'] == 'СП'
    over = by_module['ОбщийМодуль.ОбщегоНазначенияПереопределяемый.Модуль']
    assert (over['library'], over['library_role']) == ('СП', 'override')
    assert by_module['ОбщийМодуль.СкладСервер.Модуль']['library'] == ''
    assert 'lib:СП (переопределяемый)' in semantic_search.format_text(data)

    data = semantic_search_payload(pm, {'project_id': 'p1', 'query': 'значение реквизита объекта',
                                        'library': 'none'})
    assert {i['module_name'] for i in data['items']} == {
        'ОбщийМодуль.ОбщегоНазначенияПереопределяемый.Модуль', 'ОбщийМодуль.СкладСервер.Модуль'}
    assert semantic_search_payload(pm, {'project_id': 'p1', 'query': 'x', 'library': 'НетТакой'}) \
        .startswith('Error:')


def test_default_ranking_unchanged_without_filter(pm):
    """Без параметра library порядок выдачи тот же, что и до пометок: пометка
    только добавляет поле."""
    engine = pm.get_search('p1')
    rows = engine.search_procedures(CALL)
    assert [r['module_name'] for r in rows] == sorted(r['module_name'] for r in rows)
    assert rows[0]['name'] == CALL


def test_project_without_libraries():
    with tempfile.TemporaryDirectory() as tmpdir:
        manager = ProjectManager(tmpdir)
        try:
            manager.create_project('p1', 'p1')
            manager.add_source('p1', 'main', 'Main',
                               xml_archive=zip_dir(Path(__file__).parent / 'fixtures' / 'xml_ru'),
                               xml_archive_filename='x.zip')
            manager.reindex('p1')
            assert 'Libraries' not in run(manager, 'get_index_status')
            assert 'libraries:' not in run(manager, 'list_sources')
            assert 'lib:' not in run(manager, 'search_code', query='Процедура')
            # none без библиотек — не ошибка, фильтр ничего не убирает.
            assert run(manager, 'search_code', query='Процедура', library='none') \
                == run(manager, 'search_code', query='Процедура')
            assert run(manager, 'search_code', query='Процедура', library='СП').startswith(
                'Error: в индексе проекта нет встроенных библиотек')
        finally:
            manager.close_all()
