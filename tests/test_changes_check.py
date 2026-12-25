"""check_changes: замечания только к доработкам, без типового кода."""

import re
import shutil
from pathlib import Path

import pytest

from src.core import bsl_analyzer, changes_check
from src.core.project_manager import ProjectManager
from src.mcp_server.tools import execute_tool

XML = Path(__file__).parent / 'fixtures' / 'xml_ru'
PRICES = 'CommonModules/ЦеныСервер/Ext/Module.bsl'
OLD = '\nПроцедура Старая()\n\tБ = Справочники.НетВТиповой;\n\tА = А;\nКонецПроцедуры\n'
RULE = {'SelfAssign': r'^\s*(\w+) = \1;', 'UninitializedLocalVariable': r'Возврат'}


def fake_analyzer(calls):
    """Замена анализатора: правило срабатывает по строке текста."""
    def analyze_many(texts, path):
        calls.append(sorted(texts))
        return {key: [(n, code, code) for n, line in enumerate(text.split('\n'), 1)
                      for code, rx in RULE.items() if re.search(rx, line)] for key, text in texts.items()}, ''
    return analyze_many


@pytest.fixture
def calls(monkeypatch):
    calls = []
    monkeypatch.setattr(bsl_analyzer, 'find', lambda: 'analyzer')
    monkeypatch.setattr(bsl_analyzer, 'analyze_many', fake_analyzer(calls))
    return calls


def add(pm, project, source, extra):
    target = pm.projects_dir / project / 'sources' / source / 'xml'
    shutil.copytree(XML, target)
    module = target / PRICES
    module.write_text(module.read_text(encoding='utf-8-sig') + extra, encoding='utf-8-sig')
    pm.add_source(project, source, source)


@pytest.fixture
def pm(tmp_path, calls):
    manager = ProjectManager(str(tmp_path / 'data'))
    manager.create_project('typical', 'typical')
    add(manager, 'typical', 'main', OLD)
    manager.create_project('own', 'own')
    # Старая процедура изменена: добавлена одна строка, прежние замечания — типовые.
    add(manager, 'own', 'main', OLD.replace('\tА = А;', '\tА = А;\n\tВ = В;')
        + '\nПроцедура Новая()\n\tБ = Справочники.НетИУНас;\nКонецПроцедуры\n')
    manager.reindex('typical')
    manager.reindex('own')
    yield manager
    manager.close_all()


def check(pm, **args):
    return execute_tool(pm, 'check_changes', {'project_id': 'own', **args})


def test_only_changed_procedures_and_new_findings(pm):
    pm.set_base_project('own', 'typical')
    result = check(pm)
    assert 'Ошибки — 1, предупреждения — 1' in result
    assert 'по базе «typical» отобрано изменённых и новых процедур — 2' in result
    assert 'Новая, строка' in result and 'НетИУНас' in result
    assert 'Старая, строка' in result and 'присваивание переменной самой себе' in result
    assert 'НетВТиповой' not in result                      # замечание есть и в типовой
    assert 'UninitializedLocalVariable' not in result       # правило не входит в набор


def test_without_base_main_is_skipped_unless_all_code(pm, calls):
    result = check(pm)
    assert 'Ошибки — 0' in result and 'НЕ проверено — основная конфигурация' in result and 'all_code=true' in result
    assert calls == []
    result = check(pm, all_code=True)
    assert 'НетВТиповой' in result and 'НетИУНас' in result


def test_extensions_are_whole_and_vendor_patches_skipped(pm):
    add(pm, 'own', 'ext', OLD)
    add(pm, 'own', 'EF_00_1', OLD)
    pm.reindex('own')
    result = check(pm)
    assert '@ext' in result and '@EF_00_1' not in result and 'исправления поставщика (EF_…): 1' in result
    assert '@EF_00_1' in check(pm, source_id='EF_00_1')
    assert 'not found' in check(pm, source_id='нет')


def test_cache_paging_and_module_filter(pm, calls):
    pm.set_base_project('own', 'typical')
    first = check(pm, limit=1)
    assert 'use offset=1' in first
    assert 'присваивание' in check(pm, limit=1, offset=1)
    assert len(calls) == 2                                  # доработки и типовая, вторая страница — из кэша
    assert 'Ошибки — 0, предупреждения — 0' in check(pm, module_name='НетТакогоМодуля')


def test_no_analyzer_still_checks_names(pm, monkeypatch):
    monkeypatch.setattr(bsl_analyzer, 'find', lambda: None)
    result = check(pm, all_code=True)
    assert 'анализатор кода не установлен' in result and 'НетИУНас' in result


def test_token_without_base_is_refused(pm):
    pm.set_base_project('own', 'typical')
    denied = execute_tool(pm, 'check_changes', {'project_id': 'own'}, allowed_projects=frozenset({'own'}))
    assert denied.startswith('Error') and 'typical' not in denied


def module(text, *procedures):
    return changes_check._Module(1, 'main', 'М', text, list(procedures))


@pytest.mark.parametrize('code,message,line,params,kept', [
    ('LatinAndCyrillicSymbolInWord', "слово 'Cотрудник'", 'Cотрудник = 1;', '', True),
    ('LatinAndCyrillicSymbolInWord', "слово 'httpОтвет'", 'httpОтвет = 1;', '', False),
    ('MissingCodeTryCatchEx', 'Отсутствует код в блоке исключения', 'Исключение', '', True),
    ('MissingCodeTryCatchEx', 'Блок исключения молча подавляет ошибку', 'Исключение', '', False),
    ('TimeoutsInExternalResources', 'Timeout', 'С = Новый HTTPСоединение("a");', '', True),
    ('TimeoutsInExternalResources', 'Timeout', 'С = Новый ИнтернетПочтовыйПрофиль;', '', False),
    ('UsingCancelParameter', 'Отказ', 'Отказ = Ложь;', 'Отказ', False),
    ('CreateQueryInCycle', 'цикл', 'Запрос.Выполнить();', '', True),
    ('CreateQueryInCycle', 'цикл', 'ПостроительОтчета.Выполнить();', '', False),
    ('BeginTransactionBeforeTryCatch', 'Попытка', 'НачатьТранзакцию();', '', True),
    ('BeginTransactionBeforeTryCatch', 'Попытка', 'НачатьТранзакцию();\n\nА = 1;\nПопытка', '', False),
    ('PairingBrokenTransaction', 'пара', 'НачатьТранзакцию(); ОтменитьТранзакцию();', '', False),
    ('PairingBrokenTransaction', 'пара', 'НачатьТранзакцию();', '', True),
    ('PairingBrokenTransaction', 'пара', 'НачатьТранзакцию(); ЗафиксироватьТранзакцию();', '', False),
    ('PairingBrokenTransaction', 'пара', 'ОтменитьТранзакцию();', '', False),
    ('ParseError', 'Неожиданный токен', '#Область Текст', '', False),
    ('ParseError', 'Неожиданный токен', 'А = ;', '', True),
])
def test_noise_filters(code, message, line, params, kept):
    m = module(f'Процедура А({params})\n{line}\nКонецПроцедуры', ('А', 1, 3, params))
    assert bool(changes_check._rules(m, [(2, code, message)])) is kept


def test_transaction_closed_by_another_procedure():
    m = module('Процедура А()\nНачатьТранзакцию();\nКонецПроцедуры\nПроцедура Б()\nЗафиксироватьТранзакцию();\nКонецПроцедуры',
               ('А', 1, 3, ''), ('Б', 4, 6, ''))
    assert not changes_check._rules(m, [(2, 'PairingBrokenTransaction', 'пара')])
