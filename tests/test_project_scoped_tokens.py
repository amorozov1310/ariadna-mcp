"""Токены с привязкой к проектам (src/auth.py: TokenInfo.projects): файл
токенов, инструменты MCP (tools.py) и Web UI. Данные синтетические."""

import json
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.auth import TokenStore, main as auth_cli
from src.core.project_manager import ProjectManager
from src.mcp_server.tools import execute_tool, semantic_search_payload
from tests.license_helper import install_team_license

HOST = {'Host': '127.0.0.1:19878'}
NOT_FOUND = "Error: project '{}' not found. Available: {}"


# ------------------------------------------------------------ файл токенов

def test_unscoped_token_file_is_unchanged(tmp_path):
    store = TokenStore(tmp_path)
    info, token = store.create('Иван', 'admin')
    raw = json.loads((tmp_path / 'tokens.json').read_text(encoding='utf-8'))
    assert 'projects' not in raw[0]                  # файл как до появления привязки
    assert info.projects is None and not info.scoped
    assert info.can_see('любой') and info.allowed_projects() is None
    assert TokenStore(tmp_path).verify(token).projects is None


def test_scoped_token_round_trip_and_matching(tmp_path, monkeypatch):
    install_team_license(monkeypatch, tmp_path)
    store = TokenStore(tmp_path)
    info, token = store.create('Клиент', 'user', ['Alpha', 'beta', 'ALPHA'])
    assert info.projects == ['Alpha', 'beta']        # повторы без учёта регистра убраны
    raw = json.loads((tmp_path / 'tokens.json').read_text(encoding='utf-8'))
    assert raw[0]['projects'] == ['Alpha', 'beta']
    loaded = TokenStore(tmp_path).verify(token)
    assert loaded.projects == ['Alpha', 'beta'] and loaded.scoped
    assert loaded.can_see('alpha') and loaded.can_see('BETA') and not loaded.can_see('gamma')
    assert loaded.allowed_projects() == frozenset({'alpha', 'beta'})

    class P:
        def __init__(self, id):
            self.id = id
    assert [p.id for p in loaded.visible_projects([P('Alpha'), P('gamma'), P('beta')])] == ['Alpha', 'beta']
    # Пустой список равен отсутствию привязки.
    unscoped, _ = store.create('Все', 'user', [])
    assert unscoped.projects is None


@pytest.mark.parametrize('projects', ['alpha', [''], [' a'], [1], ['a/b'], ['..'], ['a'] * 101,
                                      [f'p{i}' for i in range(101)]])
def test_create_rejects_invalid_projects(tmp_path, projects):
    with pytest.raises(ValueError):
        TokenStore(tmp_path).create('X', 'user', projects)
    assert not (tmp_path / 'tokens.json').exists()


@pytest.mark.parametrize('projects', ['alpha', [''], [1], [None], ['a b'], {'a': 1},
                                      [f'p{i}' for i in range(101)]])
def test_invalid_projects_field_fails_closed(tmp_path, projects):
    store = TokenStore(tmp_path)
    _, token = store.create('Клиент', 'admin')
    path = tmp_path / 'tokens.json'
    raw = json.loads(path.read_text(encoding='utf-8'))
    raw[0]['projects'] = projects
    path.write_text(json.dumps(raw), encoding='utf-8')
    reloaded = TokenStore(tmp_path)
    assert reloaded.enabled() and reloaded.verify(token) is None


def test_null_and_empty_projects_in_file_mean_unscoped(tmp_path):
    store = TokenStore(tmp_path)
    _, token = store.create('Клиент', 'admin')
    path = tmp_path / 'tokens.json'
    for value in (None, []):
        raw = json.loads(path.read_text(encoding='utf-8'))
        raw[0]['projects'] = value
        path.write_text(json.dumps(raw), encoding='utf-8')
        assert TokenStore(tmp_path).verify(token).projects is None


def test_last_used_write_keeps_scope(tmp_path):
    store = TokenStore(tmp_path)
    _, token = store.create('Клиент', 'user', ['alpha'])
    assert store.verify(token).last_used
    assert TokenStore(tmp_path).verify(token).projects == ['alpha']


