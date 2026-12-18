"""
search_code: пометка о поиске по началу слов; Web UI — схема ссылок на
объект без повторных обходов, с casefold и лимитом запросов.

Синтетика: модули BSL во временном каталоге и строки метаданных прямо в
таблицах индекса.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.core.indexer import Indexer
from src.core.project_manager import ProjectManager
from src.mcp_server.tools import SEARCH_CODE_PREFIX_NOTE, execute_tool

HOST = {'Host': '127.0.0.1:19878'}

MODULES = {
    'ЗапасыСервер': 'Процедура Пересчитать() Экспорт\n\tОстатки = 1;\nКонецПроцедуры\n',
    'СкладСервер': 'Процедура Провести() Экспорт\n\tТоварыНаСкладахОстатки = 2;\nКонецПроцедуры\n',
}


@pytest.fixture
def pm(tmp_path):
    manager = ProjectManager(str(tmp_path / 'data'))
    manager.create_project('p1', 'p1')
    xml = tmp_path / 'xml'
    for name, text in MODULES.items():
        module = xml / 'CommonModules' / name / 'Ext' / 'Module.bsl'
        module.parent.mkdir(parents=True)
        module.write_text(text, encoding='utf-8-sig')
    db = manager.get_db('p1')
    Indexer(db).index_bsl(str(xml), source_id='main', source_label='Main')
    try:
        yield manager
    finally:
        manager.close_all()


def _search(pm, query):
    return execute_tool(pm, 'search_code', {'project_id': 'p1', 'query': query})


def test_single_word_found_by_prefix_gets_note(pm):
    text = _search(pm, 'Остатки')
    assert 'ЗапасыСервер' in text and 'СкладСервер' not in text
    # Пометка — перед итоговой строкой, итог остаётся последним.
    assert text.splitlines()[-2] == SEARCH_CODE_PREFIX_NOTE.format(query='Остатки')
    assert text.splitlines()[-1].startswith('shown ')
    engine = pm.get_search('p1')
    assert engine.search_code_limited('Остатки').prefix_only is True


def test_no_note_when_not_a_single_word_or_found_by_scan(pm):
    # Не одно слово-идентификатор.
    assert 'начинающиеся' not in _search(pm, 'Остатки = 1')
    # По FTS не нашлось — резервный просмотр ищет подстроку, пометка лишняя.
    text = _search(pm, 'СкладахОстатки')
    assert 'СкладСервер' in text and 'начинающиеся' not in text
    assert pm.get_search('p1').search_code_limited('СкладахОстатки').prefix_only is False


# --- Схема ссылок на объект (Web UI) ---

def _add_object(conn, full_name: str, attrs: dict[str, str]) -> None:
    kind, name = full_name.split('.')
    cur = conn.execute(
        """INSERT INTO metadata_objects (source_id, name, full_name, kind, name_cf, full_name_cf)
           VALUES ('main', ?, ?, ?, ?, ?)""",
        (name, full_name, kind, name.casefold(), full_name.casefold()))
    for attr, type_desc in attrs.items():
        conn.execute(
            "INSERT INTO attributes (object_id, name, kind, type_desc, name_cf) VALUES (?, ?, 'Реквизит', ?, ?)",
            (cur.lastrowid, attr, type_desc, attr.casefold()))


@pytest.fixture
def refs_client(tmp_path):
    from fastapi.testclient import TestClient
    from src.web import app as app_module
    manager = ProjectManager(str(tmp_path / 'data'))
    manager.create_project('p1', 'p1')
    conn = manager.get_db('p1').conn
    conn.execute("INSERT INTO sources (id, label) VALUES ('main', 'Main')")
    # Номенклатура ← Заказ ← Возврат ← Номенклатура (цикл); Прайс ссылается на
    # НоменклатураПоставщиков — подстрока, а не ссылка на Номенклатуру;
    # тип у Склада в другом регистре — casefold.
    _add_object(conn, 'Справочник.Номенклатура', {'ПоследнийВозврат': 'ДокументСсылка.Возврат'})
    _add_object(conn, 'Справочник.НоменклатураПоставщиков', {})
    _add_object(conn, 'Документ.Заказ', {'Товар': 'СправочникСсылка.Номенклатура'})
    _add_object(conn, 'Документ.Возврат', {'Заказ': 'ДокументСсылка.Заказ, Строка(10)'})
    _add_object(conn, 'Документ.Прайс', {'Позиция': 'СправочникСсылка.НоменклатураПоставщиков'})
    _add_object(conn, 'Справочник.Склады', {'Номенклатура': 'справочникссылка.номенклатура'})
    for i in range(30):
        _add_object(conn, f'Документ.Ссылка{i:02d}', {'Заказ': 'ДокументСсылка.Заказ'})
    conn.execute("INSERT INTO metadata_fts(metadata_fts) VALUES('rebuild')")
    conn.commit()
    previous = app_module._pm
    app_module.set_pm(manager)
    try:
        yield TestClient(app_module.app, headers=HOST), manager
    finally:
        app_module.set_pm(previous)
        manager.close_all()


def _graph(client, depth):
    return client.get('/api/projects/p1/graph/references',
                      params={'object_name': 'Справочник.Номенклатура', 'depth': depth}).json()


def test_references_graph_exact_type_and_casefold(refs_client):
    client, _ = refs_client
    data = _graph(client, 1)
    names = {n['full_name'] for n in data['nodes']}
    assert names == {'Справочник.Номенклатура', 'Документ.Заказ', 'Справочник.Склады'}
    assert data['truncated'] is False


def test_references_graph_walks_each_object_once(refs_client):
    client, _ = refs_client
    data = _graph(client, 3)
    names = [n['full_name'] for n in data['nodes']]
    assert len(names) == len(set(names))
    assert {'Документ.Возврат', 'Документ.Ссылка00'} <= set(names)
    # Возврат ссылается на Заказ, Номенклатура — на Возврат: цикл не дублирует рёбра.
    pairs = [(e['from'], e['to'], e['label']) for e in data['edges']]
    assert len(pairs) == len(set(pairs))


def test_references_graph_query_budget(refs_client, monkeypatch):
    from src.web import routes_search
    client, _ = refs_client
    monkeypatch.setattr(routes_search, 'REF_GRAPH_MAX_QUERIES', 1)
    data = _graph(client, 3)
    assert data['truncated'] is True
    names = {n['full_name'] for n in data['nodes']}
    assert 'Документ.Заказ' in names and 'Документ.Ссылка00' not in names
