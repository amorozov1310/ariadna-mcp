"""check_code: проверка переданного кода по индексу, справке и анализатору."""

import io
import json
import zipfile
from pathlib import Path

import pytest

from src.core import bsl_analyzer, code_check
from src.core.project_manager import ProjectManager
from src.mcp_server.tools import execute_tool

FIXTURES = Path(__file__).parent / 'fixtures'


@pytest.fixture(scope='module')
def pm(tmp_path_factory):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as archive:
        for path in (FIXTURES / 'xml_ru').rglob('*'):
            if path.is_file():
                archive.write(path, path.relative_to(FIXTURES / 'xml_ru'))
    buf.seek(0)
    manager = ProjectManager(str(tmp_path_factory.mktemp('data')))
    manager.create_project('p1', 'p1')
    manager.add_source('p1', 'main', 'Main', xml_archive=buf, xml_archive_filename='x.zip')
    manager.reindex('p1')
    yield manager
    manager.close_all()


@pytest.fixture(autouse=True)
def no_analyzer(monkeypatch):
    monkeypatch.setattr(bsl_analyzer, 'find', lambda: None)


def check(pm, code, **args):
    return execute_tool(pm, 'check_code', {'code': code, **args})


def query(text):
    return 'Процедура А()\n\tЗапрос = Новый Запрос("' + text.replace('\n', '\n\t|') + '");\nКонецПроцедуры'


def test_common_module_methods(pm):
    result = check(pm, 'Процедура А()\n\tЦеныСервер.РасчитатьЦену(1);\nКонецПроцедуры')
    assert 'строка 2' in result and 'в общем модуле нет такого метода' in result and 'рассчитатьцену' in result
    assert 'Ошибки — 0' in check(pm, 'Процедура А()\n\tЦеныСервер.РассчитатьЦену(1);\nКонецПроцедуры')
    # Локальная переменная с именем модуля — не модуль.
    assert 'Ошибки — 0' in check(pm, 'Процедура А(ЦеныСервер)\n\tЦеныСервер.Нет();\nКонецПроцедуры')


def test_metadata_names_in_code(pm):
    result = check(pm, 'Процедура А()\n\tБ = Справочники.Номенклатур;\nКонецПроцедуры')
    assert 'В конфигурации нет Справочник.Номенклатур. Похожие: Справочник.Номенклатура' in result
    assert 'Ошибки — 0' in check(pm, 'Процедура А()\n\tБ = Справочники.Номенклатура;\nКонецПроцедуры')


def test_query_tables_and_fields(pm):
    good = 'ВЫБРАТЬ\n\tТ.Ссылка КАК Ссылка,\n\tТ.Код\nИЗ\n\tСправочник.Номенклатура КАК Т\nУПОРЯДОЧИТЬ ПО\n\tСсылка'
    assert 'Ошибки — 0' in check(pm, query(good))
    result = check(pm, query(good.replace('Т.Код', 'Т.НетПоля')))
    assert 'строка 4: В запросе: у Справочник.Номенклатура нет поля НетПоля' in result
    result = check(pm, query(good.replace('Справочник.Номенклатура', 'Справочник.НетТакого')))
    assert 'строка 6: В запросе: в конфигурации нет Справочник.НетТакого' in result
    result = check(pm, query(good.replace('Справочник.Номенклатура', 'Справочник.Номенклатура.НетЧасти')))
    assert 'нет таблицы НетЧасти' in result


@pytest.mark.parametrize('text', [
    # Временная таблица и вложенный запрос: состав полей неизвестен.
    'ВЫБРАТЬ В.Любое ИЗ ВТДанные КАК В',
    'ВЫБРАТЬ В.Любое ИЗ (ВЫБРАТЬ Т.Ссылка КАК Любое ИЗ Справочник.Номенклатура КАК Т) КАК В',
    # Один псевдоним у разных таблиц пакета.
    'ВЫБРАТЬ Т.Код ПОМЕСТИТЬ В ИЗ Справочник.Номенклатура КАК Т;\nВЫБРАТЬ Т.Любое ИЗ В КАК Т',
    # Строковая константа внутри запроса — не поле.
    'ВЫБРАТЬ Т.Ссылка ИЗ Справочник.Номенклатура КАК Т ГДЕ Т.Код = ""Т.НетПоля""',
])
def test_doubt_is_not_an_error(pm, text): assert 'Ошибки — 0' in check(pm, query(text))


def test_name_assembled_from_parts_is_not_checked(pm):
    code = ('Процедура А(Имя)\n\tТекст = "ВЫБРАТЬ Т.Ссылка ИЗ Справочник.ИмяТаблицы КАК Т";\n'
            '\tТекст = СтрЗаменить(Текст, "ИмяТаблицы", Имя);\n\tДругой = "ВЫБРАТЬ Т.Ссылка ИЗ Справочник." + Имя + " КАК Т";\nКонецПроцедуры')
    assert 'Ошибки — 0' in check(pm, code)


def test_honest_about_what_was_not_checked(pm):
    result = check(pm, 'Процедура А()\nКонецПроцедуры')
    assert 'НЕ проверено:' in result and 'анализатор кода не установлен' in result
    assert 'методы платформы: справка не загружена' in result and 'Код не выполнялся' in result


def test_bad_arguments(pm):
    assert check(pm, '  ').startswith('Error')
    assert check(pm, 'А = 1;', module_name='НетТакогоМодуля').startswith('Error')
    assert check(pm, 'А' * (code_check.MAX_CODE + 1)).startswith('Error')
    assert 'модуль ' in check(pm, 'Процедура А()\nКонецПроцедуры', module_name='ЦеныСервер')


def _event(*items, failed=0):
    return '\n'.join(['WARN не JSON', json.dumps({'type': 'file', 'diagnostics': [
        {'code': c, 'message': c, 'start_line': n} for c, n in items]}), json.dumps({'type': 'done', 'failed_files': failed})])


def test_analyzer_output_keeps_only_useful_codes():
    found, reason = bsl_analyzer._parse(_event(('ParseError', 3), ('CreateQueryInCycle', 1), ('MagicNumber', 2)))
    assert found == [(2, 'warning', 'CreateQueryInCycle [CreateQueryInCycle]'), (4, 'error', 'ParseError [ParseError]')]
    assert not reason
    assert bsl_analyzer._parse(_event(failed=1))[0] is None and bsl_analyzer._parse('')[0] is None


def test_analyzer_failure_is_reported(pm, monkeypatch):
    monkeypatch.setattr(bsl_analyzer, 'find', lambda: 'нет-такой-программы')
    assert 'НЕ проверено: синтаксис и опасные приёмы: анализатор не запустился' in check(pm, 'А = 1;')


def test_real_analyzer(pm, monkeypatch):
    monkeypatch.undo()
    if bsl_analyzer.find() is None:
        pytest.skip('bsl-analyzer не установлен')
    result = check(pm, 'Процедура А()\n\tЕсли Истина Тогда\n\t\tБ = 1;\nКонецПроцедуры')
    assert '[ParseError]' in result and 'Проверено: синтаксис' in result
