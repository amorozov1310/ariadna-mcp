"""
Нечитаемый XML объекта — не удаление объекта.

Сценарий — reindex во время незавершённой выгрузки или по частично
скопированному архиву: файл объекта есть в Configuration.xml, но не
читается. Раньше объект пропадал из индекса вместе с модулями, процедурами
и вызовами (каскад), у общего модуля сбрасывались флаги (глобальный,
серверный) и терялись рёбра к его экспортам. Теперь прежние строки
остаются, а индекс помечается неполным.

Выгрузка — синтетическая фикстура xml_ru, скопированная во временный
каталог; повреждение делается в копии.
"""

import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.core.project_manager import ProjectManager
from src.mcp_server.tools import execute_tool

FIXTURES = Path(__file__).parent / 'fixtures'
HOST = {'Host': '127.0.0.1:19878'}

GLOBAL_MODULE_BSL = """Функция ГлобальнаяФункцияТест() Экспорт
	Возврат 1;
КонецФункции
"""
CALLER_BSL = """

Процедура ВызовГлобальнойТест() Экспорт
	Х = ГлобальнаяФункцияТест();
КонецПроцедуры
"""


def _snapshot(conn) -> dict:
    obj = conn.execute("SELECT id FROM metadata_objects WHERE full_name='Справочник.Склады'").fetchone()
    glob = conn.execute(
        """SELECT m.id, m.object_id, m.is_global, m.is_server FROM modules m
           WHERE m.name='ОбщийМодуль.ОбщегоНазначения.Модуль'""").fetchone()
    edge = conn.execute(
        """SELECT COUNT(*) FROM calls_resolved cr
           JOIN calls c ON c.id = cr.call_id
           JOIN procedures caller ON caller.id = c.caller_id
           JOIN procedures callee ON callee.id = cr.callee_id
           WHERE caller.name='ВызовГлобальнойТест' AND callee.name='ГлобальнаяФункцияТест'""").fetchone()[0]
    return {
        'object_id': obj[0] if obj else None,
        'attributes': conn.execute("SELECT COUNT(*) FROM attributes WHERE object_id=?",
                                   (obj[0] if obj else -1,)).fetchone()[0],
        'forms': conn.execute("SELECT COUNT(*) FROM forms WHERE object_id=?",
                              (obj[0] if obj else -1,)).fetchone()[0],
        'object_modules': conn.execute("SELECT COUNT(*) FROM modules WHERE object_id=?",
                                       (obj[0] if obj else -1,)).fetchone()[0],
        'global_module': tuple(glob) if glob else None,
        'edge': edge,
    }


def test_unreadable_object_xml_keeps_previous_rows():
    from fastapi.testclient import TestClient
    from src.web import app as app_module

    with tempfile.TemporaryDirectory() as tmpdir:
        pm = ProjectManager(tmpdir)
        pm.create_project('p1', 'p1')
        xml = Path(pm.projects_dir) / 'p1' / 'sources' / 'main' / 'xml'
        shutil.copytree(FIXTURES / 'xml_ru', xml)
        (xml / 'CommonModules' / 'ОбщегоНазначения' / 'Ext').mkdir(parents=True)
        (xml / 'CommonModules' / 'ОбщегоНазначения' / 'Ext' / 'Module.bsl').write_text(
            GLOBAL_MODULE_BSL, encoding='utf-8-sig')
        caller = xml / 'CommonModules' / 'ЦеныСервер' / 'Ext' / 'Module.bsl'
        caller.write_text(caller.read_text(encoding='utf-8-sig') + CALLER_BSL, encoding='utf-8-sig')
        pm.add_source('p1', 'main', 'Main')
        previous = app_module._pm
        app_module.set_pm(pm)
        try:
            pm.reindex('p1')
            conn = pm.get_db('p1').conn
            before = _snapshot(conn)
            assert before['object_id'] and before['attributes'] and before['forms']
            assert before['object_modules'] > 0
            assert before['global_module'][2] == 1, 'фикстура: ОбщегоНазначения — глобальный'
            assert before['edge'] == 1
            assert 'Incomplete' not in execute_tool(pm, 'get_index_status', {'project_id': 'p1'})

            catalog = xml / 'Catalogs' / 'Склады.xml'
            common = xml / 'CommonModules' / 'ОбщегоНазначения.xml'
            originals = {p: p.read_bytes() for p in (catalog, common)}
            catalog.write_text('<?xml version="1.0"?><MetaDataObject><Catalog>', encoding='utf-8')
            common.write_bytes(originals[common][:len(originals[common]) // 2])

            pm.reindex('p1')
            conn = pm.get_db('p1').conn
            assert _snapshot(conn) == before
            rows = pm.get_db('p1').unreadable_files()
            assert [(r['full_name'], r['path']) for r in rows] == [
                ('ОбщийМодуль.ОбщегоНазначения', 'CommonModules/ОбщегоНазначения.xml'),
                ('Справочник.Склады', 'Catalogs/Склады.xml'),
            ]

            status = execute_tool(pm, 'get_index_status', {'project_id': 'p1'})
            assert 'Incomplete: индекс неполный' in status and 'выгрузки: 2' in status
            diag = execute_tool(pm, 'diagnose_index', {'project_id': 'p1'})
            assert 'Catalogs/Склады.xml' in diag and 'CommonModules/ОбщегоНазначения.xml' in diag
            assert 'Index is complete' not in diag
            details = execute_tool(pm, 'get_object_details',
                                   {'project_id': 'p1', 'full_name': 'Справочник.Склады'})
            assert not details.startswith('Error') and 'Склады' in details

            page = TestClient(app_module.app, headers=HOST).get('/projects/p1').text
            assert 'Индекс неполный' in page and 'Catalogs/Склады.xml' in page

            # Выгрузку починили — пометка уходит, объект на месте.
            for path, data in originals.items():
                path.write_bytes(data)
            pm.reindex('p1')
            conn = pm.get_db('p1').conn
            assert _snapshot(conn) == before
            assert pm.get_db('p1').unreadable_files() == []
            assert 'Incomplete' not in execute_tool(pm, 'get_index_status', {'project_id': 'p1'})
            page = TestClient(app_module.app, headers=HOST).get('/projects/p1').text
            assert 'Индекс неполный' not in page
        finally:
            app_module.set_pm(previous)
            pm.close_all()


def test_removed_object_is_still_deleted():
    """Объект, которого больше нет в Configuration.xml, по-прежнему
    удаляется: сохраняются только нечитаемые."""
    with tempfile.TemporaryDirectory() as tmpdir:
        pm = ProjectManager(tmpdir)
        pm.create_project('p1', 'p1')
        xml = Path(pm.projects_dir) / 'p1' / 'sources' / 'main' / 'xml'
        shutil.copytree(FIXTURES / 'xml_ru', xml)
        pm.add_source('p1', 'main', 'Main')
        try:
            pm.reindex('p1')
            conf = xml / 'Configuration.xml'
            text = conf.read_text(encoding='utf-8-sig')
            assert '<Catalog>Валюты</Catalog>' in text
            conf.write_text(text.replace('<Catalog>Валюты</Catalog>', ''), encoding='utf-8-sig')
            pm.reindex('p1')
            conn = pm.get_db('p1').conn
            assert conn.execute("SELECT COUNT(*) FROM metadata_objects "
                                "WHERE full_name='Справочник.Валюты'").fetchone()[0] == 0
            assert pm.get_db('p1').unreadable_files() == []
        finally:
            pm.close_all()
