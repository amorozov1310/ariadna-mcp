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
from src.mcp_server.tools import (GRAPH_RECOMPUTING_NOTE, INDEX_RECOMPUTING_NOTE,
                                  execute_tool)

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
