"""Учёт работы по токенам: вызовы, адреса, одновременные подключения."""
import json
import tempfile

import pytest

from src.auth import TokenStore
from src.core.project_manager import ProjectManager
from src.token_usage import ACTIVE_SEC, KEEP_DAYS, TokenUsage, client_address

from tests.license_helper import install_team_license
from tests.test_auth import _INIT, _MCP, _rpc

DAY = 86400
START = 1_800_000_000.0


class Clock:
    now = START

    def __call__(self):
        return self.now


def scope(address='203.0.113.5', session='', peer='172.18.0.1'):
    headers = [(b'x-forwarded-for', address.encode())]
    if session:
        headers.append((b'mcp-session-id', session.encode()))
    return {'client': (peer, 1), 'headers': headers}


def test_address_behind_proxy_and_direct():
    assert client_address(scope('203.0.113.5')) == '203.0.113.5'
    assert client_address(scope('10.9.9.9, 203.0.113.5')) == '203.0.113.5'      # дописал ближайший прокси
    # Клиент пришёл напрямую из интернета: заголовок он мог написать сам.
    assert client_address(scope('1.1.1.1', peer='8.8.4.4')) == '8.8.4.4'
    a, b = '2001:db8:1:2:aaaa::1', '2001:db8:1:2:bbbb::9'
    assert client_address(scope(a)) == client_address(scope(b)) != client_address(scope('2001:db8:1:3::1'))
    assert client_address(scope('мусор'.encode().decode('latin-1'))) == '172.18.0.1' and client_address({}) == ''


def test_counts_day_and_simultaneous_work(tmp_path):
    clock = Clock()
    usage = TokenUsage(tmp_path, clock)
    usage.record('t', scope('203.0.113.5', 'a'))
    usage.record('t', scope('203.0.113.5', 'b'))                   # второе окно агента
    clock.now += ACTIVE_SEC + 1
    usage.record('t', scope('203.0.113.6', 'c'))                   # другой адрес, но уже не одновременно
    today = usage.summary('t')['today']
    assert today == {'calls': 3, 'addresses': 2, 'peak_addresses': 1, 'peak_sessions': 2}
    usage.record('t', scope('203.0.113.7', 'd'))
    assert usage.summary('t')['today']['peak_addresses'] == 2
    assert usage.summary('другой')['total']['calls'] == 0


def test_survives_restart_without_addresses_on_disk(tmp_path):
    clock = Clock()
    first = TokenUsage(tmp_path, clock)
    first.record('t', scope())
    first.record('t', scope())
    first.flush()
    text = (tmp_path / 'token_usage.json').read_text(encoding='utf-8')
    assert '203.0.113.5' not in text
    second = TokenUsage(tmp_path, clock)
    second.record('t', scope())
    assert second.summary('t')['today'] == {'calls': 3, 'addresses': 1, 'peak_addresses': 1, 'peak_sessions': 1}
    # Новый день — новый ключ, прежние отпечатки стёрты; итог складывается по дням.
    clock.now += DAY
    second.record('t', scope('203.0.113.9'))
    second.flush()
    saved = json.loads((tmp_path / 'token_usage.json').read_text(encoding='utf-8'))
    assert saved['key'] != json.loads(text)['key'] and len(saved['seen']['t']) == 1
    total = second.summary('t')['total']
    assert (total['calls'], total['calls_max_day'], total['active_days'], total['addresses']) == (4, 3, 2, 1)
    clock.now += (KEEP_DAYS + 1) * DAY
    second.record('новый', scope())
    second.flush()
    assert set(json.loads((tmp_path / 'token_usage.json').read_text(encoding='utf-8'))['tokens']) == {'новый'}


def test_broken_or_foreign_file_never_breaks_calls(tmp_path):
    (tmp_path / 'token_usage.json').write_text('{"tokens": 5', encoding='utf-8')
    usage = TokenUsage(tmp_path, Clock())
    usage.writable = lambda: False                                 # каталогом владеет другой процесс
    usage.record('t', scope())
    usage.flush()
    assert usage.summary('t')['today']['calls'] == 1
    assert (tmp_path / 'token_usage.json').read_text(encoding='utf-8') == '{"tokens": 5'
    usage.writable = lambda: 1 / 0
    usage._saved_at = 0
    usage.record('t', scope())                                     # не бросает


def test_mcp_tool_calls_are_counted(monkeypatch):
    pytest.importorskip('mcp.server.mcpserver')
    from fastapi.testclient import TestClient

    from src.auth import MCPAuthMiddleware
    from src.mcp_server.server import create_mcp_server
    from src.security import mcp_transport_security
    monkeypatch.delenv('MCP_ALLOWED_HOSTS', raising=False)
    with tempfile.TemporaryDirectory() as tmpdir:
        pm = ProjectManager(tmpdir)
        pm.create_project('p1', 'p1')
        install_team_license(monkeypatch, tmpdir)
        store = TokenStore(tmpdir)
        store.create('Админ', 'admin')
        info, token = store.create('Разработчик', 'user')
        try:
            app = MCPAuthMiddleware(create_mcp_server(pm).streamable_http_app(
                host='0.0.0.0', transport_security=mcp_transport_security()), store)
            with TestClient(app) as client:
                for _ in range(2):                                 # два окна агента
                    h = {**_MCP, 'Authorization': f'Bearer {token}'}
                    h['mcp-session-id'] = client.post('/mcp', json=_INIT, headers=h).headers['mcp-session-id']
                    client.post('/mcp', json={'jsonrpc': '2.0', 'method': 'notifications/initialized'}, headers=h)
                    for name, args in (('list_projects', {}), ('semantic_search_code', {'query': 'x', 'project_id': 'p1'})):
                        assert _rpc(client, h, {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                                                'params': {'name': name, 'arguments': args}})[0] == 200
            today = store.usage.summary(info.id)['today']
            assert (today['calls'], today['addresses'], today['peak_sessions']) == (4, 1, 2)
        finally:
            pm.close_all()
