"""
Протокол записи реестра (docs/adr/0004-registry-write-protocol.md).

R1: единственный писатель на каталог data/ — межпроцессный замок на всё время
жизни процесса; второй процесс — только чтение (одна строка в лог, атрибут
менеджера, баннер Web UI, отказ записи, файл реестра не меняется). R2: кэш —
записанный снимок. R3: файл реестра не читается — запись отклоняется, файл не
пересоздаётся, кэш не обнуляется. R5: порядок замков «реестр → файловый».
R6: один код 409 и один текст отказа на всех маршрутах записи Web UI и MCP.
R7: сбой записи — кэш откатывается. R9: проект находится по ID без учёта
регистра, в ответах и ссылках — каноническое написание. R10: копия индекса
публикуется только при совпадении размера с источником. R11: ожидание фоновых
отчётных записей при удалении и фоновых потоков при закрытии ограничено.
R12: нет молчаливого успеха — применено и подтверждено или отклонено с кодом.
R4: повреждённый projects.json — одна карантинная копия на процесс, записи
отклоняются единым текстом R6, состояние сообщается явно (баннер Web UI,
isError MCP), чтение работает на последнем валидном состоянии или сообщает,
что реестр не читается.
"""

import json
import multiprocessing
import os
import re
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.core import platform_check
from src.core import project_manager as pm_module
from src.core.fs_safety import RemovalResult
from src.core.project_manager import (ProjectFilesNotRemovedError, ProjectManager,
                                      RegistryWriteBlocked, REGISTRY_WRITE_BLOCKED_TEXT)
from src.mcp_server.tools import execute_tool

FIXTURES = Path(__file__).parent / 'fixtures'


# ─────────────────────────────── R1: владение ──────────────────────────────

def _child_probe(data_dir, result):
    """Второй процесс на том же data_dir: только чтение, записи отклоняются."""
    pm = ProjectManager(data_dir)
    state = {'readonly': pm.registry_readonly,
             'reads': sorted(p.id for p in pm.list_projects())}
    try:
        pm.create_project('intruder', 'intruder')
        state['write'] = 'ok'
    except RegistryWriteBlocked:
        state['write'] = 'blocked'
    except Exception as exc:                    # pragma: no cover
        state['write'] = type(exc).__name__
    finally:
        pm.close_all()
    result.put(state)


def _child_writer(data_dir, result):
    """Процесс, запущенный после освобождения владения: пишет штатно."""
    pm = ProjectManager(data_dir)
    state = {'readonly': pm.registry_readonly}
    try:
        pm.create_project('second', 'second')
        state['write'] = 'ok'
    except Exception as exc:                    # pragma: no cover
        state['write'] = type(exc).__name__
    finally:
        pm.close_all()
    result.put(state)


def _run_child(target, data_dir, timeout=30):
    context = multiprocessing.get_context('spawn')
    result = context.Queue()
    child = context.Process(target=target, args=(str(data_dir), result))
    child.start()
    child.join(timeout)
    if child.is_alive():                        # pragma: no cover
        child.terminate()
        child.join(5)
        pytest.fail('дочерний процесс завис')
    assert child.exitcode == 0, child.exitcode
    return result.get(timeout=5)


def test_second_process_is_readonly_and_registry_unchanged(tmp_path):
    pm = ProjectManager(str(tmp_path))
    pm.create_project('base', 'base')
    before = pm.registry_path.read_bytes()

    state = _run_child(_child_probe, tmp_path)
    assert state['readonly'] is True
    assert state['reads'] == ['base']           # чтение работает
    assert state['write'] == 'blocked'          # запись отклонена
    # Файл реестра побайтово не изменился.
    assert pm.registry_path.read_bytes() == before
    assert [p.id for p in pm.list_projects()] == ['base']
    pm.close_all()


def test_second_process_writes_after_ownership_released(tmp_path):
    pm = ProjectManager(str(tmp_path))
    pm.create_project('base', 'base')
    pm.close_all()                              # владение освобождено

    state = _run_child(_child_writer, tmp_path)
    assert state['readonly'] is False
    assert state['write'] == 'ok'
    fresh = ProjectManager(str(tmp_path))
    try:
        assert sorted(p.id for p in fresh.list_projects()) == ['base', 'second']
    finally:
        fresh.close_all()


def test_second_manager_in_same_process_shares_lock(tmp_path):
    """Несколько ProjectManager одного процесса — один владелец: второй
    менеджер не уходит в режим только чтения."""
    pm1 = ProjectManager(str(tmp_path))
    pm2 = ProjectManager(str(tmp_path))
    try:
        assert pm2.registry_readonly is False
        pm1.create_project('p1', 'p1')
        pm2.create_project('p2', 'p2')
        assert sorted(p.id for p in pm1.list_projects()) == ['p1', 'p2']
    finally:
        pm1.close_all()
        pm2.close_all()


def test_mcp_reindex_on_readonly_creates_no_index(tmp_path):
    """R1/R6: отклонённый reindex процесса-читателя не должен создавать
    index.db — проверка права записи идёт до любого открытия БД."""
    pm = _readonly_pm_with_project(tmp_path)
    index_path = tmp_path / 'projects' / 'p' / 'index.db'
    assert not index_path.exists()
    text = execute_tool(pm, 'reindex', {'project_id': 'p'})
    assert text == f'Error: {REGISTRY_WRITE_BLOCKED_TEXT}'
    assert not index_path.exists(), 'отклонённый reindex создал index.db'
    pm.close_all()


def test_readonly_startup_logs_single_message(tmp_path, monkeypatch, caplog):
    """R1: переход в режим только чтения пишется в лог один раз, с причиной."""
    import logging

    if os.name == 'nt':
        import msvcrt

        def always_busy(fd, operation, length):
            raise OSError(13, 'lock conflict')

        monkeypatch.setattr(msvcrt, 'locking', always_busy)
    else:
        import fcntl

        def always_busy(fd, operation):
            raise BlockingIOError('lock conflict')

        monkeypatch.setattr(fcntl, 'flock', always_busy)

    with caplog.at_level(logging.ERROR, logger='ariadna'):
        pm = ProjectManager(str(tmp_path))
    lines = [r.getMessage() for r in caplog.records
             if REGISTRY_WRITE_BLOCKED_TEXT in (r.getMessage() or '')]
    assert len(lines) == 1, lines
    pm.close_all()


# ────────────────────── R2: кэш равен записанному снимку ────────────────────

def test_save_registry_cache_matches_written_snapshot(tmp_path):
    pm = ProjectManager(str(tmp_path))
    pm.create_project('a', 'A')
    pm.create_project('b', 'B')
    # «Внешний» писатель изменил запись b на диске, пока кэш держит старую.
    disk = json.loads(pm.registry_path.read_text(encoding='utf-8'))
    disk['projects']['b']['name'] = 'B-external'
    pm._write_registry_file(disk)
    st = pm.registry_path.stat()
    pm._registry_sig = (st.st_mtime_ns, st.st_size)   # кэш считается свежим

    project = pm.update_project('a', name='A2')

    # Кэш построен из записанного снимка: чужая правка b видна, своя — на месте.
    assert pm._registry['a'].name == 'A2'
    assert pm._registry['b'].name == 'B-external'
    # Собственная запись не пересоздаёт объект без необходимости.
    assert pm.get_project('a') is project
    assert pm.get_project('b').name == 'B-external'
    pm.close_all()


