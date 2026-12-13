"""Вход в Web UI по одноразовой ссылке от кабинета (src/web_sessions.py)."""

import pytest

from src.web_sessions import WebSessions

from test_project_scoped_tokens import HOST, web  # noqa: F401  (фикстура)


def _token_id(client, admin, name):
    items = client.get('/api/admin/v1/tokens', headers=admin).json()
    items = items.get('tokens', items) if isinstance(items, dict) else items
    return next(t['id'] for t in items if t['name'] == name)


def _link(client, admin, token_id, next_path='/'):
    r = client.post(f'/api/admin/v1/tokens/{token_id}/web-login', headers=admin, json={'next': next_path})
    assert r.status_code == 200, r.text
    assert r.headers['cache-control'] == 'no-store' and r.json()['expires_in'] == 60
    return r.json()['path']


def test_ticket_opens_scoped_session_once(web):  # noqa: F811
    manager, client, h = web
    tid = _token_id(client, h['admin'], 'Клиент')
    path = _link(client, h['admin'], tid, '/projects/alpha')
    client.cookies.clear()
    r = client.get(path, follow_redirects=False)
    assert r.status_code == 303 and r.headers['location'] == '/projects/alpha'
    cookie = r.cookies.get('ariadna_token')
    assert cookie and cookie.startswith('ws1.') and 'samesite=lax' in r.headers['set-cookie'].lower()
    assert client.get('/projects/alpha', follow_redirects=False).status_code == 200
    assert client.get('/projects/beta', follow_redirects=False).status_code == 404     # привязка токена
    assert client.get('/admin/tokens', follow_redirects=False).status_code == 403
    client.cookies.clear()
    again = client.get(path, follow_redirects=False)                                   # билет одноразовый
    assert again.headers['location'] == '/login?error=ticket'
    assert 'устарела или уже использована' in client.get('/login?error=ticket').text


def test_session_ends_with_token_revoke(web):  # noqa: F811
    manager, client, h = web
    tid = _token_id(client, h['admin'], 'Клиент')
    path = _link(client, h['admin'], tid)
    client.cookies.clear()
    client.get(path, follow_redirects=False)
    assert client.get('/projects/alpha', follow_redirects=False).status_code == 200
    jar = dict(client.cookies)
    assert client.post(f'/api/admin/v1/tokens/{tid}/revoke', headers=h['admin']).status_code == 200
    client.cookies.clear()
    for k, v in jar.items():
        client.cookies.set(k, v)
    assert client.get('/projects/alpha', follow_redirects=False).status_code == 303          # снова на вход


def test_web_login_api_is_server_admin_only_and_user_tokens_only(web):  # noqa: F811
    manager, client, h = web
    tid = _token_id(client, h['admin'], 'Клиент')
    admin_tid = _token_id(client, h['admin'], 'Админ')
    for who in ('scoped_user', 'scoped_admin'):
        r = client.post(f'/api/admin/v1/tokens/{tid}/web-login', headers=h[who], json={})
        assert r.status_code == 403
    assert client.post(f'/api/admin/v1/tokens/{admin_tid}/web-login', headers=h['admin'], json={}).status_code == 409
    assert client.post('/api/admin/v1/tokens/nope/web-login', headers=h['admin'], json={}).status_code == 404
    path = _link(client, h['admin'], tid, '//evil.test/x')
    client.cookies.clear()
    assert client.get(path, follow_redirects=False).headers['location'] == '/'               # чужой адрес — нет


@pytest.mark.parametrize('bad', ['', 'x', 'a.b', 'ws1.' + 'a' * 40, 'a' * 600])
def test_forged_tickets_and_sessions_are_rejected(tmp_path, bad):
    ws = WebSessions(tmp_path)
    good = ws.ticket('id1')
    assert ws.redeem(bad) is None and ws.session_token_id(bad) is None
    body, sig = good.split('.')
    assert ws.redeem(body + '.' + sig[:-2] + 'AA') is None
    other = WebSessions(tmp_path / 'other')
    assert other.redeem(good) is None                                   # чужой ключ
    assert ws.redeem(good) == 'id1' and ws.redeem(good) is None


def test_ticket_and_session_expire(tmp_path):
    now = [1_000_000.0]
    ws = WebSessions(tmp_path, clock=lambda: now[0])
    ticket, session = ws.ticket('id1'), ws.session('id1')
    assert ws.session_token_id(session) == 'id1'
    now[0] += 61
    assert ws.redeem(ticket) is None
    now[0] += 12 * 3600
    assert ws.session_token_id(session) is None
    assert ws.session_token_id(session.replace('ws1.', 'ws1.x')) is None