def test_cli_scoped_create_and_list(tmp_path, capsys):
    assert auth_cli(['--data-dir', str(tmp_path), 'create', '--name', 'Робот', '--role', 'user',
                     '--project', 'alpha', '--project', 'beta']) == 0
    token = capsys.readouterr().out.splitlines()[1]
    assert TokenStore(tmp_path).verify(token).projects == ['alpha', 'beta']
    auth_cli(['--data-dir', str(tmp_path), 'list'])
    assert 'проекты: alpha, beta' in capsys.readouterr().out
    assert auth_cli(['--data-dir', str(tmp_path), 'create', '--name', 'Ещё', '--project', 'a/b']) == 1


# ------------------------------------------------------------ MCP (tools.py)

@pytest.fixture
def pm():
    with tempfile.TemporaryDirectory() as tmpdir:
        manager = ProjectManager(tmpdir)
        for pid in ('alpha', 'beta', 'typical'):
            manager.create_project(pid, pid.title())
        manager.set_base_project('alpha', 'typical')
        manager.set_comparison('beta', '', 'typical')
        try:
            yield manager
        finally:
            manager.close_all()


A = frozenset({'alpha'})


def test_list_projects_is_filtered(pm):
    full = execute_tool(pm, 'list_projects', {})
    assert 'alpha' in full and 'beta' in full and 'typical' in full
    scoped = execute_tool(pm, 'list_projects', {}, A)
    assert 'alpha' in scoped and 'beta' not in scoped and 'typical' not in scoped
    assert 'Projects (1)' in scoped
    assert execute_tool(pm, 'list_projects', {}, frozenset({'нет'})).startswith('No projects found')


def test_foreign_project_is_byte_identical_to_missing(pm):
    foreign = execute_tool(pm, 'get_index_status', {'project_id': 'beta'}, A)
    missing = execute_tool(pm, 'get_index_status', {'project_id': 'zzz'}, A)
    assert foreign == NOT_FOUND.format('beta', 'alpha')
    assert foreign.replace('beta', 'zzz') == missing
    assert 'beta' not in missing
    # Регистр id не обходит привязку.
    assert execute_tool(pm, 'get_index_status', {'project_id': 'BETA'}, A) == NOT_FOUND.format('BETA', 'alpha')
    assert 'Status' in execute_tool(pm, 'get_index_status', {'project_id': 'ALPHA'}, A)
    # Без привязки поведение прежнее.
    assert 'Status' in execute_tool(pm, 'get_index_status', {'project_id': 'beta'})


def test_default_project_is_the_only_visible_one(pm):
    assert 'multiple projects' in execute_tool(pm, 'get_index_status', {})
    assert 'Status' in execute_tool(pm, 'get_index_status', {}, frozenset({'beta'}))
    both = execute_tool(pm, 'get_index_status', {}, frozenset({'beta', 'alpha'}))
    assert 'project_id is required' in both and 'typical' not in both
    assert execute_tool(pm, 'get_index_status', {}, frozenset({'x'})).startswith('Error: no projects')


def test_semantic_search_respects_scope(pm):
    assert semantic_search_payload(pm, {'project_id': 'beta', 'query': 'x'}, A) == \
        NOT_FOUND.format('beta', 'alpha')


def test_platform_help_project_is_checked(pm):
    foreign = execute_tool(pm, 'platform_help', {'project_id': 'beta', 'query': 'Массив'}, A)
    assert foreign == execute_tool(pm, 'platform_help', {'project_id': 'zzz', 'query': 'Массив'},
                                   A).replace('zzz', 'beta')
    assert 'не найден' in foreign