def test_update_project_keeps_fields_written_by_other_manager(tmp_path):
    """R2: при совпавших сигнатурах переименование одним менеджером не
    откатывает description, записанный другим менеджером того же процесса, —
    на диск попадают только поля этой операции."""
    pm = ProjectManager(str(tmp_path))
    other = ProjectManager(str(tmp_path))
    try:
        pm.create_project('p', 'P')
        pm.update_project('p', description='old')
        ts = pm.registry_path.stat()
        other.update_project('p', description='new')
        # Совпавшая сигнатура: кэш pm выглядит свежим, хотя файл менял other.
        os.utime(pm.registry_path, ns=(ts.st_atime_ns, ts.st_mtime_ns))
        assert pm._registry_signature() == pm._registry_sig
        assert json.loads(pm.registry_path.read_bytes())['projects']['p']['description'] == 'new'

        pm.update_project('p', name='P2')
        saved = json.loads(pm.registry_path.read_bytes())['projects']['p']
        assert saved['name'] == 'P2'
        assert saved['description'] == 'new'
    finally:
        pm.close_all()
        other.close_all()


def test_update_project_does_not_publish_foreign_status(tmp_path, monkeypatch):
    """R2: переиндексация выставила status='indexing' в памяти, но её запись
    упала — параллельное переименование не публикует чужой неподтверждённый
    статус."""
    pm = ProjectManager(str(tmp_path))
    pm.create_project('p', 'P')
    start, resume = threading.Event(), threading.Event()
    results = []

    def failed_status_write(*_args):
        start.set()
        assert resume.wait(6)
        raise OSError('injected status publication failure')

    monkeypatch.setattr(pm, '_save_project_to_disk', failed_status_write)
    thread = threading.Thread(target=lambda: results.append(pm.reindex_async('p')), daemon=True)
    thread.start()
    try:
        assert start.wait(3)
        before = json.loads(pm.registry_path.read_bytes())['projects']['p']['status']
        pm.update_project('p', name='P2')
        after = json.loads(pm.registry_path.read_bytes())['projects']['p']['status']
    finally:
        resume.set()
        thread.join(6)
    assert not thread.is_alive()
    assert results and results[0]['status'] == 'error'
    assert after == before
    pm.close_all()


# ──────────────── R3: файл не читается — запись отклоняется ─────────────────

def test_write_rejected_when_registry_unreadable(tmp_path, caplog):
    pm = ProjectManager(str(tmp_path))
    pm.create_project('a', 'a')
    pm.create_project('b', 'b')
    registry = tmp_path / 'projects.json'
    hidden = registry.with_name('projects.json.hidden')
    os.replace(registry, hidden)
    before = hidden.read_bytes()
    try:
        with pytest.raises(RegistryWriteBlocked):
            pm.create_project('c', 'c')
        # Файл не пересоздан из кэша или пустого словаря; кэш не обнулён.
        assert not registry.exists()
        assert hidden.read_bytes() == before
        assert sorted(p.id for p in pm.list_projects()) == ['a', 'b']
    finally:
        os.replace(hidden, registry)
        pm.close_all()
    assert 'недоступен при записи' in caplog.text


@pytest.mark.parametrize('file_state', ['missing', 'invalid'])
def test_reindex_refuses_when_registry_unreadable(tmp_path, file_state):
    """R3: переиндексация (запись статуса) при пропавшем или повреждённом
    известном реестре отклоняется; файл из памяти не публикуется и не
    пересоздаётся."""
    pm = ProjectManager(str(tmp_path))
    pm.create_project('p', 'P')
    registry = pm.registry_path
    if file_state == 'missing':
        registry.rename(registry.with_suffix('.held'))
    else:
        registry.write_bytes(b'{broken')
    try:
        with pytest.raises(RegistryWriteBlocked):
            pm.reindex('p')
        if file_state == 'missing':
            assert not registry.exists(), 'реестр пересоздан из памяти'
        else:
            assert registry.read_bytes() == b'{broken', 'повреждённый реестр перезаписан'
        # Кэш не обнулён: чтение отдаёт прежний проект.
        assert [p.id for p in pm.list_projects()] == ['p']
    finally:
        pm.close_all()


# ─────────────── R4: карантин повреждённого файла реестра ──────────────────

def _quarantined_pm_with_project(tmp_path):
    """Менеджер с валидным состоянием в памяти и повреждённым файлом
    реестра: чтение обслуживается кэшем, записи отклоняются (R4)."""
    pm = ProjectManager(str(tmp_path))
    pm.create_project('p', 'p')
    pm.add_source('p', 'main', 'Main')
    pm.registry_path.write_bytes(b'{broken')
    return pm


def _cold_quarantined_pm(tmp_path):
    """Менеджер, стартовавший при уже повреждённом реестре (холодный
    перезапуск): валидного снимка в памяти нет, на диске — битый projects.json
    и чужой каталог проекта с файлом источника. Записи должны отклоняться до
    разрешения проекта и до любых действий на диске."""
    (tmp_path / 'projects.json').write_bytes(b'{broken-cold')
    keep = tmp_path / 'projects' / 'p' / 'sources' / 'main' / 'keep.txt'
    keep.parent.mkdir(parents=True, exist_ok=True)
    keep.write_text('keep\n', encoding='utf-8')
    return ProjectManager(str(tmp_path))


def _broken_registry_pm(tmp_path, state: str):
    """Менеджер с повреждённым projects.json: 'warm' — валидный снимок в
    памяти, 'cold' — перезапуск при уже битом файле. Возвращает (pm, байты
    повреждённого реестра)."""
    if state == 'warm':
        return _quarantined_pm_with_project(tmp_path), b'{broken'
    return _cold_quarantined_pm(tmp_path), b'{broken-cold'


def _data_tree(root: Path) -> dict:
    """Снимок каталога данных: путь файла → (mtime, размер). Отказ записи не
    должен менять ни одного файла и не создавать новых (в частности,
    пустого index.db)."""
    return {str(p.relative_to(root)): (p.stat().st_mtime_ns, p.stat().st_size)
            for p in root.rglob('*') if p.is_file()}


def _fire(client, route):
    method, url, data = route
    if data is None:
        return getattr(client, method)(url)
    return getattr(client, method)(url, data=data)


