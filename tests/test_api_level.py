"""Назначение экспортных методов по областям модуля (src/core/api_level.py)."""

import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))
from fixture_zip import zip_dir

from src.core.api_level import ModuleLevels, _region_level
from src.core.project_manager import ProjectManager
from src.mcp_server.tools import execute_tool, semantic_search_payload

FIXTURE = Path(__file__).parent / 'fixtures' / 'xml_ru'

MODULE = '''#Область ПрограммныйИнтерфейс

// Возвращает демонстрационный признак.
Функция ДемоПризнакОткрытый() Экспорт
	Возврат 1;
КонецФункции

// Устарела. Следует использовать ДемоПризнакОткрытый.
Функция ДемоПризнакПрежний() Экспорт
	Возврат 1;
КонецФункции

#Область ДляВызоваИзДругихПодсистем
Функция ДемоПризнакПодсистемы() Экспорт
	Возврат 1;
КонецФункции
#КонецОбласти

#Область УстаревшиеПроцедурыИФункции
Функция ДемоПризнакСтарый() Экспорт
	Возврат 1;
КонецФункции
#КонецОбласти

#КонецОбласти

#Область СлужебныйПрограммныйИнтерфейс
Функция ДемоПризнак() Экспорт
	Возврат 1;
КонецФункции
#КонецОбласти

#Область СлужебныеПроцедурыИФункции
Функция ДемоПризнакВнутренний()
	Возврат 1;
КонецФункции
#КонецОбласти

Функция ДемоПризнакБезОбласти() Экспорт
	Возврат 1;
КонецФункции
'''


@pytest.fixture(scope='module')
def pm(tmp_path_factory):
    tmp = tmp_path_factory.mktemp('api')
    dump = tmp / 'dump'
    shutil.copytree(FIXTURE, dump)
    (dump / 'CommonModules' / 'ЦеныСервер' / 'Ext' / 'Module.bsl').write_text(MODULE, encoding='utf-8-sig')
    manager = ProjectManager(str(tmp / 'data'))
    manager.create_project('p1', 'p1')
    manager.add_source('p1', 'main', 'Main', xml_archive=zip_dir(dump), xml_archive_filename='x.zip')
    manager.reindex('p1')
    yield manager
    manager.close_all()


def run(pm, tool, **args) -> str:
    return execute_tool(pm, tool, {'project_id': 'p1', **args})


def line(text: str, name: str) -> str:
    return next(x for x in text.splitlines() if f'{name}(' in x)


@pytest.mark.parametrize('path, level', [
    ('ПрограммныйИнтерфейс', 'api'), ('Public', 'api'),
    ('ПрограммныйИнтерфейс/Печать', 'api'),
    ('ПрограммныйИнтерфейс/ДляВызоваИзДругихПодсистем/Прочее', 'subsystem'),
    ('ПрограммныйИнтерфейс/УстаревшиеПроцедурыИФункции', 'deprecated'),
    ('СлужебныйПрограммныйИнтерфейс', 'internal'), ('Private', 'internal'),
    ('СлужебныйПрограммныйИнтерфейс/ДляВызоваИзДругихПодсистем', 'internal'),
    ('СлужебныеПроцедурыИФункции/ПрограммныйИнтерфейсОтчета', 'internal'),
    ('СлужебныйПрограммныйнтерфейс', 'internal'),
    ('Локальная/ПрограммныйИнтерфейс', 'api'),
    ('СобытияФормы', ''), ('', ''),
])
def test_region_level(path, level):
    assert _region_level(path) == level


def test_missing_text_and_bad_line():
    assert ModuleLevels(None).level(1) == ''
    assert ModuleLevels(MODULE).level(0) == '' and ModuleLevels(MODULE).level(10_000) == ''


@pytest.mark.parametrize('tool, args', [
    ('search_procedures', {'query': 'ДемоПризнак'}),
    ('get_module_outline', {'module_name': 'ЦеныСервер'}),
])
def test_labels_in_lists(pm, tool, args):
    text = run(pm, tool, **args)
    assert line(text, 'ДемоПризнакОткрытый').endswith('[программный интерфейс]')
    assert line(text, 'ДемоПризнакПрежний').endswith('[устаревший]')
    assert line(text, 'ДемоПризнакСтарый').endswith('[устаревший]')
    assert line(text, 'ДемоПризнакПодсистемы').endswith('[для других подсистем]')
    assert line(text, 'ДемоПризнак').endswith('[служебный]')
    for unmarked in ('ДемоПризнакВнутренний', 'ДемоПризнакБезОбласти'):
        assert not any(x in line(text, unmarked) for x in ('служебн', 'интерфейс', 'устаревш', 'подсистем'))


def test_api_only(pm):
    """Точное, но служебное имя не занимает место; страница и offset считаются после отбора."""
    text = run(pm, 'search_procedures', query='ДемоПризнак', api_only=True)
    assert 'Found 1 procedure(s)' in text and 'ДемоПризнакОткрытый' in text
    assert 'No further results' in run(pm, 'search_procedures', query='ДемоПризнак', api_only=True, offset=1)
    assert 'No procedures found' in run(pm, 'search_procedures', query='ДемоПризнакВнутренний', api_only=True)


def test_api_only_pages_cover_everything(pm):
    engine = pm.get_search('p1')
    whole = engine.search_procedures('', api_only=True, limit=100)
    paged = [r for n in range(len(whole)) for r in engine.search_procedures('', api_only=True, limit=1, offset=n)]
    assert paged == whole and whole and 'module_id' not in whole[0]


def test_context_and_semantic(pm):
    text = run(pm, 'get_procedure_context', module_name='ЦеныСервер', procedure_name='ДемоПризнак')
    assert 'Назначение: служебный' in text and 'api_only=true' in text
    text = run(pm, 'get_procedure_context', module_name='ЦеныСервер', procedure_name='ДемоПризнакОткрытый')
    assert 'Назначение: программный интерфейс\n' in text
    text = run(pm, 'get_procedure_context', module_name='ЦеныСервер', procedure_name='ДемоПризнакВнутренний')
    assert 'Назначение' not in text
    items = semantic_search_payload(pm, {'project_id': 'p1', 'query': 'ДемоПризнакОткрытый'})['items']
    assert items[0]['api_level'] == 'api'
