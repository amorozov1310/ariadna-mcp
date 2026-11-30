"""
Повреждённый реестр не выглядит как «проектов нет» (issue #107, пункт 3).

Когда projects.json не читается как реестр, внешние клиенты получают явное
состояние (причину и путь карантинной копии), а не пустой список проектов:
- ядро — ProjectManager.registry_state() (ok / corrupt / readonly);
- Web UI — GET /ready отвечает 503 со статусом, причиной и путём копии;
- MCP — list_projects возвращает единый отказ (isError) с причиной и путём;
- лог — причина повреждения пишется один раз, а не на каждое чтение/запись.
"""

import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.core.project_manager import (REGISTRY_CORRUPT_TEXT, REGISTRY_WRITE_BLOCKED_TEXT,
                                      ProjectManager)
from src.mcp_server.tools import execute_tool


def _corrupt_pm(tmp_path, content: bytes = b'{broken json') -> ProjectManager:
    """Менеджер, стартовавший при уже повреждённом реестре (холодный
    перезапуск): валидного снимка в памяти нет."""
    (tmp_path / 'projects.json').write_bytes(content)
    return ProjectManager(str(tmp_path))


# ─────────────────────── registry_state() ───────────────────────────────────

def test_registry_state_ok(tmp_path):
    pm = ProjectManager(str(tmp_path))
    try:
        pm.create_project('p', 'P')
        assert pm.registry_state() == {
            'status': 'ok', 'reason': '', 'quarantine_path': None, 'readonly': False,
        }
    finally:
        pm.close_all()


def test_registry_state_corrupt_with_copy(tmp_path):
    pm = _corrupt_pm(tmp_path)
    try:
        state = pm.registry_state()
        assert state['status'] == 'corrupt'
        assert state['readonly'] is True
        assert state['reason'] == REGISTRY_CORRUPT_TEXT.format(
            path=str(list(tmp_path.glob('projects.json.corrupt-*'))[0]))
        assert state['quarantine_path'] is not None
    finally:
        pm.close_all()


def test_registry_state_readonly(tmp_path):
    pm = ProjectManager(str(tmp_path))
    pm.create_project('p', 'P')
    pm.registry_readonly = True
    pm.registry_readonly_reason = REGISTRY_WRITE_BLOCKED_TEXT
    try:
        state = pm.registry_state()
        assert state == {
            'status': 'readonly', 'reason': REGISTRY_WRITE_BLOCKED_TEXT,
            'quarantine_path': None, 'readonly': True,
        }
    finally:
        pm.close_all()


# ─────────────────────── /ready при повреждённом реестре ───────────────────

def test_ready_reports_corrupt_registry_not_empty_list(tmp_path, monkeypatch):
    """GET /ready при повреждённом реестре — 503 с причиной и путём копии,
    а не «пустой список проектов» (200/ready)."""
    from fastapi.testclient import TestClient
    from src.web import app as app_module

    pm = _corrupt_pm(tmp_path)
    monkeypatch.setattr(app_module, '_pm', pm)
    client = TestClient(app_module.app, headers={'Host': '127.0.0.1:19878'})
    try:
        response = client.get('/ready')
        assert response.status_code == 503, response.text
        body = response.json()
        assert body['ready'] is False
        assert body['status'] == 'corrupt'
        assert 'реестр не читается' in body['reason']
        assert body['quarantine_path']
        assert 'projects' not in body, body  # не список проектов, а причина
    finally:
        pm.close_all()


def test_ready_ok_registry_still_normal(tmp_path, monkeypatch):
    """Исправный реестр (в том числе пустой) /ready не меняет: пустой — 200."""
    from fastapi.testclient import TestClient
    from src.web import app as app_module

    pm = ProjectManager(str(tmp_path))
    monkeypatch.setattr(app_module, '_pm', pm)
    client = TestClient(app_module.app, headers={'Host': '127.0.0.1:19878'})
    try:
        response = client.get('/ready')
        assert response.status_code == 200
        assert response.json() == {'ready': True, 'projects': []}
    finally:
        pm.close_all()


# ─────────────────────── MCP list_projects ──────────────────────────────────

def test_mcp_list_projects_refuses_with_reason_and_path(tmp_path):
    """MCP list_projects при повреждённом реестре — отказ с причиной и путём
    карантина, а не «No projects found»."""
    pm = _corrupt_pm(tmp_path)
    try:
        text = execute_tool(pm, 'list_projects', {})
        assert text.startswith('Error:'), text
        assert 'реестр не читается' in text, text
        copies = list(tmp_path.glob('projects.json.corrupt-*'))
        assert copies and str(copies[0]) in text, text
    finally:
        pm.close_all()


# ─────────────────────── лог: одна строка, не на каждое чтение ──────────────

def test_corrupt_registry_logged_once_not_per_read(tmp_path, caplog):
    """Повторные чтения и попытки записи повреждённого реестра не плодят
    одинаковые строки в логе — причина пишется один раз на изменение
    состояния (подпункт из #111)."""
    registry = tmp_path / 'projects.json'
    registry.write_bytes(b'{broken json')
    with caplog.at_level(logging.WARNING, logger='ariadna'):
        pm = ProjectManager(str(tmp_path))
        try:
            for _ in range(3):
                pm.list_projects()
                pm.registry_read_blocked_reason()
                pm.registry_write_blocked_reason()
        finally:
            pm.close_all()
    lines = [r.getMessage() for r in caplog.records
             if 'Повреждён projects.json' in (r.getMessage() or '')]
    assert len(lines) == 1, lines


# ─────────── временная недоступность при кэше не даёт «corrupt» ──────────────

def test_temporary_partial_write_does_not_flag_cached_registry_corrupt(tmp_path, monkeypatch):
    """Внешняя частичная запись projects.json при существующем кэше не даёт
    ложную тревогу «corrupt»: состояние 'ok', /ready не превращается в corrupt,
    карантин не создаётся (замечание из приёмки #116, п.1). Полностью битый
    файл без кэша (новый менеджер) — по-прежнему 503/corrupt."""
    from fastapi.testclient import TestClient
    from src.web import app as app_module

    registry = tmp_path / 'projects.json'

    pm = ProjectManager(str(tmp_path))
    pm.create_project('p', 'P')
    monkeypatch.setattr(app_module, '_pm', pm)
    client = TestClient(app_module.app, headers={'Host': '127.0.0.1:19878'})
    try:
        assert pm.registry_state()['status'] == 'ok'
        # Внешняя частичная запись (оборванный JSON) — валидный снимок в памяти
        # есть, поэтому пометки повреждения и карантина быть не должно.
        registry.write_bytes(b'{broken partial')
        assert pm.registry_state()['status'] == 'ok'
        assert pm.registry_read_blocked_reason() is None
        assert not list(tmp_path.glob('projects.json.corrupt-*'))
        # /ready не превращается в «corrupt» (проект 'new' → ready=False, но не corrupt).
        assert client.get('/ready').json().get('status') != 'corrupt'
    finally:
        pm.close_all()

    # Полностью битый файл без кэша (новый менеджер) — 503/corrupt (#116).
    registry.write_bytes(b'{broken')
    pm2 = ProjectManager(str(tmp_path))
    monkeypatch.setattr(app_module, '_pm', pm2)
    client2 = TestClient(app_module.app, headers={'Host': '127.0.0.1:19878'})
    try:
        response = client2.get('/ready')
        assert response.status_code == 503
        assert response.json()['status'] == 'corrupt'
        assert list(tmp_path.glob('projects.json.corrupt-*'))
    finally:
        pm2.close_all()