# Маршруты записи Web UI (реестр и данные проекта): (метод, URL, данные).
_WRITE_ROUTES = [
    ('post', '/api/projects', {'project_id': 'new', 'name': 'New'}),
    ('post', '/api/projects/p/update', {'name': 'Другое'}),
    ('post', '/api/projects/p/sources', {'source_id': 'ext', 'label': 'Ext'}),
    ('post', '/api/projects/p/sources/main/update', {}),
    ('post', '/api/projects/p/sources/main/delete', {}),
    ('post', '/api/projects/p/reindex', {}),
    ('delete', '/api/projects/p', None),
    ('post', '/api/projects/p/delete', {}),
    ('post', '/api/projects/p/base', {'base_project': ''}),
    ('post', '/api/projects/p/comparison', {'base_project': ''}),
    ('post', '/api/projects/p/glossary', {'target': 'Справочник.X', 'terms': 'икс'}),
    ('post', '/api/projects/p/glossary/no-such/delete', {}),
    ('post', '/api/projects/p/sources/main/refresh', {}),
    ('post', '/api/projects/p/sources/main/delta', {}),
    ('post', '/api/projects/p/playground', None),
]


def test_quarantine_copy_created_once_for_repeated_reads(tmp_path):
    """R4: повреждённый файл копируется в карантин ровно один раз за время
    жизни процесса. Повторные чтения невалидного файла новых копий не
    создают — путь копии запоминается и повторно используется; содержимое
    копии побайтно равно оригиналу в момент первого обнаружения; метка
    времени безопасна для имён файлов на Windows."""
    registry = tmp_path / 'projects.json'
    corrupt = b'{broken json'
    registry.write_bytes(corrupt)
    pm = ProjectManager(str(tmp_path))
    try:
        assert pm.list_projects() == []
        first = list(tmp_path.glob('projects.json.corrupt-*'))
        assert len(first) == 1, first
        assert first[0].read_bytes() == corrupt
        assert re.fullmatch(r'projects\.json\.corrupt-\d{8}-\d{6}-\d+', first[0].name), first[0].name
        # Второе чтение с интервалом больше секунды и изменившейся сигнатурой
        # файла: перечитывание доходит до ветки карантина, но копию не
        # пересоздаёт — файл копии тот же, содержимое прежнее.
        time.sleep(1.1)
        st = registry.stat()
        os.utime(registry, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
        assert pm.list_projects() == []
        again = list(tmp_path.glob('projects.json.corrupt-*'))
        assert again == first, again
        assert again[0].read_bytes() == corrupt
        assert registry.read_bytes() == corrupt
    finally:
        pm.close_all()


@pytest.mark.parametrize('registry_state', ['warm', 'cold'])
def test_same_409_text_on_all_write_routes_when_registry_corrupt(tmp_path, monkeypatch, registry_state):
    """R4/R6: пока projects.json повреждён, все маршруты записи Web UI и
    инструменты MCP отказывают тем же кодом и текстом, что при занятом
    .projects.lock — и на тёплом реестре (валидный снимок в памяти), и на
    холодном (перезапуск при уже битом файле, кэш пуст): 409 с текстом R6,
    а не 404 «проект не найден». Отказ приходит до любых изменений — файл
    реестра не перезаписывается, файлы проектов не трогаются, каталоги и
    пустой index.db не создаются, карантинная копия одна."""
    from fastapi.testclient import TestClient
    from src.web import app as app_module

    pm, corrupt = _broken_registry_pm(tmp_path, registry_state)
    monkeypatch.setattr(app_module, '_pm', pm)
    client = TestClient(app_module.app, headers={'Host': '127.0.0.1:19878'})

    # Карантинная копия создаётся один раз — до снимка каталога, чтобы
    # последующие отказы не меняли дерево ни на один файл.
    assert pm.registry_write_blocked_reason() == REGISTRY_WRITE_BLOCKED_TEXT
    tree = _data_tree(tmp_path)

    for method, url, data in _WRITE_ROUTES:
        response = _fire(client, (method, url, data))
        assert response.status_code == 409, f'{method} {url} -> {response.status_code}: {response.text[:200]}'
        assert response.json()['detail'] == REGISTRY_WRITE_BLOCKED_TEXT, f'{method} {url}'

    # Тот же текст — в MCP (isError), включая reindex и словарь.
    for tool, args in [
        ('remove_source', {'project_id': 'p', 'source_id': 'main', 'confirm': True}),
        ('reindex', {'project_id': 'p'}),
        ('add_glossary_term', {'project_id': 'p', 'target': 'Справочник.X', 'terms': 'икс'}),
    ]:
        text = execute_tool(pm, tool, args)
        assert text == f'Error: {REGISTRY_WRITE_BLOCKED_TEXT}', (tool, text)

    # Отказ был до любых изменений на диске: реестр не перезаписан, источник
    # не удалён, каталоги новых проекта и источника не созданы, пустой
    # index.db не появился, карантинная копия — одна.
    assert pm.registry_path.read_bytes() == corrupt
    assert (tmp_path / 'projects' / 'p' / 'sources' / 'main').is_dir()
    assert not (tmp_path / 'projects' / 'p' / 'sources' / 'ext').exists()
    assert not (tmp_path / 'projects' / 'new').exists()
    assert not (tmp_path / 'projects' / 'p' / 'index.db').exists()
    assert len(list(tmp_path.glob('projects.json.corrupt-*'))) == 1
    assert _data_tree(tmp_path) == tree
    pm.close_all()


@pytest.mark.parametrize('registry_state', ['warm', 'cold'])
def test_refused_writes_leave_no_files_when_registry_corrupt(tmp_path, monkeypatch, registry_state):
    """R4/R6: отказ маршрутов записи при повреждённом реестре приходит до
    любых действий на диске — после каждого отказа снимок каталога данных
    (все файлы с mtime и размером) не отличается от снимка до запроса.
    В частности, отклонённый POST словаря при тёплом реестре не открывает
    БД и не создаёт пустой projects/p/index.db, а 404-маршруты холодного
    реестра не создают каталогов."""
    from fastapi.testclient import TestClient
    from src.web import app as app_module

    pm, _corrupt = _broken_registry_pm(tmp_path, registry_state)
    monkeypatch.setattr(app_module, '_pm', pm)
    client = TestClient(app_module.app, headers={'Host': '127.0.0.1:19878'})

    # Карантинная копия — один раз, до снимка: отказы её не пересоздают.
    assert pm.registry_write_blocked_reason() == REGISTRY_WRITE_BLOCKED_TEXT
    for method, url, data in _WRITE_ROUTES:
        before = _data_tree(tmp_path)
        response = _fire(client, (method, url, data))
        assert response.status_code == 409, f'{method} {url} -> {response.status_code}: {response.text[:200]}'
        assert response.json()['detail'] == REGISTRY_WRITE_BLOCKED_TEXT, f'{method} {url}'
        assert _data_tree(tmp_path) == before, f'{method} {url} изменил каталог данных'
    assert not (tmp_path / 'projects' / 'p' / 'index.db').exists()
    assert len(list(tmp_path.glob('projects.json.corrupt-*'))) == 1
    pm.close_all()


def test_quarantine_banner_shows_copy_path_and_blocked_text(tmp_path, monkeypatch):
    """R4: Web UI показывает баннер карантина — путь копии повреждённого файла
    и объяснение, что записи отключены; текст баннера совпадает с отказом
    MCP-инструментов записи. Баннер — при реально нечитаемом реестре (без
    валидного кэша); при кэше временная недоступность тревоги не даёт."""
    from fastapi.testclient import TestClient
    from src.web import app as app_module

    pm = _cold_quarantined_pm(tmp_path)
    monkeypatch.setattr(app_module, '_pm', pm)
    client = TestClient(app_module.app, headers={'Host': '127.0.0.1:19878'})
    response = client.get('/')
    copies = list(tmp_path.glob('projects.json.corrupt-*'))
    assert len(copies) == 1, copies
    assert response.status_code == 200, (response.status_code, response.text[:300])
    assert 'Реестр повреждён' in response.text
    assert REGISTRY_WRITE_BLOCKED_TEXT in response.text
    assert str(copies[0]) in response.text
    # MCP-инструменты записи отвечают отказом с тем же текстом, что в баннере.
    text = execute_tool(pm, 'add_glossary_term',
                        {'project_id': 'p', 'target': 'Справочник.X', 'terms': 'икс'})
    assert text == f'Error: {REGISTRY_WRITE_BLOCKED_TEXT}', text
    pm.close_all()


def test_reads_serve_last_valid_state_when_registry_corrupt(tmp_path):
    """R4 + приёмка #116: если в памяти есть последнее валидное состояние,
    чтение (list_projects, поиск, статусы) работает на нём, файл не
    перезаписывается, а карантинной копии при существующем кэше нет — это
    временная недоступность, а не повреждение."""
    pm = _pm_with_indexed_project(tmp_path, 'Fresh')
    registry = pm.registry_path
    registry.write_bytes(b'{broken')
    try:
        assert [p.id for p in pm.list_projects()] == ['Fresh']
        text = execute_tool(pm, 'list_projects', {})
        assert 'Projects (1):' in text and 'Fresh' in text, text
        text = execute_tool(pm, 'get_index_status', {'project_id': 'fresh'})
        assert text.startswith('Status: ready'), text
        text = execute_tool(pm, 'search_metadata', {'project_id': 'Fresh', 'query': 'Склады'})
        assert not text.startswith('Error:'), text
        assert 'Справочник.Склады' in text, text
        assert registry.read_bytes() == b'{broken'
        # Повторное перечитывание не создаёт карантинную копию.
        st = registry.stat()
        os.utime(registry, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
        assert [p.id for p in pm.list_projects()] == ['Fresh']
        assert len(list(tmp_path.glob('projects.json.corrupt-*'))) == 0
    finally:
        pm.close_all()


def test_reads_report_unreadable_registry_without_valid_state(tmp_path):
    """R4: валидного состояния в памяти нет — чтение явно сообщает, что
    реестр не читается, и не подменяет файл пустым или пустым реестром."""
    registry = tmp_path / 'projects.json'
    corrupt = b'{broken json'
    registry.write_bytes(corrupt)
    pm = ProjectManager(str(tmp_path))
    try:
        text = execute_tool(pm, 'list_projects', {})
        assert text.startswith('Error:'), text
        assert 'реестр не читается' in text, text
        text = execute_tool(pm, 'get_index_status', {'project_id': 'x'})
        assert text.startswith('Error:') and 'реестр не читается' in text, text
        # Файл на диске не подменён, временных файлов и каталогов проектов нет.
        assert registry.read_bytes() == corrupt
        assert not list(tmp_path.glob('projects.json.*.tmp'))
        assert not (tmp_path / 'projects' / 'x').exists()
        # Карантинная копия — одна, чтение её не пересоздаёт.
        assert len(list(tmp_path.glob('projects.json.corrupt-*'))) == 1
    finally:
        pm.close_all()


# ──────────────── R5: порядок замков «реестр → файловый» ────────────────────

def test_lock_order_is_registry_before_process_lock(tmp_path):
    """Каждый вход в _registry_process_lock происходит под _registry_lock:
    обратный порядок давал взаимоблокировку ABBA (спурный TimeoutError)."""
    pm = ProjectManager(str(tmp_path))
    pm.create_project('p1', 'p1')
    violations = []

    @contextmanager
    def checked():
        if not pm._registry_lock()._is_owned():
            violations.append('файловый замок взят без реестрового')
        yield

    pm._registry_process_lock = checked
    pm.create_project('p2', 'p2')
    pm.update_project('p1', name='Переименован')
    project = pm.get_project('p1')
    project.status = 'ready'
    pm._save_project_to_disk('p1', project)
    pm.delete_project('p2')
    assert not violations, violations
    pm.close_all()


def test_parallel_update_project_and_update_source_without_timeout(tmp_path):
    """ABBA-регрессия: update_project (реестр → файловый) и update_source
    (реестр → файловый) в параллель не должны давать TimeoutError."""
    pm = ProjectManager(str(tmp_path))
    pm.create_project('p', 'p')
    pm.add_source('p', 'main', 'Main')
    errors = []

    def project_writer():
        try:
            for i in range(25):
                pm.update_project('p', description=f'описание {i}')
        except Exception as exc:                # pragma: no cover
            errors.append(exc)

    def source_writer():
        try:
            for i in range(25):
                pm.update_source('p', 'main', label=f'Main {i}')
        except Exception as exc:                # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=target) for target in (project_writer, source_writer)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(15)
    assert not any(thread.is_alive() for thread in threads)
    assert not errors, errors
    pm.close_all()


def test_update_source_takes_registry_lock_before_source_file_lock(tmp_path, monkeypatch):
    """R5: update_source входит в файловый замок транзакции источника, уже
    держа реестровый замок — порядок «реестр → файловый» без исключений."""
    from src.core import source_delta

    pm = ProjectManager(str(tmp_path))
    pm.create_project('p', 'P')
    pm.add_source('p', 'main', 'Main')
    registry_lock = pm._registry_lock()
    events = []
    real_transaction = source_delta.transaction_lock

    @contextmanager
    def observe(workspace, *args, **kwargs):
        with real_transaction(workspace, *args, **kwargs):
            events.append(registry_lock._is_owned())
            yield

    monkeypatch.setattr(source_delta, 'transaction_lock', observe)
    pm.update_source('p', 'main', label='New Label')
    assert events and all(events), f'файловый замок взят без реестрового: {events}'
    pm.close_all()


# ─────────── R6: единый 409 и один текст на всех маршрутах записи ───────────

def _readonly_pm_with_project(tmp_path):
    pm = ProjectManager(str(tmp_path))
    pm.create_project('p', 'p')
    pm.add_source('p', 'main', 'Main')
    pm.registry_readonly = True
    pm.registry_readonly_reason = REGISTRY_WRITE_BLOCKED_TEXT
    return pm


def test_same_409_text_on_all_write_routes(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from src.web import app as app_module

    pm = _readonly_pm_with_project(tmp_path)
    monkeypatch.setattr(app_module, '_pm', pm)
    client = TestClient(app_module.app, headers={'Host': '127.0.0.1:19878'})

    requests = [
        ('post', '/api/projects', {'project_id': 'new', 'name': 'New'}),
        ('post', '/api/projects/p/update', {'name': 'Другое'}),
        ('post', '/api/projects/p/sources', {'source_id': 'ext', 'label': 'Ext'}),
        ('post', '/api/projects/p/sources/main/update', {}),
        ('post', '/api/projects/p/sources/main/delete', {}),
        ('post', '/api/projects/p/reindex', {}),
        ('delete', '/api/projects/p', None),
        ('post', '/api/projects/p/base', {'base_project': ''}),
        ('post', '/api/projects/p/comparison', {'base_project': ''}),
        ('post', '/api/projects/p/glossary', {'target': 'Справочник.X', 'terms': 'икс'}),
        ('post', '/api/projects/p/glossary/no-such/delete', {}),
    ]
    for method, url, data in requests:
        if data is None:
            response = getattr(client, method)(url)
        else:
            response = getattr(client, method)(url, data=data)
        assert response.status_code == 409, f'{method} {url} -> {response.status_code}'
        assert response.json()['detail'] == REGISTRY_WRITE_BLOCKED_TEXT, f'{method} {url}'

    # Тот же текст — в MCP (isError), включая reindex и словарь.
    for tool, args in [
        ('remove_source', {'project_id': 'p', 'source_id': 'main', 'confirm': True}),
        ('reindex', {'project_id': 'p'}),
        ('add_glossary_term', {'project_id': 'p', 'target': 'Справочник.X', 'terms': 'икс'}),
    ]:
        text = execute_tool(pm, tool, args)
        assert text == f'Error: {REGISTRY_WRITE_BLOCKED_TEXT}', (tool, text)
    pm.close_all()


def test_readonly_banner_shown_in_web_ui(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from src.web import app as app_module

    pm = _readonly_pm_with_project(tmp_path)
    monkeypatch.setattr(app_module, '_pm', pm)
    client = TestClient(app_module.app, headers={'Host': '127.0.0.1:19878'})
    response = client.get('/')
    assert response.status_code == 200
    assert 'Только чтение' in response.text
    pm.close_all()


# ──────────────── R7: сбой записи — кэш откатывается ────────────────────────

def test_update_source_rolls_back_cache_on_save_failure(tmp_path, monkeypatch):
    pm = ProjectManager(str(tmp_path))
    pm.create_project('p', 'p')
    pm.add_source('p', 'main', 'Main')

    def fail_write(_data):
        raise PermissionError('injected registry write failure')

    monkeypatch.setattr(pm, '_write_registry_file', fail_write)
    with pytest.raises(PermissionError, match='injected'):
        pm.update_source('p', 'main', label='Новое имя')
    # Правки в памяти откатились: кэш остался сверенным с диском.
    assert pm.get_project('p').sources[0].label == 'Main'
    saved = json.loads(pm.registry_path.read_text(encoding='utf-8'))
    assert saved['projects']['p']['sources'][0]['label'] == 'Main'
    pm.close_all()


def test_failed_add_source_reverts_cache_and_temp(tmp_path, monkeypatch):
    """R7: при сбое os.replace во время add_source байты реестра прежние,
    кэш откатывается к записанному состоянию, временный файл не остаётся."""
    pm = ProjectManager(str(tmp_path))
    pm.create_project('p', 'P')
    registry = pm.registry_path
    before = registry.read_bytes()
    real_replace = os.replace

    def fail_publication(src, dst):
        if Path(dst) == registry:
            raise OSError('injected publication failure')
        return real_replace(src, dst)

    with monkeypatch.context() as m:
        m.setattr(os, 'replace', fail_publication)
        with pytest.raises(OSError, match='injected'):
            pm.add_source('p', 's', 'Source')
    assert registry.read_bytes() == before
    assert [s.id for s in pm.get_project('p').sources] == []
    assert not list(registry.parent.glob('projects.json.*.tmp'))
    pm.close_all()


# ─────────── R11: ожидание фоновых отчётных записей ограничено ──────────────

def test_delete_waits_bounded_for_report_jobs(tmp_path, monkeypatch):
    import src.core.project_manager as pm_module

    monkeypatch.setattr(pm_module, '_REPORT_JOBS_WAIT_SEC', 0.2)
    pm = ProjectManager(str(tmp_path))
    pm.create_project('p', 'p')
    db = pm.get_db('p')
    stop = threading.Event()

    def stuck():
        while not stop.is_set():
            time.sleep(0.01)

    job = threading.Thread(target=stuck, daemon=True, name='stuck-report')
    job.start()
    platform_check._REPORT_JOBS[(db, 'stuck-test')] = job
    try:
        started = time.monotonic()
        with pytest.raises(RegistryWriteBlocked):
            pm.delete_project('p')
        assert time.monotonic() - started < 5
    finally:
        platform_check._REPORT_JOBS.pop((db, 'stuck-test'), None)
        stop.set()
        job.join(3)
        pm.close_all()


# ─────────────── R10: копия готова только при совпадении размера ────────────

def test_silent_short_index_copy_not_migrated(tmp_path, monkeypatch):
    """R10: перенос индекса считается успешным только при совпадении размера
    копии с источником; оборванная копия удаляется, проект не попадает в
    список перенесённых."""
    import sqlite3

    import src.core.project_manager as pm_module

    data, indexes = tmp_path / 'data', tmp_path / 'index'
    pm = ProjectManager(str(data))
    pm.create_project('p', 'P')
    old = pm._index_path('p')
    with sqlite3.connect(str(old)) as db:
        db.execute('create table probe(x)')
        db.commit()

    def short_copy(src, dst):
        Path(dst).write_bytes(Path(src).read_bytes()[:4])

    monkeypatch.setattr(pm_module, '_copy_sqlite', short_copy)
    migrating = ProjectManager(str(data), index_dir=str(indexes))
    try:
        result = migrating.migrate_index_dir()
        new = migrating._index_path('p')
        assert 'p' not in result
        assert not new.exists(), 'оборванная копия опубликована как индекс'
    finally:
        migrating.close_all()
        pm.close_all()


# ─────────── R11: ожидание фоновых потоков при закрытии ограничено ──────────

def test_close_all_bounds_worker_join(tmp_path):
    """R11: close_all ждёт рабочие потоки отчётов с ограниченным таймаутом —
    join(timeout=…) с числовым пределом, а не вечное ожидание."""
    pm = ProjectManager(str(tmp_path))
    observed, release = threading.Event(), threading.Event()
    arguments = []

    class Worker(threading.Thread):
        def join(self, timeout=None):
            arguments.append(timeout)
            observed.set()
            return super().join(timeout)

    worker = Worker(target=release.wait, name='report-worker', daemon=True)
    worker.start()
    pm._platform_workers.add(worker)
    closer = threading.Thread(target=pm.close_all, daemon=True)
    closer.start()
    try:
        assert observed.wait(3)
        closer.join(0.25)
        blocked = closer.is_alive()
    finally:
        release.set()
        closer.join(5)
        pm._platform_workers.discard(worker)
    assert arguments and all(timeout is not None for timeout in arguments), arguments
    assert blocked, 'close_all не ждал рабочий поток'
    assert not closer.is_alive()


# ─────────── БЛ-5 / С-1 / fork: свойства прежних тестов ─────────────────────
# Адаптация тестов посерийной блокировки к модели владения (R1): дедлайн
# ожидания, неблокирование event loop, закрытие дескриптора при падении
# unlock и непередача владения дочернему процессу после fork().

def test_lifetime_lock_wait_has_deadline(tmp_path, monkeypatch):
    """Занятый .projects.lock: старт отдаёт режим только чтения не позже
    ограниченного ожидания (БЛ-5), а не ждёт вечно."""
    import src.core.project_manager as pm_module

    if os.name == 'nt':
        import msvcrt

        def always_busy(fd, operation, length):
            raise OSError(13, 'lock conflict')

        monkeypatch.setattr(msvcrt, 'locking', always_busy)
    else:
        import fcntl

        def always_busy(fd, operation):
            raise BlockingIOError('lock conflict')

        monkeypatch.setattr(fcntl, 'flock', always_busy)

    started = time.monotonic()
    pm = ProjectManager(str(tmp_path))
    elapsed = time.monotonic() - started
    assert pm.registry_readonly is True
    assert elapsed >= pm_module._REGISTRY_LOCK_TIMEOUT_SEC - 0.1
    assert elapsed < 3.5
    # Чтение работает, запись отклоняется.
    assert pm.list_projects() == []
    with pytest.raises(RegistryWriteBlocked):
        pm.create_project('blocked', 'Blocked')
    pm.close_all()


@pytest.mark.skipif(os.name == 'nt', reason='fork отсутствует в Windows')
def test_fork_does_not_inherit_registry_lock_ownership(tmp_path):
    """Дочерний процесс после fork() не считает себя владельцем каталога
    данных: унаследованная запись владения не передаётся, замок остаётся за
    родителем, ребёнок — только чтение."""
    context = multiprocessing.get_context('fork')
    pm = ProjectManager(str(tmp_path))
    pm.create_project('base', 'base')
    result = context.Queue()
    child = context.Process(target=_fork_lock_probe, args=(str(tmp_path), result))
    child.start()
    child.join(10)
    if child.is_alive():                        # pragma: no cover
        child.terminate()
        child.join(2)
        pytest.fail('дочерний процесс завис')
    try:
        assert child.exitcode == 0
        state = result.get(timeout=2)
        assert state['readonly'] is True
        assert state['write'] == 'blocked'
        # Родитель по-прежнему владеет каталогом и пишет штатно.
        pm.create_project('after-fork', 'after-fork')
        assert sorted(p.id for p in pm.list_projects()) == ['after-fork', 'base']
    finally:
        pm.close_all()


def _fork_lock_probe(data_dir, result):
    pm = ProjectManager(data_dir)
    state = {'readonly': pm.registry_readonly}
    try:
        pm.create_project('child', 'child')
        state['write'] = 'ok'
    except RegistryWriteBlocked:
        state['write'] = 'blocked'
    except Exception as exc:                    # pragma: no cover
        state['write'] = type(exc).__name__
    finally:
        pm.close_all()
    result.put(state)


def test_lifetime_lock_closes_handle_when_unlock_fails(tmp_path, monkeypatch):
    """Дескриптор замка закрывается и при падении unlock (close в finally) —
    иначе каталог данных оставался бы занятым навсегда."""
    opened = []
    if os.name == 'nt':
        import msvcrt
        original_osfhandle = msvcrt.open_osfhandle

        def capture(raw, flags):
            fd = original_osfhandle(raw, flags)
            opened.append(fd)
            return fd

        monkeypatch.setattr(msvcrt, 'open_osfhandle', capture)
        original_lock = msvcrt.locking

        def fail_unlock(fd, operation, length):
            if operation == msvcrt.LK_UNLCK:
                raise OSError('injected unlock failure')
            return original_lock(fd, operation, length)

        monkeypatch.setattr(msvcrt, 'locking', fail_unlock)
    else:
        import fcntl
        original_open = Path.open

        def capture(path, *args, **kwargs):
            handle = original_open(path, *args, **kwargs)
            if path.name == '.projects.lock':
                opened.append(handle)
            return handle

        monkeypatch.setattr(Path, 'open', capture)
        original_lock = fcntl.flock

        def fail_unlock(fd, operation):
            if operation & fcntl.LOCK_UN:
                raise OSError('injected unlock failure')
            return original_lock(fd, operation)

        monkeypatch.setattr(fcntl, 'flock', fail_unlock)

    pm = ProjectManager(str(tmp_path))
    pm.close_all()                              # unlock падает — дескриптор всё равно закрыт
    assert opened
    if os.name == 'nt':
        with pytest.raises(OSError):
            os.fstat(opened[0])
    else:
        assert opened[0].closed


def test_project_create_does_not_block_async_event_loop(tmp_path, monkeypatch):
    """С-1: синхронный create_project уходит в пул потоков (run_in_threadpool):
    пока он ждёт блокировку реестра, event loop продолжает работать."""
    import asyncio

    from src.web import routes_projects

    pm = ProjectManager(str(tmp_path))
    monkeypatch.setattr(routes_projects, 'get_pm', lambda: pm)
    entered, release = threading.Event(), threading.Event()

    def owner():
        with pm._registry_lock():
            entered.set()
            release.wait(0.3)

    owner_thread = threading.Thread(target=owner)
    owner_thread.start()
    try:
        assert entered.wait(2)

        async def scenario():
            loop = asyncio.get_running_loop()
            timer_fired = []

            async def timer():
                await asyncio.sleep(0.02)
                timer_fired.append(loop.time())

            started = loop.time()
            await asyncio.gather(
                routes_projects.project_create(project_id='from-web', name='From web', description=''),
                timer(),
            )
            return loop.time() - started, timer_fired, started

        elapsed, timer_fired, started = asyncio.run(scenario())
        assert timer_fired and timer_fired[0] - started < 0.15
        assert elapsed < 1
        assert [p.id for p in pm.list_projects()] == ['from-web']
    finally:
        release.set()
        owner_thread.join(3)
        pm.close_all()


# ─────────── R9: проект находится по ID без учёта регистра ──────────────────

def _pm_with_indexed_project(tmp_path, project_id: str = 'Fresh') -> ProjectManager:
    """Проект с индексированным источником — как его создаёт Web UI."""
    import io
    import zipfile

    pm = ProjectManager(str(tmp_path))
    pm.create_project(project_id, 'Демо-конфигурация')
    xml = FIXTURES / 'xml_ru'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as zf:
        for path in xml.rglob('*'):
            if path.is_file():
                zf.write(path, path.relative_to(xml))
    buf.seek(0)
    pm.add_source(project_id, 'main', 'Основная', xml_archive=buf,
                  xml_archive_filename='x.zip')
    pm.reindex(project_id)
    return pm


def _web_client_for(tmp_path, monkeypatch, pm):
    from fastapi.testclient import TestClient
    from src.web import app as app_module

    monkeypatch.setattr(app_module, '_pm', pm)
    return TestClient(app_module.app, headers={'Host': '127.0.0.1:19878'})


def test_web_project_page_finds_id_case_insensitively(tmp_path, monkeypatch):
    """Страница проекта открывается по любому регистру ID, а ссылки на ней —
    с каноническим написанием из реестра (R9)."""
    pm = _pm_with_indexed_project(tmp_path, 'Fresh')
    client = _web_client_for(tmp_path, monkeypatch, pm)
    try:
        for spelling in ('fresh', 'FRESH'):
            page = client.get(f'/projects/{spelling}')
            assert page.status_code == 200, (spelling, page.status_code, page.text[:300])
            assert f'href="/projects/Fresh' in page.text, spelling
    finally:
        pm.close_all()


def test_web_status_api_finds_id_case_insensitively(tmp_path, monkeypatch):
    """API-маршрут статуса находит проект по ID в любом регистре (R9)."""
    pm = _pm_with_indexed_project(tmp_path, 'Fresh')
    client = _web_client_for(tmp_path, monkeypatch, pm)
    try:
        for spelling in ('fresh', 'FRESH'):
            response = client.get(f'/api/projects/{spelling}/status')
            assert response.status_code == 200, (spelling, response.status_code, response.text[:300])
            assert response.json()['status'] == 'ready'
    finally:
        pm.close_all()


def test_web_delete_response_names_project_canonically(tmp_path, monkeypatch):
    """Ответ API удаления называет проект канонически, даже если ID в URL —
    в другом регистре (R9)."""
    pm = ProjectManager(str(tmp_path))
    pm.create_project('Fresh', 'Демо-конфигурация')
    client = _web_client_for(tmp_path, monkeypatch, pm)
    try:
        response = client.delete('/api/projects/fresh')
        assert response.status_code == 200, (response.status_code, response.text)
        assert response.json() == {'status': 'deleted', 'project_id': 'Fresh'}
        # Повторное удаление — явный 404, не молчаливый успех.
        again = client.delete('/api/projects/fresh')
        assert again.status_code == 404
        assert again.json() == {'status': 'not_found', 'project_id': 'fresh'}
    finally:
        pm.close_all()


def test_mcp_get_index_status_case_insensitive_id(tmp_path):
    """get_index_status находит проект по ID в любом регистре (R9)."""
    pm = _pm_with_indexed_project(tmp_path, 'Fresh')
    try:
        for spelling in ('fresh', 'FRESH'):
            text = execute_tool(pm, 'get_index_status', {'project_id': spelling})
            assert text.startswith('Status: ready'), (spelling, text)
    finally:
        pm.close_all()


def test_mcp_list_sources_case_insensitive_id(tmp_path):
    """Другой инструмент чтения (list_sources) тоже находит проект (R9)."""
    pm = _pm_with_indexed_project(tmp_path, 'Fresh')
    try:
        text = execute_tool(pm, 'list_sources', {'project_id': 'fReSh'})
        assert 'Sources (1):' in text and 'main' in text, text
    finally:
        pm.close_all()


def test_mcp_error_names_project_canonically(tmp_path):
    """Отказ инструмента называет проект канонически, хотя запрошен ID в
    другом регистре (R9): в ответах — написание из реестра."""
    pm = _pm_with_indexed_project(tmp_path, 'Fresh')
    try:
        # Источника 'nope' нет — ошибка перечисляет источники и канонический ID.
        text = execute_tool(pm, 'remove_source',
                            {'project_id': 'FRESH', 'source_id': 'nope'})
        assert text.startswith('Error:'), text
        assert "project 'Fresh'" in text, text
    finally:
        pm.close_all()


def test_reindex_accepts_id_in_any_case(tmp_path):
    """reindex() — консольный путь ariadna-index — принимает ID в любом
    регистре (R9): переиндексируется канонический проект реестра, статус
    записывается под каноническим ID, второй каталог в projects/ не
    появляется."""
    pm = _pm_with_indexed_project(tmp_path, 'Fresh')
    try:
        for spelling in ('fReSh', 'FRESH'):
            stats = pm.reindex(spelling)
            assert stats.total_objects > 0, (spelling, stats)
        registry = pm._load_registry()
        assert 'Fresh' in registry and registry['Fresh'].status == 'ready'
        assert sorted(p.name for p in (tmp_path / 'projects').iterdir()) == ['Fresh']
    finally:
        pm.close_all()


# ─────────── R12: нет молчаливого успеха при повторном удалении ─────────────

def test_mcp_remove_source_second_call_gets_explicit_error(tmp_path, monkeypatch):
    """Два одновременных remove_source(confirm=true) — удаление одно, второй
    вызов получает явную ошибку «не найден или уже удалён», а не «removed».

    Второй вызов проходит предпроверку, пока источник ещё есть, а в ядро
    входит только после завершения первого (события, без сна): это в точности
    гонка, в которой раньше оба вызова рапортовали об удалении."""
    from src.mcp_server import tools as tools_module

    pm = ProjectManager(str(tmp_path))
    pm.create_project('p', 'P')
    pm.add_source('p', 'main', 'Main')
    try:
        precheck_passed = threading.Event()
        release_second = threading.Event()
        gate = {'armed': True}
        results = {}
        real_check = tools_module._unknown_source_error

        def gated_check(pm_arg, project_id, source_id):
            result = real_check(pm_arg, project_id, source_id)
            if gate['armed']:
                precheck_passed.set()
                gate['released'] = release_second.wait(10)
            return result

        monkeypatch.setattr(tools_module, '_unknown_source_error', gated_check)
        second = threading.Thread(target=lambda: results.update(
            {'second': execute_tool(pm, 'remove_source',
                                    {'project_id': 'p', 'source_id': 'main',
                                     'confirm': True})}))
        second.start()
        assert precheck_passed.wait(10), 'второй вызов не прошёл предпроверку'
        gate['armed'] = False
        results['first'] = execute_tool(pm, 'remove_source',
                                        {'project_id': 'p', 'source_id': 'main',
                                         'confirm': True})
        release_second.set()
        second.join(10)
        assert not second.is_alive(), 'второй вызов завис'
        assert gate.get('released'), 'второй вызов не дождался завершения первого'
        assert 'removed' in results['first'], results
        assert results['second'].startswith('Error:'), results
        assert ('уже удалён' in results['second']
                or 'не найден' in results['second']), results
        assert 'removed' not in results['second'], results
    finally:
        pm.close_all()


def test_web_remove_source_second_call_is_explicit_error(tmp_path, monkeypatch):
    """Повторное удаление источника через Web UI — явный 400, а не молчаливый
    303 «как будто удалено» (R12)."""
    pm = ProjectManager(str(tmp_path))
    pm.create_project('p', 'P')
    pm.add_source('p', 'main', 'Main')
    client = _web_client_for(tmp_path, monkeypatch, pm)
    try:
        first = client.post('/api/projects/p/sources/main/delete', follow_redirects=False)
        assert first.status_code == 303, (first.status_code, first.text)
        second = client.post('/api/projects/p/sources/main/delete', follow_redirects=False)
        assert second.status_code == 400, (second.status_code, second.text)
        assert 'не найден или уже удалён' in second.json()['detail'], second.text
    finally:
        pm.close_all()


# ─────────────────────────── R8: резерв при удалении ───────────────────────

def _source_with_marker(pm: ProjectManager, project_id: str, source_id: str) -> Path:
    pm.add_source(project_id, source_id, source_id)
    source_dir = pm.projects_dir / project_id / 'sources' / source_id
    (source_dir / 'keep.txt').write_text('данные клиента', encoding='utf-8')
    return source_dir


def test_remove_source_restores_reserve_when_registry_write_fails(tmp_path, monkeypatch):
    """Запись реестра падает после переименования в резерв: каталог источника
    возвращается на место с прежним содержимым, источник в реестре, резерва нет."""
    pm = ProjectManager(str(tmp_path))
    pm.create_project('p', 'P')
    source_dir = _source_with_marker(pm, 'p', 'main')
    reserve = source_dir.parent / '.deleting-main'

    def failing_mutate(self, mutator):
        raise OSError('имитация отказа записи реестра')

    monkeypatch.setattr(ProjectManager, '_mutate_registry', failing_mutate)
    try:
        with pytest.raises(OSError, match='имитация отказа записи реестра'):
            pm.remove_source('p', 'main')
        assert source_dir.exists()
        assert (source_dir / 'keep.txt').read_text(encoding='utf-8') == 'данные клиента'
        assert 'main' in [s.id for s in pm.get_project('p').sources]
        assert not reserve.exists()
    finally:
        pm.close_all()


def test_remove_source_leaves_no_directory_and_no_reserve(tmp_path):
    pm = ProjectManager(str(tmp_path))
    pm.create_project('p', 'P')
    source_dir = _source_with_marker(pm, 'p', 'main')
    reserve = source_dir.parent / '.deleting-main'
    try:
        pm.remove_source('p', 'main')
        assert not source_dir.exists()
        assert not reserve.exists()
        assert 'main' not in [s.id for s in pm.get_project('p').sources]
    finally:
        pm.close_all()


def test_remove_source_reserve_failure_logs_path_and_recovery_discards(tmp_path, monkeypatch, caplog):
    """Снятие резерва не удалось: источник из реестра убран, резерв остаётся,
    путь в логе; восстановление дочищает резерв."""
    import logging

    pm = ProjectManager(str(tmp_path))
    pm.create_project('p', 'P')
    source_dir = _source_with_marker(pm, 'p', 'main')
    reserve = source_dir.parent / '.deleting-main'
    real_remove = pm_module.remove_path_safely
    fail = {'on': True}

    def busy_remove(path, *args, **kwargs):
        if fail['on'] and Path(path) == reserve:
            return RemovalResult(False, 'файл занят')
        return real_remove(path, *args, **kwargs)

    monkeypatch.setattr(pm_module, 'remove_path_safely', busy_remove)
    try:
        with caplog.at_level(logging.ERROR, logger='ariadna'):
            pm.remove_source('p', 'main')
        assert 'main' not in [s.id for s in pm.get_project('p').sources]
        assert reserve.exists()
        assert any(str(reserve) in record.getMessage() for record in caplog.records)

        # Восстановление (при следующем доступе/старте) удаляет резерв.
        fail['on'] = False
        pm._recover_deletion_reserves()
        assert not reserve.exists()
    finally:
        pm.close_all()


def test_recovery_restores_source_reserve_after_crash(tmp_path):
    """Падение после переименования до записи реестра: резерв есть, источник в
    реестре. После восстановления каталог возвращён, reindex видит файлы."""
    pm = _pm_with_indexed_project(tmp_path, 'p')
    source_dir = pm.projects_dir / 'p' / 'sources' / 'main'
    reserve = source_dir.parent / '.deleting-main'
    os.replace(source_dir, reserve)            # имитация падения посреди удаления
    assert reserve.exists()
    assert not source_dir.exists()
    assert 'main' in [s.id for s in pm.get_project('p').sources]
    pm.close_all()

    restarted = ProjectManager(str(tmp_path))  # восстановление при старте
    try:
        assert source_dir.exists()
        assert not reserve.exists()
        assert (source_dir / 'xml' / 'Configuration.xml').exists()
        stats = restarted.reindex('p')
        assert stats.total_objects > 0
    finally:
        restarted.close_all()


def test_delete_project_reserve_failure_and_retry(tmp_path, monkeypatch):
    """Неудача снятия резерва проекта: ошибка с путём резерва, pending_deletions
    есть; повторное удаление дочищает резерв и снимает pending_deletions."""
    pm = ProjectManager(str(tmp_path))
    pm.create_project('p', 'P')
    reserve = pm.projects_dir / '.deleting-p'
    real_remove = pm_module.remove_path_safely
    fail = {'on': True}

    def busy_remove(path, *args, **kwargs):
        if fail['on'] and Path(path) == reserve:
            return RemovalResult(False, 'файл занят')
        return real_remove(path, *args, **kwargs)

    monkeypatch.setattr(pm_module, 'remove_path_safely', busy_remove)
    try:
        with pytest.raises(ProjectFilesNotRemovedError) as exc:
            pm.delete_project('p')
        assert str(reserve) in str(exc.value)
        assert 'p' not in [project.id for project in pm.list_projects()]
        assert reserve.exists()
        assert 'p' in pm._pending_project_deletions

        fail['on'] = False
        assert pm.delete_project('p') is True
        assert not reserve.exists()
        assert 'p' not in pm._pending_project_deletions
    finally:
        pm.close_all()


def test_deletion_reserve_not_listed_as_project_or_source(tmp_path):
    """Резерв (имя с префиксом .deleting-) не попадает в list_projects и в
    список источников, а проект-резерв без записи реестра дочищается."""
    pm = ProjectManager(str(tmp_path))
    pm.create_project('p', 'P')
    source_dir = _source_with_marker(pm, 'p', 'main')
    os.replace(source_dir, source_dir.parent / '.deleting-main')
    (pm.projects_dir / '.deleting-ghost').mkdir()   # резерв несуществующего проекта
    try:
        assert [project.id for project in pm.list_projects()] == ['p']
        assert [s.id for s in pm.get_project('p').sources] == ['main']
        assert not any(project.id.startswith('.deleting') for project in pm.list_projects())
    finally:
        pm.close_all()

    # Резерв проекта, которого нет в реестре, удаляется при восстановлении.
    restarted = ProjectManager(str(tmp_path))
    try:
        assert not (pm.projects_dir / '.deleting-ghost').exists()
        assert (restarted.projects_dir / 'p' / 'sources' / 'main').exists()
    finally:
        restarted.close_all()
