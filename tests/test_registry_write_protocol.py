"""
Протокол записи реестра (docs/adr/0004-registry-write-protocol.md).

R1: единственный писатель на каталог data/ — межпроцессный замок на всё время
жизни процесса; второй процесс — только чтение (одна строка в лог, атрибут
менеджера, баннер Web UI, отказ записи, файл реестра не меняется). R2: кэш —
записанный снимок. R3: файл реестра не читается — запись отклоняется, файл не
пересоздаётся, кэш не обнуляется. R5: порядок замков «реестр → файловый».
R6: один код 409 и один текст отказа на всех маршрутах записи Web UI и MCP.
R7: сбой записи — кэш откатывается. R11: ожидание фоновых отчётных записей
при удалении ограничено.
"""

import json
import multiprocessing
import os
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.core import platform_check
from src.core.project_manager import (ProjectManager, RegistryWriteBlocked,
                                      REGISTRY_WRITE_BLOCKED_TEXT)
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
