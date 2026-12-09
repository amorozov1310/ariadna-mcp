"""Своя справка платформы проекта: копия с платформы клиента важнее общей."""

import tempfile

import pytest
from fastapi.testclient import TestClient

from src.auth import TokenStore
from src.core.project_manager import ProjectManager
from src.mcp_server.tools import execute_tool
from src.web import app as web
from tests.fixtures.generate_platform_help import context_book
from tests.license_helper import install_team_license

SHARED = '8.3.27.1'
OWN = '8.3.24.1'
HOST = {'Host': '127.0.0.1'}


@pytest.fixture
def pm():
    with tempfile.TemporaryDirectory() as tmpdir:
        manager = ProjectManager(tmpdir)
        manager.create_project('p1', 'p1')
        manager.create_project('p2', 'p2')
        try:
            yield manager
        finally:
            manager.close_all()


@pytest.fixture
def client(pm):
    previous = web._pm
    web.set_pm(pm)
    try:
        yield TestClient(web.app, headers=HOST)
    finally:
        web.set_pm(previous)


def _help(pm, project_id):
    return execute_tool(pm, 'platform_help', {'project_id': project_id, 'query': 'СтрНайти'})


def test_own_help_wins_over_shared(pm):
    pm.platform_help.build_from_bytes(SHARED, context_book('Общая копия.'))
    assert pm.platform_help_version('p1') == SHARED
    assert 'Общая копия.' in _help(pm, 'p1')

    pm.project_help_store('p1').build_from_bytes(OWN, context_book('Копия клиента.'))
    # Без выбранной версии — новейшая своя, даже если общая новее.
    assert pm.platform_help_version('p1') == OWN
    result = _help(pm, 'p1')
    assert f'Справка платформы {OWN}' in result and 'Копия клиента.' in result
    # Чужая справка другому проекту не видна.
    assert pm.platform_help_version('p2') == SHARED
    assert 'Копия клиента.' not in _help(pm, 'p2')
    assert pm.platform_help_versions('p1') == [SHARED, OWN]
    assert pm.platform_help_versions('p2') == [SHARED]


def test_shared_help_can_be_disabled(pm):
    pm.platform_help.build_from_bytes(SHARED, context_book('Общая копия.'))
    pm.shared_platform_help = False
    assert pm.platform_help_version('p1') == ''
    assert pm.platform_help_index('p1', SHARED) is None
    assert 'не загружена' in _help(pm, 'p1')
    assert pm.platform_help_versions('p1') == []

    pm.project_help_store('p1').build_from_bytes(OWN, context_book('Копия клиента.'))
    assert pm.platform_help_version('p1') == OWN
    assert 'Копия клиента.' in _help(pm, 'p1')


def test_own_help_removed_with_project(pm):
    store = pm.project_help_store('p1')
    store.build_from_bytes(OWN, context_book())
    assert store.path(OWN).is_file()
    pm.delete_project('p1')
    assert not store.root.exists()


def test_upload_by_api_selects_version(pm, client):
    response = client.post('/api/projects/p1/platform-help', data={'version': OWN},
                           files={'context': ('shcntx_ru.hbk', context_book('Копия клиента.'))})
    assert response.status_code == 200, response.text
    assert response.json()['version'] == OWN and response.json()['entries'] > 0
    assert pm.get_project('p1').platform_version == OWN
    listing = client.get('/api/projects/p1/platform-help').json()
    assert listing['version'] == OWN and listing['selected'] == OWN
    assert [item['version'] for item in listing['own']] == [OWN]
    assert 'Копия клиента.' in _help(pm, 'p1')
    assert client.get(f'/api/projects/p1/platform-help/{OWN}').status_code == 200
    assert client.get('/api/projects/p1/platform-help/8.3.25.1').status_code == 404

    # select=0 — только загрузить, версию проекта не менять.
    response = client.post('/api/projects/p1/platform-help', data={'version': '8.3.25.1', 'select': '0'},
                           files={'context': ('shcntx_ru.hbk', context_book())})
    assert response.status_code == 200, response.text
    assert pm.get_project('p1').platform_version == OWN

    removed = client.post(f'/api/projects/p1/platform-help/{OWN}/delete')
    assert removed.status_code == 200 and removed.json()['removed'] == OWN
    assert client.post(f'/api/projects/p1/platform-help/{OWN}/delete').status_code == 404


@pytest.mark.parametrize('data, files, status', [
    ({}, {'context': ('shcntx_ru.hbk', b'x')}, 400),                      # нет версии
    ({'version': OWN}, {}, 400),                                          # нет книги
    ({'version': 'восемь'}, {'context': ('shcntx_ru.hbk', b'x')}, 400),   # кривая версия
    ({'version': OWN}, {'context': ('shcntx_ru.hbk', b'not hbk')}, 400),  # не книга справки
    ({'version': OWN}, {'index': ('help.db', b'x')}, 400),                # готовый индекс — только администратору
])
def test_upload_rejects_bad_input(pm, client, data, files, status):
    response = client.post('/api/projects/p1/platform-help', data=data, files=files or {'x': ('a', b'')})
    assert response.status_code == status, response.text
    assert pm.project_help_store('p1').versions() == []
    assert pm.get_project('p1').platform_version == ''


def test_upload_unknown_project(client):
    response = client.post('/api/projects/nope/platform-help', data={'version': OWN},
                           files={'context': ('shcntx_ru.hbk', context_book())})
    assert response.status_code == 404
    assert client.get('/api/projects/nope/platform-help').status_code == 404


def test_project_token_uploads_only_own_project(pm, client, monkeypatch):
    install_team_license(monkeypatch, pm.data_dir)
    store = TokenStore(pm.data_dir)
    store.create('Админ', 'admin')
    _, robot = store.create('Робот p1', 'user', projects=['p1'])
    as_robot = {'Authorization': f'Bearer {robot}'}
    book = {'context': ('shcntx_ru.hbk', context_book('Копия клиента.'))}

    response = client.post('/api/projects/p1/platform-help', data={'version': OWN}, files=book,
                           headers=as_robot)
    assert response.status_code == 200, response.text
    assert client.post('/api/projects/p2/platform-help', data={'version': OWN}, files=book,
                       headers=as_robot).status_code == 404
    assert client.get('/api/projects/p2/platform-help', headers=as_robot).status_code == 404
    # Общая справка сервера по-прежнему только администратору.
    assert client.post('/api/admin/platform-help', data={'version': OWN}, files=book,
                       headers=as_robot).status_code == 403
