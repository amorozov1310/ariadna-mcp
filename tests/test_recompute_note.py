"""
Пометка «граф/индекс пересчитывается» в ответах графа и поиска.

Индекс обновляется на месте: во время переиндексации у переразобранных
модулей рёбер графа ещё нет, а текст модулей пишется партиями. Агент должен
видеть, что ответ может быть неполным, а не делать вывод «никто не вызывает».
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from fixture_zip import zip_dir
from src.core.project_manager import ProjectManager
from src.mcp_server.tools import (GRAPH_RECOMPUTING_NOTE, INDEX_FAILED_NOTE, INDEX_RECOMPUTING_NOTE,
                                  NOT_INDEXED_NOTE, execute_tool)

FIXTURES = Path(__file__).parent / 'fixtures'

CALLS = {
    'get_call_tree': {'procedure_name': 'РассчитатьЦену', 'module_name': 'СкидкиСервер',
                      'direction': 'up'},
    'get_procedure_context': {'procedure_name': 'РассчитатьЦену', 'module_name': 'СкидкиСервер'},
    'find_broken_calls': {},
    'search_code': {'query': 'РассчитатьЦену'},
}
GRAPH_TOOLS = ('get_call_tree', 'get_procedure_context', 'find_broken_calls')


@pytest.fixture(scope='module')
def pm(tmp_path_factory):
    pm = ProjectManager(str(tmp_path_factory.mktemp('data')))
    pm.create_project('p1', 'p1')
    pm.add_source('p1', 'main', 'Основная', xml_archive=zip_dir(FIXTURES / 'xml_ru'),
                  xml_archive_filename='x.zip')
    pm.reindex('p1')
    yield pm
    pm.close_all()


def _answers(pm) -> dict:
    return {tool: execute_tool(pm, tool, {'project_id': 'p1', **args})
            for tool, args in CALLS.items()}


def _set_dirty(pm, dirty: bool):
    db = pm.get_db('p1')
    db.conn.execute("UPDATE graph_state SET dirty = ? WHERE id = 1", (int(dirty),))
    db.conn.commit()


def test_no_note_on_ready_index(pm):
    for tool, text in _answers(pm).items():
        assert not text.startswith('Error'), (tool, text)
        assert 'пересчитывается' not in text, (tool, text)


def test_graph_dirty_marks_graph_tools_only(pm):
    _set_dirty(pm, True)
    try:
        answers = _answers(pm)
    finally:
        _set_dirty(pm, False)
    for tool in GRAPH_TOOLS:
        assert answers[tool].endswith('\n' + GRAPH_RECOMPUTING_NOTE), (tool, answers[tool])
    # Текстовый поиск граф не читает.
    assert 'пересчитывается' not in answers['search_code']


def test_indexing_status_marks_all(pm):
    project = pm.get_project('p1')
    previous = project.status
    project.status = 'indexing'
    try:
        answers = _answers(pm)
    finally:
        project.status = previous
    for tool in GRAPH_TOOLS:
        assert answers[tool].endswith('\n' + GRAPH_RECOMPUTING_NOTE), (tool, answers[tool])
    assert answers['search_code'].endswith('\n' + INDEX_RECOMPUTING_NOTE)


def test_error_answers_stay_errors(pm):
    _set_dirty(pm, True)
    try:
        text = execute_tool(pm, 'get_call_tree', {'project_id': 'p1', 'procedure_name': 'X',
                                                  'direction': 'sideways'})
    finally:
        _set_dirty(pm, False)
    assert text == "Error: direction must be 'down' or 'up'"


# Пустые ответы: при недостроенном индексе «не найдено» — не доказательство.
ABSENT_CALLS = {
    'search_metadata': {'query': 'Жщжщ'},
    'search_procedures': {'query': 'Жщжщ'},
    'search_attributes': {'query': 'Жщжщ'},
    'search_code': {'query': 'Жщжщ'},
    'find_references': {'object_name': 'Справочник.Жщжщ'},
    'get_object_details': {'full_name': 'Справочник.Жщжщ'},
    'get_module_outline': {'module_name': 'Жщжщ'},
    'get_procedure_code': {'module_name': 'Жщжщ', 'procedure_name': 'Жщжщ'},
}


def _absent(pm) -> dict:
    return {tool: execute_tool(pm, tool, {'project_id': 'p1', **args})
            for tool, args in ABSENT_CALLS.items()}


@pytest.mark.parametrize('status, note', [('indexing', INDEX_RECOMPUTING_NOTE), ('empty', NOT_INDEXED_NOTE),
                                          ('error', INDEX_FAILED_NOTE)])
def test_absent_answers_carry_index_state(pm, status, note):
    project = pm.get_project('p1')
    previous = project.status
    project.status = status
    try:
        answers = _absent(pm)
        found = execute_tool(pm, 'search_procedures', {'project_id': 'p1', 'query': 'РассчитатьЦену'})
    finally:
        project.status = previous
    for tool, text in answers.items():
        assert text.endswith('\n' + note) and text.count(note) == 1, (tool, text)
    assert note not in found    # найденное пометки не требует


def test_absent_answers_mention_unreadable_files(pm, monkeypatch):
    assert not [t for t, text in _absent(pm).items() if 'индекс' in text.splitlines()[-1]]
    monkeypatch.setattr(type(pm.get_db('p1')), 'unreadable_files', lambda self: [{}, {}])
    for tool, text in _absent(pm).items():
        assert 'индекс неполный — не прочитано файлов метаданных выгрузки: 2' in text, (tool, text)