def test_base_and_release_outside_scope_are_refused(pm):
    # База проекта alpha — typical: без доступа к ней сравнение закрыто.
    for tool in ('diff_from_base', 'update_conflicts'):
        text = execute_tool(pm, tool, {'project_id': 'alpha', 'release_project': 'beta'}, A)
        assert text.startswith('Error:') and 'доступ к базовому проекту' in text
        assert 'typical' not in text
    # База видна, но явно названный релиз вне привязки — как несуществующий.
    both = frozenset({'alpha', 'typical'})
    text = execute_tool(pm, 'update_conflicts', {'project_id': 'alpha', 'release_project': 'beta'}, both)
    # Тот же текст, что у ядра для несуществующего релиза (_get_update_conflicts).
    assert text == "Error: Проект «beta» не найден"
    # Релиз из настроек проекта вне привязки.
    pm.set_comparison('alpha', 'typical', 'beta')
    text = execute_tool(pm, 'update_conflicts', {'project_id': 'alpha'}, both)
    assert 'доступ к проекту нового релиза' in text and 'beta' not in text
    # Видимы оба — отказа по привязке нет (дальше обычная ошибка: индекс не готов).
    text = execute_tool(pm, 'update_conflicts', {'project_id': 'alpha'}, frozenset({'alpha', 'typical', 'beta'}))
    assert 'доступ' not in text


# ------------------------------------------------------------ Web UI

@pytest.fixture
def web(monkeypatch):
    from fastapi.testclient import TestClient
    from src.web import app as app_module
    with tempfile.TemporaryDirectory() as tmpdir:
        manager = ProjectManager(tmpdir)
        for pid in ('alpha', 'beta', 'typical'):
            manager.create_project(pid, pid.title())
        manager.set_base_project('alpha', 'typical')
        install_team_license(monkeypatch, manager.data_dir)
        store = TokenStore(manager.data_dir)
        tokens = {
            'admin': store.create('Админ', 'admin')[1],
            'scoped_admin': store.create('Админ клиента', 'admin', ['alpha'])[1],
            'scoped_user': store.create('Клиент', 'user', ['alpha'])[1],
            'scoped_beta': store.create('Другой', 'user', ['beta'])[1],
        }
        previous = app_module._pm
        app_module.set_pm(manager)
        try:
            yield manager, TestClient(app_module.app, headers=HOST), \
                {k: {'Authorization': f'Bearer {v}'} for k, v in tokens.items()}
        finally:
            app_module.set_pm(previous)
            manager.close_all()


def test_web_foreign_project_pages_and_api_are_404(web):
    _, client, h = web
    for path in ('/projects/beta', '/projects/BETA/settings', '/projects/beta/search?q=x',
                 '/projects/beta/glossary', '/projects/beta/playground', '/projects/beta/diff',
                 '/projects/beta/graph', '/projects/beta/checks'):
        assert client.get(path, headers=h['scoped_user']).status_code == 404, path
    for path in ('/api/projects/beta/status', '/api/projects/beta/manifest',
                 '/api/projects/beta/sources/main/manifest', '/api/projects/beta/diff/warming',
                 '/api/projects/beta/glossary/suggest?q=x'):
        assert client.get(path, headers=h['scoped_user']).status_code == 404, path
    for path in ('/api/projects/beta/reindex', '/api/projects/beta/sources/main/refresh',
                 '/api/projects/beta/sources/main/delta', '/api/projects/beta/playground',
                 '/api/projects/beta/glossary', '/api/projects/beta/comparison'):
        assert client.post(path, headers=h['scoped_user']).status_code == 404, path
    assert client.delete('/api/projects/beta', headers=h['scoped_admin']).status_code == 404
    # Свой проект и неограниченный токен работают как раньше.
    assert client.get('/projects/alpha', headers=h['scoped_user']).status_code == 200
    assert client.get('/api/projects/alpha/manifest', headers=h['scoped_user']).status_code == 200
    assert client.get('/projects/beta', headers=h['admin']).status_code == 200
    # Чужой проект неотличим от несуществующего по коду.
    assert client.get('/api/projects/zzz/status', headers=h['scoped_user']).status_code == 404


