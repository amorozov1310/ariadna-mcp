"""
Удаление источника: граф вызовов пересчитывается сразу, сбой очистки
индекса не глотается.

Раньше _wipe_source_index подавлял любое исключение, а _clear_source_data
только помечал граф устаревшим. Вызов основной конфигурации, который
разрешался в процедуру расширения (расширения предпочитаются), после
удаления расширения оставался без ребра до следующего reindex. А при сбое
очистки (БД занята, диск) источник пропадал из реестра, но его строки
оставались в индексе и находились поиском.

Выгрузки — синтетические фикстуры xml_ru и xml_ru_ext, скопированные во
временный каталог.
"""

import shutil
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.core.project_manager import ProjectManager, SourceIndexCleanupError
from src.mcp_server.tools import execute_tool

FIXTURES = Path(__file__).parent / 'fixtures'

# В модуле расширения — процедура с тем же именем, что у вызываемой из
# основной конфигурации: resolve_calls предпочитает расширение.
EXT_SAME_NAME = """

Процедура ПриСозданииНаСервере(Форма, Отказ, СтандартнаяОбработка) Экспорт
КонецПроцедуры
"""


def _edge_target(conn) -> str | None:
    """Источник процедуры, в которую разрешён вызов
    ФормыДокументовВнутренний.ПриСозданииНаСервере → ФормыДокументовБазовый.ПриСозданииНаСервере."""
    row = conn.execute(
        """SELECT me.source_id FROM calls c
           JOIN procedures pc ON pc.id = c.caller_id
           JOIN modules mc ON mc.id = pc.module_id
           JOIN calls_resolved cr ON cr.call_id = c.id
           JOIN procedures pe ON pe.id = cr.callee_id
           JOIN modules me ON me.id = pe.module_id
           WHERE mc.name = 'ОбщийМодуль.ФормыДокументовВнутренний.Модуль'
             AND pc.name = 'ПриСозданииНаСервере'
             AND pe.name = 'ПриСозданииНаСервере'""").fetchone()
    return row[0] if row else None


@pytest.fixture
def pm():
    with tempfile.TemporaryDirectory() as tmpdir:
        manager = ProjectManager(tmpdir)
        manager.create_project('p1', 'p1')
        sources = Path(manager.projects_dir) / 'p1' / 'sources'
        shutil.copytree(FIXTURES / 'xml_ru', sources / 'main' / 'xml')
        shutil.copytree(FIXTURES / 'xml_ru_ext', sources / 'ext' / 'xml')
        module = sources / 'ext' / 'xml' / 'CommonModules' / 'ФормыДокументовБазовый' / 'Ext' / 'Module.bsl'
        module.write_text(module.read_text(encoding='utf-8-sig') + EXT_SAME_NAME, encoding='utf-8-sig')
        manager.add_source('p1', 'main', 'Main')
        manager.add_source('p1', 'ext', 'Ext', source_type='extension')
        manager.reindex('p1')
        try:
            yield manager
        finally:
            manager.close_all()


def test_remove_extension_recomputes_graph(pm):
    conn = pm.get_db('p1').conn
    assert _edge_target(conn) == 'ext', 'фикстура: вызов разрешён в расширение'

    pm.remove_source('p1', 'ext')

    conn = pm.get_db('p1').conn
    assert _edge_target(conn) == 'main', 'после удаления расширения — в основную процедуру'
    assert conn.execute("SELECT dirty FROM graph_state WHERE id = 1").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM modules WHERE source_id='ext'").fetchone()[0] == 0
    tree = execute_tool(pm, 'get_call_tree', {
        'project_id': 'p1', 'procedure_name': 'ПриСозданииНаСервере',
        'module_name': 'ФормыДокументовБазовый', 'direction': 'up'})
    assert 'ФормыДокументовВнутренний' in tree and '@Ext' not in tree


def test_cleanup_failure_keeps_source_in_registry(pm, monkeypatch):
    def broken(self, db, source_id):
        raise OSError('диск недоступен')

    monkeypatch.setattr(ProjectManager, '_clear_source_data', broken)
    with pytest.raises(SourceIndexCleanupError):
        pm.remove_source('p1', 'ext')
    assert [s.id for s in pm.get_project('p1').sources] == ['main', 'ext']
    assert (Path(pm.projects_dir) / 'p1' / 'sources' / 'ext' / 'xml').exists()

    text = execute_tool(pm, 'remove_source', {'project_id': 'p1', 'source_id': 'ext', 'confirm': True})
    assert text.startswith('Error:') and 'повторите удаление' in text, text
    assert [s.id for s in pm.get_project('p1').sources] == ['main', 'ext']

    # Причина устранена — повторное удаление проходит.
    monkeypatch.undo()
    pm.remove_source('p1', 'ext')
    assert [s.id for s in pm.get_project('p1').sources] == ['main']
    assert pm.get_db('p1').conn.execute(
        "SELECT COUNT(*) FROM modules WHERE source_id='ext'").fetchone()[0] == 0


def test_project_without_index_removes_source(tmp_path):
    pm = ProjectManager(str(tmp_path))
    try:
        pm.create_project('p1', 'p1')
        shutil.copytree(FIXTURES / 'xml_ru', Path(pm.projects_dir) / 'p1' / 'sources' / 'main' / 'xml')
        pm.add_source('p1', 'main', 'Main')
        assert not pm._index_path('p1').exists()
        pm.remove_source('p1', 'main')
        assert pm.get_project('p1').sources == []
    finally:
        pm.close_all()