def test_key_file_is_private(tmp_path):
    ws = WebSessions(tmp_path)
    assert not (tmp_path / '.web-session.key').exists()                 # ключа нет, пока нет ссылок
    ws.ticket('id1')
    import os
    import sys
    if sys.platform != 'win32':
        assert oct(os.stat(tmp_path / '.web-session.key').st_mode & 0o777) == '0o600'


def test_niti_brand_only_by_environment(web, monkeypatch):  # noqa: F811
    from src.web.app import templates
    manager, client, h = web
    page = client.get('/', headers=h['admin']).text
    assert 'brand-niti.css' not in page and 'brand-home' not in page           # локальный запуск — как раньше
    assert 'favicon-niti.svg' not in page and "setAttribute('data-theme', 'dark')" not in page
    monkeypatch.setitem(templates.env.globals, 'brand', 'niti')
    monkeypatch.setitem(templates.env.globals, 'brand_home', 'https://my.example.test')
    page = client.get('/', headers=h['admin']).text
    assert 'brand-niti.css' in page and 'href="https://my.example.test" class="navlink brand-home"' in page
    assert 'favicon-niti.svg' in page and "setAttribute('data-theme', 'dark')" in page   # тёмная по умолчанию
    # и внутри проекта — быстрый возврат в кабинет прямо в шапке (справа, у учётной
    # записи, в стиле разделов), не отдельной рамкой перед логотипом
    assert page.index('class="brand"') < page.index('class="navlink brand-home"')
    project_page = client.get('/projects/alpha', headers=h['admin']).text
    assert 'href="https://my.example.test" class="navlink brand-home"' in project_page
    assert '<small>niti</small>Ариадна' in page
    assert client.get('/static/brand-niti.css').status_code == 200
    assert client.get('/static/favicon-niti.svg').status_code == 200


def test_web_session_cannot_reindex_or_upload(web):  # noqa: F811
    manager, client, h = web
    tid = _token_id(client, h['admin'], 'Клиент')
    path = _link(client, h['admin'], tid)
    client.cookies.clear()
    client.get(path, follow_redirects=False)
    for denied in ('/api/projects/alpha/reindex', '/api/projects/alpha/sources/main/refresh',
                   '/api/projects/alpha/sources/main/delta', '/api/projects/alpha/platform-help'):
        r = client.post(denied, headers={'Accept': 'application/json'})
        assert r.status_code == 403 and 'из кабинета' in r.json()['detail'], denied
    assert client.post('/api/projects/alpha/reindex', headers=h['scoped_user']).status_code != 403  # токен — как раньше


def test_status_reports_index_bytes(web):  # noqa: F811
    manager, client, h = web
    body = client.get('/api/projects/alpha/status', headers=h['admin']).json()
    assert isinstance(body['index_bytes'], int) and body['index_bytes'] >= 0


def test_status_reports_compatibility_mode(web, monkeypatch):  # noqa: F811
    """Кабинет выбирает сборку расширения помощника по режиму совместимости базы."""
    manager, client, h = web
    monkeypatch.setattr(manager, 'platform_mode_known', lambda pid: False)
    assert client.get('/api/projects/alpha/status', headers=h['admin']).json()['compatibility_mode'] == ''
    monkeypatch.setattr(manager, 'platform_mode_known', lambda pid: True)
    monkeypatch.setattr(manager, 'platform_mode', lambda pid: 'Version8_3_24')
    assert client.get('/api/projects/alpha/status', headers=h['admin']).json()['compatibility_mode'] == 'Version8_3_24'


def test_account_menu_shows_person_not_token_name(web, monkeypatch):  # noqa: F811
    """Имя токена от кабинета «Web UI: <e-mail> (<организация>)» в шапке
    показывается по-человечески: инициал, e-mail, организация и роль."""
    from src.auth import TokenStore
    from src.web.app import _account, templates
    manager, client, h = web
    _, token = TokenStore(manager.data_dir).create('Web UI: user@example.test (demo-org)', 'user', ['alpha'])
    monkeypatch.setitem(templates.env.globals, 'brand_home', 'https://my.example.test')
    page = client.get('/projects/alpha', headers={'Authorization': f'Bearer {token}'}).text
    header = page[page.index('<header'):page.index('</header>')]
    assert 'Web UI' not in header
    assert '<span class="account-avatar" aria-hidden="true">U</span>' in header
    assert '<span class="account-name">user@example.test</span>' in header
    assert 'Организация: demo-org' in header and 'Роль: участник' in header
    assert 'Вернуться в кабинет niti' in header
    assert _account('Web UI: a@b.test') == {'who': 'a@b.test', 'org': '', 'initial': 'A'}
    assert _account('Клиент') == {'who': 'Клиент', 'org': '', 'initial': 'К'}
    assert _account('web ui — Иван (ООО «Пример»)')['org'] == 'ООО «Пример»'
    assert _account('')['initial'] == '?'