def test_web_lists_show_only_visible_projects(web):
    _, client, h = web
    page = client.get('/', headers=h['scoped_user']).text
    assert 'alpha' in page and 'beta' not in page.replace('Alpha', '') and 'typical' not in page
    full = client.get('/', headers=h['admin']).text
    assert '/projects/beta' in full and '/projects/typical' in full
    ready = client.get('/ready', headers=h['scoped_user']).json()
    assert [p['id'] for p in ready['projects']] == ['alpha']
    assert client.get('/ready?project=beta', headers=h['scoped_user']).status_code == 404
    assert client.get('/ready?project=alpha', headers=h['scoped_user']).status_code in (200, 503)
    assert len(client.get('/ready', headers=h['admin']).json()['projects']) == 3


def test_web_playground_passes_scope(web):
    _, client, h = web
    out = client.post('/api/projects/alpha/playground', headers=h['scoped_user'],
                      json={'tool': 'list_projects', 'params': {}}).json()
    assert 'alpha' in out['result'] and 'beta' not in out['result']
    out = client.post('/api/projects/alpha/playground', headers=h['scoped_user'],
                      json={'tool': 'update_conflicts', 'params': {'release_project': 'beta'}}).json()
    assert out['is_error'] and 'доступ к базовому проекту' in out['result']
    assert 'typical' not in out['result']


def test_web_diff_with_foreign_base_or_release(web):
    manager, client, h = web
    # База alpha — typical, токен её не видит: отказ без содержимого.
    for path in ('/projects/alpha/diff', '/projects/alpha/diff/update',
                 '/projects/alpha/diff/export', '/projects/alpha/diff/update/export'):
        res = client.get(path, headers=h['scoped_user'])
        assert res.status_code == 403, path
        assert 'базовому проекту' in res.text
    # Явно названный чужой релиз — 404.
    assert client.get('/projects/alpha/diff/update?release=beta', headers=h['scoped_admin']).status_code in (403, 404)
    # Выбор чужой базы или релиза — как несуществующего.
    res = client.post('/api/projects/alpha/comparison', headers=h['scoped_admin'],
                      data={'base_project': 'beta', 'release_project': ''})
    assert res.status_code == 400 and "Project 'beta' not found" in res.text
    res = client.post('/api/projects/alpha/base', headers=h['scoped_admin'], data={'base_project': 'beta'})
    assert res.status_code == 400
    assert manager.get_project('alpha').base_project == 'typical'
    # Неограниченный администратор меняет сравнение как раньше.
    res = client.post('/api/projects/alpha/base', headers=h['admin'], data={'base_project': 'beta'},
                      follow_redirects=False)
    assert res.status_code == 303


def test_web_scoped_admin_cannot_do_server_wide_actions(web):
    manager, client, h = web
    me = h['scoped_admin']
    assert client.post('/api/projects', headers=me, data={'project_id': 'new1', 'name': 'n'}).status_code == 403
    assert client.get('/projects/new', headers=me).status_code == 403
    assert client.get('/admin/tokens', headers=me).status_code == 403
    assert client.post('/api/admin/tokens', headers=me, data={'name': 'x'}).status_code == 403
    assert client.post('/api/admin/tokens/xx/revoke', headers=me).status_code == 403
    assert client.get('/admin/license', headers=me).status_code == 403
    assert client.post('/api/admin/license', headers=me, data={'key': 'x'}).status_code == 403
    assert client.get('/admin/platform-help', headers=me).status_code == 403
    assert client.post('/api/admin/platform-help/8.3.27.1/delete', headers=me).status_code == 403
    assert manager.list_projects() and len(manager.list_projects()) == 3
    # Но свой проект — настройки, словарь, переиндексация.
    assert client.post('/api/projects/alpha/update', headers=me,
                       data={'name': 'Новое имя', 'description': 'd'},
                       follow_redirects=False).status_code == 303
    assert manager.get_project('alpha').name == 'Новое имя'
    assert client.get('/projects/alpha/glossary', headers=me).status_code == 200
    assert client.post('/api/projects/alpha/reindex', headers=me).status_code != 403
    # Участник с привязкой по-прежнему не меняет настройки.
    assert client.post('/api/projects/alpha/update', headers=h['scoped_user'],
                       data={'name': 'Взлом'}).status_code == 403
    # Неограниченный администратор — всё.
    assert client.get('/admin/tokens', headers=h['admin']).status_code == 200
    assert client.post('/api/projects', headers=h['admin'], data={'project_id': 'new1', 'name': 'n'},
                       follow_redirects=False).status_code == 303


