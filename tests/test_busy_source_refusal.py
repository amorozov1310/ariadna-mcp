"""Пункт 4 из issue #107: занятый источник — единый понятный отказ.

Раньше обновление и удаление источника отвечали 409 с удвоенным текстом
(«Источник занят другой операцией: Источник занят другой операцией»), а
переиндексация при занятом источнике — 500 «Не удалось начать
переиндексацию». Теперь занятый источник — один и тот же отказ
SOURCE_BUSY_TEXT (409 в Web UI, isError в MCP) на всех маршрутах записи,
без удвоения и без внутреннего текста исключения. Настоящий внутренний сбой
по-прежнему остаётся 500.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.core import source_delta
from src.core.project_manager import ProjectManager
from src.core.source_delta import SOURCE_BUSY_TEXT
from src.mcp_server.tools import execute_tool


@pytest.fixture
def pm(tmp_path):
    pm = ProjectManager(str(tmp_path))
    pm.create_project('p1', 'p1')
    pm.add_source('p1', 'main', 'Основная')
    yield pm
    pm.close_all()


@pytest.fixture
def client(pm):
    from fastapi.testclient import TestClient
    from src.web import app as app_module
    previous = app_module._pm
    app_module.set_pm(pm)
    try:
        yield TestClient(app_module.app, headers={'Host': '127.0.0.1:19878'})
    finally:
        app_module.set_pm(previous)


@pytest.fixture
def hold_source_lock(pm):
    """Держать файловый замок транзакции источника 'main' проекта 'p1':
    любая параллельная операция с этим источником получает DeltaBusy."""
    ctx = source_delta.transaction_lock(pm._source_delta_workspace('p1', 'main'))
    ctx.__enter__()
    try:
        yield
    finally:
        ctx.__exit__(None, None, None)


# ─────────── Web UI: единый отказ 409, текст ровно один раз ───────────

def test_web_ui_update_source_busy_409_once(client, hold_source_lock):
    response = client.post('/api/projects/p1/sources/main/update', data={'label': 'new'})
    assert response.status_code == 409
    detail = response.json()['detail']
    assert detail == SOURCE_BUSY_TEXT
    assert detail.count('занят') == 1


def test_web_ui_remove_source_busy_409_once(client, hold_source_lock):
    response = client.post('/api/projects/p1/sources/main/delete')
    assert response.status_code == 409
    detail = response.json()['detail']
    assert detail == SOURCE_BUSY_TEXT
    assert detail.count('занят') == 1


def test_web_ui_reindex_busy_409_not_500(client, hold_source_lock):
    response = client.post('/api/projects/p1/reindex', data={})
    assert response.status_code == 409
    assert response.json()['detail'] == SOURCE_BUSY_TEXT


# ─────────── MCP: тот же текст как обычный отказ (isError), без внутреннего ──

def test_mcp_remove_source_busy_text(pm, hold_source_lock):
    result = execute_tool(pm, 'remove_source',
                          {'project_id': 'p1', 'source_id': 'main', 'confirm': True})
    assert result == f'Error: {SOURCE_BUSY_TEXT}'


def test_mcp_reindex_busy_text(pm, hold_source_lock):
    result = execute_tool(pm, 'reindex', {'project_id': 'p1', 'source_id': 'main'})
    assert result == f'Error: {SOURCE_BUSY_TEXT}'


# ─────────── Настоящий внутренний сбой по-прежнему 500 / «Error: …» ───────────

def test_web_ui_reindex_internal_error_still_500(client, pm, monkeypatch):
    monkeypatch.setattr(pm, 'reindex_async',
                        lambda *a, **kw: {'status': 'error', 'project_id': 'p1',
                                          'error': 'внутренний сбой'})
    response = client.post('/api/projects/p1/reindex', data={})
    assert response.status_code == 500
    assert 'Не удалось начать переиндексацию' in response.json()['detail']


def test_mcp_reindex_internal_error_keeps_message(pm, monkeypatch):
    monkeypatch.setattr(pm, 'reindex_async',
                        lambda *a, **kw: {'status': 'error', 'project_id': 'p1',
                                          'error': 'внутренний сбой'})
    result = execute_tool(pm, 'reindex', {'project_id': 'p1', 'source_id': 'main'})
    assert result == "Error: не удалось начать переиндексацию 'p1': внутренний сбой"
    assert SOURCE_BUSY_TEXT not in result
