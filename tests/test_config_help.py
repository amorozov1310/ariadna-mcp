"""
Инструмент config_help: поиск вопросом по встроенной справке объектов и форм, чтение
страницы по имени, обновление и удаление страниц при переиндексации.

Справка синтетическая, дописывается к копии фикстуры xml_meta_ru во временном каталоге.
"""

import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.core.cards import card_fts_query
from src.core.project_manager import ProjectManager
from src.mcp_server.tools import execute_tool
from tests.test_object_help import _zip

FIXTURES = Path(__file__).parent / 'fixtures'
DOC = 'Документ.РеализацияТоваров'


def _write(base: Path, text: str) -> None:
    (base / 'Ext' / 'Help').mkdir(parents=True, exist_ok=True)
    (base / 'Ext' / 'Help' / 'ru.html').write_text(f'<html><body>{text}</body></html>', encoding='utf-8')


@pytest.fixture
def project(tmp_path):
    dump = tmp_path / 'dump'
    shutil.copytree(FIXTURES / 'xml_meta_ru', dump)
    doc = dump / 'Documents' / 'РеализацияТоваров'
    form = 'ФормаДокумента'
    _write(doc, '<h1>Реализация товаров</h1><p>Отражает отгрузку покупателям.</p>')
    _write(doc / 'Forms' / form, '<h1>Заполнение отгрузки</h1><p>Чтобы настроить расчёт скидки, '
                                 'нажмите кнопку Скидки.</p>')
    _write(dump / 'Catalogs' / 'Номенклатура', '<h1>Номенклатура</h1><p>Расчет остатков ведётся по складам.</p>')
    pm = ProjectManager(str(tmp_path / 'reg'))
    pm.create_project('p1', 'p1')
    pm.add_source('p1', 'main', 'Main', xml_archive=_zip(dump), xml_archive_filename='x.zip')
    pm.reindex('p1')
    try:
        yield pm, dump, form
    finally:
        pm.close_all()


def _ask(pm, query, **kw):
    return execute_tool(pm, 'config_help', {'project_id': 'p1', 'query': query, **kw})


def test_question_finds_form_page_with_and_without_yo(project):
    pm, _, form = project
    for question in ('как настроить расчёт скидки', 'как настроить расчет скидки'):
        text = _ask(pm, question)
        assert text.startswith(f'1. {DOC}.Форма.{form} — Заполнение отгрузки'), text
        assert 'похожие по отдельным словам' not in text


def test_partial_match_is_marked(project):
    pm, _, _ = project
    assert _ask(pm, 'расчет пособия').startswith('Страниц, где есть все слова вопроса, нет.')
    assert 'нет страниц по запросу' in _ask(pm, 'путевой лист')


def test_page_by_name(project):
    pm, _, form = project
    text = _ask(pm, 'Document.РеализацияТоваров')
    assert 'Отражает отгрузку покупателям.' in text and f'{DOC}.Форма.{form} — Заполнение отгрузки' in text
    text = _ask(pm, f'{DOC}.Форма.{form}')
    assert 'нажмите кнопку Скидки' in text


def test_paging(project):
    pm, _, _ = project
    first = _ask(pm, 'расчет', limit=1)
    assert 'offset=1' in first
    second = _ask(pm, 'расчет', limit=1, offset=1)
    assert second.startswith('2. ') and 'offset=2' not in second


def test_reindex_replaces_and_drops_pages(project):
    pm, dump, form = project
    help_dir = dump / 'Documents' / 'РеализацияТоваров' / 'Forms' / form / 'Ext' / 'Help'
    shutil.rmtree(help_dir)
    _write(dump / 'Catalogs' / 'Номенклатура', '<h1>Номенклатура</h1><p>Ведётся кладовщиком.</p>')
    pm.update_source('p1', 'main', xml_archive=_zip(dump), xml_archive_filename='x.zip')
    pm.reindex('p1')
    assert 'нет страниц' in _ask(pm, 'скидки')
    assert 'кладовщиком' in _ask(pm, 'Справочник.Номенклатура')


def test_no_help_in_index(project):
    pm, _, _ = project
    conn = pm.get_db('p1').conn
    conn.execute('DELETE FROM help_pages')
    conn.commit()
    assert conn.execute('SELECT count(*) FROM help_pages_fts').fetchone()[0] == 0
    assert 'нет встроенной справки' in _ask(pm, 'скидки')


def test_setting_up_is_not_construction():
    query = card_fts_query('как настроить вид расчёта')
    assert '"строи"' not in query and '"расче"' in query