def test_web_token_page_creates_scoped_token(web):
    manager, client, h = web
    page = client.get('/admin/tokens', headers=h['admin']).text
    assert 'name="projects"' in page and 'Alpha (alpha)' in page
    store = TokenStore(manager.data_dir)
    for t in store.list():
        store.revoke(t.id) if t.name in ('Другой', 'Админ клиента') else None
    res = client.post('/api/admin/tokens', headers=h['admin'], follow_redirects=False,
                      data={'name': 'Клиент 2', 'role': 'user', 'projects': ['alpha', 'typical']})
    assert res.status_code == 303 and 'error' not in res.headers['location']
    created = next(t for t in store.list() if t.name == 'Клиент 2')
    assert created.projects == ['alpha', 'typical']
    assert 'alpha, typical' in client.get('/admin/tokens', headers=h['admin']).text
    bad = client.post('/api/admin/tokens', headers=h['admin'], follow_redirects=False,
                      data={'name': 'Плохой', 'projects': ['a/b']})
    assert 'error=' in bad.headers['location']


def test_web_unscoped_user_unchanged(web):
    manager, client, h = web
    store = TokenStore(manager.data_dir)
    # Токен без привязки видит всё, как раньше (лимит лицензии — 10).
    _, token = store.create('Обычный', 'user')
    headers = {'Authorization': f'Bearer {token}'}
    assert client.get('/projects/beta', headers=headers).status_code == 200
    assert client.get('/', headers=headers).text.count('/projects/') >= 3


def test_web_foreign_404_page_does_not_leak_project(web):
    manager, client, h = web
    manager.update_project('beta', name='Секретный клиент Омега')
    headers = h['scoped_user']
    foreign = client.get('/projects/beta/search', headers=headers)
    missing = client.get('/projects/zzzz/search', headers=headers)
    assert foreign.status_code == missing.status_code == 404
    assert 'Омега' not in foreign.text and 'Омега' not in client.get('/projects/beta', headers=headers).text
    assert foreign.text.replace('beta', 'zzzz') == missing.text
    # Администратор без привязки видит имя в оболочке как раньше.
    assert 'Омега' in client.get('/projects/beta', headers=h['admin']).text


# ------------------------------------------------------------ MCP по HTTP

def test_mcp_over_http_applies_token_scope(monkeypatch):
    """Сквозная проверка: привязка доходит от MCPAuthMiddleware до инструментов."""
    pytest.importorskip('mcp.server.mcpserver')
    from fastapi.testclient import TestClient
    from src.auth import MCPAuthMiddleware
    from src.mcp_server.server import create_mcp_server
    from src.security import mcp_transport_security
    from tests.test_auth import _INIT, _MCP, _rpc
    monkeypatch.delenv('MCP_ALLOWED_HOSTS', raising=False)
    with tempfile.TemporaryDirectory() as tmpdir:
        pm = ProjectManager(tmpdir)
        pm.create_project('alpha', 'alpha')
        pm.create_project('beta', 'beta')
        install_team_license(monkeypatch, tmpdir)
        store = TokenStore(tmpdir)
        _, admin = store.create('Админ', 'admin')
        _, scoped = store.create('Клиент', 'user', ['alpha'])
        try:
            mcp = create_mcp_server(pm)
            app = MCPAuthMiddleware(mcp.streamable_http_app(
                host='0.0.0.0', transport_security=mcp_transport_security()), store)
            with TestClient(app) as client:
                def call(token, name, args):
                    h = {**_MCP, 'Authorization': f'Bearer {token}'}
                    resp = client.post('/mcp', json=_INIT, headers=h)
                    assert resp.status_code == 200, resp.text
                    if resp.headers.get('mcp-session-id'):
                        h['mcp-session-id'] = resp.headers['mcp-session-id']
                    client.post('/mcp', json={'jsonrpc': '2.0', 'method': 'notifications/initialized'},
                                headers=h)
                    _, msg = _rpc(client, h, {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                                              'params': {'name': name, 'arguments': args}})
                    return msg['result']['content'][0]['text']

                listed = call(scoped, 'list_projects', {})
                assert 'alpha' in listed and 'beta' not in listed
                foreign = call(scoped, 'get_index_status', {'project_id': 'beta'})
                missing = call(scoped, 'get_index_status', {'project_id': 'zzzz'})
                assert foreign == missing.replace('zzzz', 'beta')
                assert 'beta' not in foreign.split('Available:')[1]
                # без project_id — единственный видимый проект, а не ошибка выбора
                assert 'not found' not in call(scoped, 'get_index_status', {})
                both = call(admin, 'list_projects', {})
                assert 'alpha' in both and 'beta' in both
        finally:
            pm.close_all()


# ------------------------------------------------ JSON-API токенов (кабинет SaaS)

def test_token_json_api_create_list_revoke(web):
    manager, client, auth = web
    resp = client.post('/api/admin/v1/tokens', headers=auth['admin'],
                       json={'name': 'Робот клиента', 'role': 'user', 'projects': ['alpha']})
    assert resp.status_code == 201 and resp.headers['cache-control'] == 'no-store'
    created = resp.json()
    assert created['token'].startswith('ar_') and created['projects'] == ['alpha']
    assert created['role'] == 'user' and 'hash' not in created
    robot = {'Authorization': f"Bearer {created['token']}"}
    # Новый токен работает и видит только свой проект.
    assert client.get('/api/projects/alpha/status', headers=robot).status_code == 200
    assert client.get('/api/projects/beta/status', headers=robot).status_code == 404

    listed = client.get('/api/admin/v1/tokens', params={'project': 'ALPHA'}, headers=auth['admin']).json()
    names = {t['name'] for t in listed['tokens']}
    assert 'Робот клиента' in names and 'Другой' not in names and 'Админ' not in names
    assert listed['enabled'] is True and listed['used'] >= 5
    assert all('token' not in t and 'hash' not in t for t in listed['tokens'])

    revoked = client.post(f"/api/admin/v1/tokens/{created['id']}/revoke", headers=auth['admin'])
    assert revoked.status_code == 200 and revoked.json()['id'] == created['id']
    assert client.get('/api/projects/alpha/status', headers=robot).status_code == 401
    assert client.post(f"/api/admin/v1/tokens/{created['id']}/revoke", headers=auth['admin']).status_code == 404


def test_token_json_api_is_server_admin_only_and_validates(web):
    _, client, auth = web
    body = {'name': 'X', 'role': 'user', 'projects': ['alpha']}
    for who in ('scoped_admin', 'scoped_user'):
        assert client.post('/api/admin/v1/tokens', headers=auth[who], json=body).status_code == 403
        assert client.get('/api/admin/v1/tokens', headers=auth[who]).status_code == 403
    assert client.post('/api/admin/v1/tokens', json=body).status_code == 401
    bad = [{'name': '', 'role': 'user'}, {'name': 'X', 'role': 'root'},
           {'name': 'X', 'projects': ['a/b']}, ['not', 'object']]
    for payload in bad:
        assert client.post('/api/admin/v1/tokens', headers=auth['admin'], json=payload).status_code == 400
    assert client.post('/api/admin/v1/tokens', headers={**auth['admin'], 'Content-Type': 'application/json'},
                       content=b'{').status_code == 400


def test_token_json_api_does_not_enable_auth(monkeypatch):
    """Первый токен включает вход для всех — через API его создать нельзя."""
    from fastapi.testclient import TestClient
    from src.web import app as app_module
    with tempfile.TemporaryDirectory() as tmpdir:
        manager = ProjectManager(tmpdir)
        previous = app_module._pm
        app_module.set_pm(manager)
        try:
            client = TestClient(app_module.app, headers=HOST)
            resp = client.post('/api/admin/v1/tokens', json={'name': 'X'})
            assert resp.status_code == 409
            assert not TokenStore(manager.data_dir).enabled()
        finally:
            app_module.set_pm(previous)
            manager.close_all()
