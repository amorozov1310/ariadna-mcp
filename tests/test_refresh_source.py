"""Обновление источника для робота выгрузки (src/web/routes_update.py):
одним запросом заменить выгрузку (по желанию), переиндексировать и дождаться
результата. Роль user достаточно."""

import io
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
import zlib
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.auth import TokenStore
from src.core.project_manager import ProjectManager
from src.core import source_delta
from tests.license_helper import install_team_license

FIXTURES = Path(__file__).parent / 'fixtures'
HOST = {'Host': '127.0.0.1:19878'}
MODULE = 'CommonModules/ЦеныСервер/Ext/Module.bsl'


def _zip(root: Path) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
        for f in root.rglob('*'):
            if f.is_file():
                z.write(f, f.relative_to(root).as_posix())
    return buf.getvalue()


@pytest.fixture
def web():
    from fastapi.testclient import TestClient
    from src.web import app as app_module
    with tempfile.TemporaryDirectory() as tmpdir:
        pm = ProjectManager(tmpdir)
        pm.create_project('p1', 'p1')
        shutil.copytree(FIXTURES / 'xml_ru', pm.projects_dir / 'p1' / 'sources' / 'main' / 'xml')
        pm.add_source('p1', 'main', 'Основная')
        pm.reindex('p1')
        previous = app_module._pm
        app_module.set_pm(pm)
        try:
            yield pm, TestClient(app_module.app, headers=HOST), Path(tmpdir)
        finally:
            app_module.set_pm(previous)
            pm.close_all()


def _procs(pm):
    return {r[0] for r in pm.get_db('p1').read_conn().execute('SELECT name FROM procedures')}


def _manifest_version(files):
    return hashlib.sha256(json.dumps(files, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':')).encode()).hexdigest()


def test_refresh_from_folder_waits_for_result(web):
    pm, client, _ = web
    module = pm.projects_dir / 'p1' / 'sources' / 'main' / 'xml' / MODULE
    module.write_text(module.read_text(encoding='utf-8-sig')
                      + '\nПроцедура ДобавленаРоботом() Экспорт\nКонецПроцедуры\n', encoding='utf-8-sig')
    resp = client.post('/api/projects/p1/sources/main/refresh')
    body = resp.json()
    assert resp.status_code == 200 and body['status'] == 'ready', body
    assert body['index']['total_procedures'] > 0 and 'duration_sec' in body
    assert 'ДобавленаРоботом' in _procs(pm)


def test_refresh_with_archive_replaces_dump(web):
    pm, client, tmp = web
    dump = tmp / 'новая выгрузка'
    shutil.copytree(FIXTURES / 'xml_ru', dump)
    module = dump / MODULE
    module.write_text(module.read_text(encoding='utf-8-sig')
                      + '\nПроцедура ИзАрхива() Экспорт\nКонецПроцедуры\n', encoding='utf-8-sig')
    resp = client.post('/api/projects/p1/sources/main/refresh',
                       files={'xml_archive': ('dump.zip', _zip(dump), 'application/zip')})
    assert resp.status_code == 200 and resp.json()['status'] == 'ready', resp.text
    assert 'ИзАрхива' in _procs(pm)


def test_delta_refresh_updates_one_file_and_indexes(web):
    pm, client, _ = web
    manifest = client.get('/api/projects/p1/sources/main/manifest').json()
    assert set(manifest) == {'version', 'templates', 'files'}
    assert manifest['templates'] == 'dcs'
    changed = MODULE
    path = pm.get_source_xml_path('p1', 'main') / Path(*changed.split('/'))
    payload = path.read_bytes() + '\nПроцедура НоваяРазница() Экспорт\nКонецПроцедуры\n'.encode()
    target_files = dict(manifest['files'])
    target_files[changed] = {'sha256': hashlib.sha256(payload).hexdigest(), 'size': len(payload)}
    target = {'version': _manifest_version(target_files), 'files': target_files}
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(changed, payload)
    archive.seek(0)
    response = client.post('/api/projects/p1/sources/main/delta', data={
        'base_version': manifest['version'], 'target_manifest': json.dumps(target, ensure_ascii=False),
        'wait': '1', 'timeout': '30'},
        files={'delta_archive': ('delta.zip', archive.getvalue(), 'application/zip')})
    assert response.status_code == 200, response.text
    assert response.json()['status'] == 'ready'
    assert 'НоваяРазница' in _procs(pm)


def test_delta_without_configuration_xml_clears_old_metadata(web):
    """Разница удалила Configuration.xml и файлы объектов: индекс не должен
    остаться ready со старыми объектами источника."""
    pm, client, _ = web
    conn = pm.get_db('p1').read_conn()
    assert conn.execute('SELECT COUNT(*) FROM metadata_objects').fetchone()[0] > 0
    manifest = client.get('/api/projects/p1/sources/main/manifest').json()
    keep = {name: spec for name, spec in manifest['files'].items() if name.endswith('Module.bsl')}
    assert 'Configuration.xml' not in keep and keep
    target = {'version': _manifest_version(keep), 'files': keep}
    response = client.post('/api/projects/p1/sources/main/delta', data={
        'base_version': manifest['version'], 'target_manifest': json.dumps(target, ensure_ascii=False),
        'wait': '1', 'timeout': '30'},
        files={'delta_archive': ('delta.zip', _zip_from_files({}), 'application/zip')})
    assert response.status_code == 200, response.text
    assert response.json()['status'] == 'ready'
    conn = pm.get_db('p1').read_conn()
    assert conn.execute('SELECT COUNT(*) FROM metadata_objects').fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM modules WHERE source_id='main'").fetchone()[0] > 0
    assert conn.execute('''SELECT COUNT(*) FROM module_text_fts
                           WHERE rowid NOT IN (SELECT id FROM modules)''').fetchone()[0] == 0


def test_delta_refresh_rejects_stale_manifest(web):
    _, client, _ = web
    manifest = client.get('/api/projects/p1/sources/main/manifest').json()
    target = {'version': _manifest_version(manifest['files']), 'files': manifest['files']}
    response = client.post('/api/projects/p1/sources/main/delta', data={
        'base_version': 'stale-version', 'target_manifest': json.dumps(target),
        'wait': '1', 'timeout': '30'}, files={'delta_archive': ('delta.zip', b'', 'application/zip')})
    assert response.status_code == 409
    assert 'заново' in response.json()['detail']


def test_empty_delta_reindexes_a_stale_index(web):
    pm, client, _ = web
    path = pm.get_source_xml_path('p1', 'main') / Path(*MODULE.split('/'))
    path.write_bytes(path.read_bytes() + '\nПроцедура ДискОпережаетИндекс() Экспорт\nКонецПроцедуры\n'.encode())
    manifest = client.get('/api/projects/p1/sources/main/manifest').json()
    target = {'version': _manifest_version(manifest['files']), 'files': manifest['files']}
    empty_archive = io.BytesIO()
    with zipfile.ZipFile(empty_archive, 'w'):
        pass
    response = client.post('/api/projects/p1/sources/main/delta', data={
        'base_version': manifest['version'], 'target_manifest': json.dumps(target),
        'wait': '1', 'timeout': '30'},
        files={'delta_archive': ('empty.zip', empty_archive.getvalue(), 'application/zip')})
    assert response.status_code == 200, response.text
    assert 'ДискОпережаетИндекс' in _procs(pm)


def test_first_delta_populates_source_without_dump(web):
    pm, client, _ = web
    pm.add_source('p1', 'empty', 'Пустой')
    baseline = client.get('/api/projects/p1/sources/empty/manifest').json()
    assert baseline['files'] == {}
    payloads = {}
    for file in (FIXTURES / 'xml_ru').rglob('*'):
        if file.is_file() and not file.name.startswith('Template.'):
            payloads[file.relative_to(FIXTURES / 'xml_ru').as_posix()] = file.read_bytes()
    target_files = {name: {'sha256': hashlib.sha256(data).hexdigest(), 'size': len(data)}
                    for name, data in payloads.items()}
    target = {'version': _manifest_version(target_files), 'files': target_files}
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as zf:
        for name, data in payloads.items():
            zf.writestr(name, data)
    response = client.post('/api/projects/p1/sources/empty/delta', data={
        'base_version': baseline['version'], 'target_manifest': json.dumps(target, ensure_ascii=False),
        'wait': '1', 'timeout': '30'}, files={'delta_archive': ('first.zip', archive.getvalue(), 'application/zip')})
    assert response.status_code == 200, response.text
    assert response.json()['status'] == 'ready'
    assert pm.get_db('p1').read_conn().execute(
        "SELECT COUNT(*) FROM modules WHERE source_id='empty'").fetchone()[0] > 0


def test_delta_body_limit_is_checked_before_form_parse(web, monkeypatch):
    _, client, _ = web
    monkeypatch.setenv('ARIADNA_DELTA_MAX_BODY', '32')
    response = client.post('/api/projects/p1/sources/main/delta', data={
        'base_version': 'unused', 'target_manifest': '{}'},
        files={'delta_archive': ('delta.zip', b'archive contents', 'application/zip')})
    assert response.status_code == 413, response.text


def test_delta_manifest_part_limit_is_enforced_during_form_parse(web, monkeypatch):
    _, client, _ = web
    import src.web.routes_update as routes_update
    monkeypatch.setattr(routes_update, '_MAX_MANIFEST_TEXT', 32)
    response = client.post('/api/projects/p1/sources/main/delta', data={
        'base_version': 'unused', 'target_manifest': 'x' * 128,
        'wait': '0', 'timeout': '1'},
        files={'delta_archive': ('delta.zip', b'', 'application/zip')})
    assert response.status_code == 413, response.text


def test_manifest_recovers_pending_transaction_before_returning_version(web, monkeypatch):
    pm, client, _ = web
    before = client.get('/api/projects/p1/sources/main/manifest').json()
    rel = MODULE
    path = pm.get_source_xml_path('p1', 'main') / Path(*rel.split('/'))
    old_bytes = path.read_bytes()
    new_bytes = old_bytes + b'\n// changed\n'
    files = dict(before['files'])
    files[rel] = {'sha256': hashlib.sha256(new_bytes).hexdigest(), 'size': len(new_bytes)}
    target = {'version': _manifest_version(files), 'files': files}
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, 'w') as zf:
        zf.writestr(rel, new_bytes)
    archive.seek(0)
    workspace = pm._source_delta_workspace('p1', 'main')

    def fail_at(point):
        if point == 'e':
            raise RuntimeError('simulated crash after installing files')

    real_recover = source_delta.recover
    recover_calls = 0

    def fail_rollback(*args, **kwargs):
        nonlocal recover_calls
        recover_calls += 1
        if recover_calls == 1:
            return real_recover(*args, **kwargs)
        raise OSError('rollback unavailable')

    monkeypatch.setattr(source_delta, '_checkpoint', fail_at)
    monkeypatch.setattr(source_delta, 'recover', fail_rollback)
    with pytest.raises(OSError):
        source_delta.apply(pm.get_source_xml_path('p1', 'main'), archive, target,
                           before['version'], before, workspace)
    assert path.read_bytes() == new_bytes
    monkeypatch.setattr(source_delta, 'recover', real_recover)
    after = client.get('/api/projects/p1/sources/main/manifest')
    assert after.status_code == 200
    assert after.json()['version'] == before['version']
    assert path.read_bytes() == old_bytes
    assert not source_delta._journal_path(workspace).exists()


def test_refresh_never_reports_ready_when_reindex_is_already_running(web, monkeypatch):
    pm, client, _ = web
    monkeypatch.setattr(pm, 'reindex_async', lambda *_a, **_kw: {'status': 'already_running'})
    response = client.post('/api/projects/p1/sources/main/refresh', data={'timeout': '1'})
    assert response.status_code == 409
    assert response.json()['status'] == 'busy'


def test_refresh_without_archive_refuses_failed_journal_recovery(web, monkeypatch):
    pm, client, _ = web
    monkeypatch.setattr(source_delta, 'recover', lambda *args, **kwargs: False)
    monkeypatch.setattr(pm, 'reindex_async',
                        lambda *args, **kwargs: pytest.fail('переиндексация не должна запускаться'))
    response = client.post('/api/projects/p1/sources/main/refresh', data={'wait': '0'})
    assert response.status_code == 409
    assert response.json().get('status') != 'started'


def test_refresh_retries_already_running_until_launch_succeeds(web, monkeypatch):
    pm, client, _ = web
    real_reindex = pm.reindex_async
    calls = 0

    def busy_once(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return {'status': 'already_running'}
        return real_reindex(*args, **kwargs)

    monkeypatch.setattr(pm, 'reindex_async', busy_once)
    response = client.post('/api/projects/p1/sources/main/refresh', data={'timeout': '5'})
    assert response.status_code == 200, response.text
    assert response.json()['status'] == 'ready'
    assert calls >= 2


def test_refresh_wait_zero_retries_launch_race_without_waiting_for_completion(web, monkeypatch):
    pm, client, _ = web
    real_reindex = pm.reindex_async
    calls = 0

    def busy_once(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return {'status': 'already_running'}
        return real_reindex(*args, **kwargs)

    monkeypatch.setattr(pm, 'reindex_async', busy_once)
    response = client.post('/api/projects/p1/sources/main/refresh',
                           data={'wait': '0', 'timeout': '5'})
    assert response.status_code == 202, response.text
    assert response.json()['status'] == 'started'
    assert calls >= 2


def test_manifest_and_ui_update_do_not_observe_or_change_delta_midflight(web):
    pm, client, _ = web
    lock = pm._reindex_lock('p1')
    assert lock.acquire(blocking=False)
    try:
        assert client.get('/api/projects/p1/sources/main/manifest').status_code == 409
        response = client.post('/api/projects/p1/sources/main/update', data={'label': 'new label'})
        assert response.status_code == 409
    finally:
        lock.release()


def test_refresh_route_no_longer_accepts_delta_archive_parameter():
    import inspect
    from src.web.routes_update import refresh_source

    assert 'delta_archive' not in inspect.signature(refresh_source).parameters


def test_full_tree_update_invalidates_cached_source_hashes(web):
    pm, client, _ = web
    before = client.get('/api/projects/p1/sources/main/manifest').json()
    cache = pm._source_manifest_cache_path('p1', 'main')
    assert cache.exists()
    rel = MODULE
    old_path = pm.get_source_xml_path('p1', 'main') / Path(*rel.split('/'))
    old_stat = old_path.stat()
    old_bytes = old_path.read_bytes()
    new_bytes = bytes([old_bytes[0] ^ 1]) + old_bytes[1:]
    assert len(new_bytes) == old_stat.st_size
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, 'w') as zf:
        zf.writestr(rel, new_bytes)
    archive.seek(0)
    pm.update_source('p1', 'main', xml_archive=archive, xml_archive_filename='replacement.zip')
    assert not cache.exists()
    replaced = pm.get_source_xml_path('p1', 'main') / Path(*rel.split('/'))
    current_stat = replaced.stat()
    os.utime(replaced, ns=(current_stat.st_atime_ns, old_stat.st_mtime_ns))
    replaced = replaced.stat()
    assert replaced.st_size == old_stat.st_size and replaced.st_mtime_ns == old_stat.st_mtime_ns
    after = pm.source_file_manifest('p1', 'main')
    assert after['version'] != before['version']
    assert after['files'][rel]['sha256'] != before['files'][rel]['sha256']


def test_source_update_keeps_files_unchanged_when_manifest_cache_is_busy(web, monkeypatch):
    from src.core import project_manager as pm_module
    from src.core.fs_safety import RemovalResult

    pm, _, _ = web
    xml = pm.projects_dir / 'p1' / 'sources' / 'main' / 'xml'
    configuration = xml / 'Configuration.xml'
    old_bytes = configuration.read_bytes()
    cache = pm._source_manifest_cache_path('p1', 'main')
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text('{}', encoding='utf-8')
    archive = io.BytesIO(_zip_from_files({'Configuration.xml': b'<Configuration changed="true"/>'}))
    original = pm_module.remove_path_safely

    def held(path, *args, **kwargs):
        if Path(path) == cache:
            return RemovalResult(False, 'кэш занят')
        return original(path, *args, **kwargs)

    monkeypatch.setattr(pm_module, 'remove_path_safely', held)
    with pytest.raises(OSError):
        pm.update_source('p1', 'main', xml_archive=archive, xml_archive_filename='replacement.zip')
    assert configuration.read_bytes() == old_bytes
    assert pm.get_project('p1').sources[0].xml_path == 'sources/main/xml'


def test_full_tree_update_recovers_old_delta_journal_first(web):
    pm, _, _ = web
    root = pm.get_source_xml_path('p1', 'main')
    old_path = root / Path(*MODULE.split('/'))
    old_bytes = old_path.read_bytes()
    old_path.write_bytes(b'partial-delta')
    workspace = pm._source_delta_workspace('p1', 'main')
    backup = workspace / 'rollback-pending'
    backup_path = backup / Path(*MODULE.split('/'))
    backup_path.parent.mkdir(parents=True)
    backup_path.write_bytes(old_bytes)
    source_delta._atomic_json(source_delta._journal_path(workspace), {
        'backup': str(backup), 'staging': '', 'old': [MODULE], 'new': [MODULE],
        'created_dirs': [], 'removed_dirs': [], 'committed': False,
    })
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, 'w') as zf:
        zf.writestr('replacement.xml', b'full replacement')
    archive.seek(0)
    pm.update_source('p1', 'main', xml_archive=archive, xml_archive_filename='full.zip')
    new_root = pm.get_source_xml_path('p1', 'main')
    assert (new_root / 'replacement.xml').read_bytes() == b'full replacement'
    assert not (new_root / Path(*MODULE.split('/'))).exists()
    assert not source_delta._journal_path(workspace).exists()


def test_first_delta_registers_xml_path_before_committed_checkpoint(web, monkeypatch):
    pm, _, _ = web
    pm.add_source('p1', 'fresh', 'fresh')
    root = pm.projects_dir / 'p1' / 'sources' / 'fresh' / 'xml'
    baseline = pm.source_file_manifest('p1', 'fresh')
    payload = b'<Configuration/>'
    target_files = {'Configuration.xml': {'sha256': hashlib.sha256(payload).hexdigest(),
                                          'size': len(payload)}}
    target = {'version': _manifest_version(target_files), 'files': target_files}

    def crash_after_commit(point):
        if point == 'f':
            raise KeyboardInterrupt()

    monkeypatch.setattr(source_delta, '_checkpoint', crash_after_commit)
    with pytest.raises(KeyboardInterrupt):
        pm.apply_source_delta('p1', 'fresh', io.BytesIO(_zip_from_files({'Configuration.xml': payload})),
                              baseline['version'], target)
    assert pm.get_source_xml_path('p1', 'fresh') == root
    assert (root / 'Configuration.xml').read_bytes() == payload
    source_delta.recover(root, pm._source_delta_workspace('p1', 'fresh'))


def test_first_delta_does_not_leave_source_registered_when_rejected(web):
    pm, _, _ = web
    pm.add_source('p1', 'rejected', 'rejected')
    baseline = pm.source_file_manifest('p1', 'rejected')
    target = {'version': _manifest_version({}), 'files': {}}
    root = pm.projects_dir / 'p1' / 'sources' / 'rejected' / 'xml'

    with pytest.raises(source_delta.DeltaConflict):
        pm.apply_source_delta('p1', 'rejected', io.BytesIO(b''), 'stale', target)
    assert pm.get_project('p1').sources[-1].xml_path == ''
    assert pm.get_source_xml_path('p1', 'rejected') is None

    with pytest.raises(source_delta.DeltaError):
        pm.apply_source_delta('p1', 'rejected', io.BytesIO(b'not a zip'), baseline['version'], target)
    assert pm.get_project('p1').sources[-1].xml_path == ''
    assert pm.get_source_xml_path('p1', 'rejected') is None
    assert not root.exists()


def test_refresh_registers_existing_files_before_returning_ready(web):
    pm, client, _ = web
    source = pm.add_source('p1', 'unregistered', 'unregistered')
    root = pm.projects_dir / 'p1' / 'sources' / 'unregistered' / 'xml'
    root.mkdir(parents=True)
    (root / 'existing.xml').write_text('<Configuration/>', encoding='utf-8')
    source.xml_path = ''
    pm._save_registry()
    response = client.post('/api/projects/p1/sources/unregistered/refresh', data={'timeout': '30'})
    assert response.status_code == 200, response.text
    assert response.json()['status'] == 'ready'
    assert pm.get_project('p1').sources[-1].xml_path == 'sources/unregistered/xml'


def test_removing_source_also_removes_manifest_cache(web):
    pm, _, _ = web
    cache = pm._source_manifest_cache_path('p1', 'main')
    pm.source_file_manifest('p1', 'main')
    assert cache.exists()
    pm.remove_source('p1', 'main')
    assert not cache.exists()
    pm.add_source('p1', 'main', 'recreated')
    assert pm.source_file_manifest('p1', 'main')['files'] == {}


def _zip_from_files(files):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, 'w') as zf:
        for path, payload in files.items():
            zf.writestr(path, payload)
    return archive.getvalue()


def test_delta_rejects_duplicate_target_json_keys_and_corrupt_zip(web):
    _, client, _ = web
    manifest = client.get('/api/projects/p1/sources/main/manifest').json()
    duplicate = client.post('/api/projects/p1/sources/main/delta', data={
        'base_version': manifest['version'], 'target_manifest': '{"files":{},"files":{}}',
        'wait': '1', 'timeout': '1'}, files={'delta_archive': ('bad.zip', b'', 'application/zip')})
    assert duplicate.status_code == 400
    empty_version = _manifest_version({})
    corrupt = client.post('/api/projects/p1/sources/main/delta', data={
        'base_version': manifest['version'],
        'target_manifest': json.dumps({'version': empty_version, 'files': {}}),
        'wait': '1', 'timeout': '1'}, files={'delta_archive': ('bad.zip', b'not zip', 'application/zip')})
    assert corrupt.status_code == 400


def test_delta_zip_deflate_error_is_bad_request(web, monkeypatch):
    _, client, _ = web
    manifest = client.get('/api/projects/p1/sources/main/manifest').json()
    payload = b'new'
    files = {'new.xml': {'sha256': hashlib.sha256(payload).hexdigest(), 'size': len(payload)}}
    target = {'version': _manifest_version(files), 'files': files}

    def broken_read(self, *_args, **_kwargs):
        raise zlib.error('invalid distance too far back')

    monkeypatch.setattr(zipfile.ZipExtFile, 'read', broken_read)
    response = client.post('/api/projects/p1/sources/main/delta', data={
        'base_version': manifest['version'], 'target_manifest': json.dumps(target),
        'wait': '1', 'timeout': '1'},
        files={'delta_archive': ('broken.zip', _zip_from_files({'new.xml': payload}), 'application/zip')})
    assert response.status_code == 400
    assert 'Повреждённый ZIP' in response.json()['detail']


def test_delta_wait_zero_does_not_wait_before_applying(web, monkeypatch):
    import src.web.routes_update as routes_update
    _, client, _ = web
    manifest = client.get('/api/projects/p1/sources/main/manifest').json()
    target_files = manifest['files']
    target = {'version': _manifest_version(target_files), 'files': target_files}

    async def should_not_wait(*_args):
        raise AssertionError('wait=0 must not wait for project idle')

    monkeypatch.setattr(routes_update, '_wait_idle', should_not_wait)
    response = client.post('/api/projects/p1/sources/main/delta', data={
        'base_version': manifest['version'], 'target_manifest': json.dumps(target),
        'wait': '0', 'timeout': '1'}, files={'delta_archive': ('empty.zip', _zip_from_files({}), 'application/zip')})
    assert response.status_code == 202
    assert response.json()['status'] == 'started'


def test_refresh_wait_zero_without_archive_waits_for_project_idle(web, monkeypatch):
    import src.web.routes_update as routes_update
    _, client, _ = web
    calls = []

    async def busy(*args):
        calls.append(args)
        return False

    monkeypatch.setattr(routes_update, '_wait_idle', busy)
    response = client.post('/api/projects/p1/sources/main/refresh', data={'wait': '0', 'timeout': '1'})
    assert calls
    assert response.status_code == 409
    assert response.json()['status'] == 'busy'


def test_robot_scripts_retry_busy_statuses():
    bash = (Path(__file__).parent.parent / 'scripts' / 'update_from_infobase.sh').read_text(encoding='utf-8')
    powershell = (Path(__file__).parent.parent / 'scripts' / 'update_from_infobase.ps1').read_text(encoding='utf-8')
    assert '[ "$get_status" = 409 ] && [ "$SECONDS" -lt "$deadline" ]' in bash
    assert '[ "$post_status" = 409 ] && [ "$SECONDS" -lt "$deadline" ]' in bash
    assert 'local get_timeout=$((deadline - SECONDS))' in bash
    assert '[System.Diagnostics.Stopwatch]::StartNew()' in powershell
    assert '[Environment]::TickCount64' not in powershell
    assert '$Deadline - $script:DeltaStopwatch.ElapsedMilliseconds' in powershell
    assert "--max-time', \"$getTimeout\"" in powershell


def test_bash_robot_requires_successful_post_not_only_manifest(tmp_path):
    """Срок истёк до POST: 200 от GET манифеста не считается обновлением."""
    if os.name == 'nt' or shutil.which('bash') is None or shutil.which('python3') is None:
        pytest.skip('нужны bash и python3 (POSIX)')
    dump = tmp_path / 'dump'
    dump.mkdir()
    (dump / 'Configuration.xml').write_text('<x/>', encoding='utf-8')
    fake_bin = tmp_path / 'bin'
    fake_bin.mkdir()
    fake_curl = fake_bin / 'curl'
    fake_curl.write_text(
        '#!/bin/sh\n'
        'out=\n'
        'while [ $# -gt 0 ]; do\n'
        '  case "$1" in\n'
        '    -o) out="$2"; shift 2 ;;\n'
        '    -w) shift 2 ;;\n'
        '    *) shift ;;\n'
        '  esac\n'
        'done\n'
        '[ -n "$out" ] && printf \'{"version":"v1","files":{}}\' > "$out"\n'
        'printf 200\n', encoding='utf-8')
    fake_curl.chmod(0o755)
    env = {**os.environ, 'PATH': f'{fake_bin}{os.pathsep}{os.environ["PATH"]}'}
    script = Path(__file__).parent.parent / 'scripts' / 'update_from_infobase.sh'
    proc = subprocess.run(['bash', str(script), '--skip-dump', '--dump-dir', str(dump),
                           '--ariadna-url', 'http://127.0.0.1:1', '--project', 'p',
                           '--timeout-minutes', '0'],
                          env=env, capture_output=True, text=True, timeout=120)
    assert proc.returncode == 2, proc.stdout + proc.stderr


def test_refresh_no_wait_and_unknown_source(web):
    _, client, _ = web
    resp = client.post('/api/projects/p1/sources/main/refresh', data={'wait': '0'})
    assert resp.status_code == 202 and resp.json()['status'] == 'started'
    assert client.post('/api/projects/p1/sources/нет/refresh').status_code == 404
    assert client.post('/api/projects/нет/sources/main/refresh').status_code == 404


def test_refresh_is_allowed_for_user_role(web, monkeypatch):
    pm, client, _ = web
    install_team_license(monkeypatch, pm.data_dir)
    store = TokenStore(pm.data_dir)
    store.create('Админ', 'admin')
    _, robot = store.create('Робот выгрузки', 'user')
    auth = {'Authorization': f'Bearer {robot}'}
    assert client.post('/api/projects/p1/sources/main/refresh').status_code == 401
    resp = client.post('/api/projects/p1/sources/main/refresh', headers=auth)
    assert resp.status_code == 200 and resp.json()['status'] == 'ready'
    # Замена источника через Web UI и его удаление — по-прежнему только admin.
    assert client.post('/api/projects/p1/sources/main/update', headers=auth).status_code == 403
    assert client.post('/api/projects/p1/sources/main/delete', headers=auth).status_code == 403


def test_robot_scripts_send_dcs_templates_and_survive_lost_response():
    """Оба робота передают схемы компоновки (правило сервера) и после обрыва
    ответа сверяют версию манифеста, а не сразу падают с кодом 2."""
    root = Path(__file__).parent.parent / 'scripts'
    bash = (root / 'update_from_infobase.sh').read_text(encoding='utf-8')
    powershell = (root / 'update_from_infobase.ps1').read_text(encoding='utf-8-sig')
    marker = '<TemplateType>DataCompositionSchema</TemplateType>'
    assert marker in bash and marker in powershell
    assert "tar -czf \"$archive\" --exclude='Template.*'" not in bash
    assert 'slim_tar "$archive" "$dir"' in bash and '--filter="merge $LOG_DIR/rsync_dcs.lst"' in bash
    assert '|| post_status=000' in bash and 'delta_applied "$base" "$target_version" "$deadline"' in bash
    assert '$dcs.Contains($_.FullName)' in powershell and 'Get-DcsTemplates $item.Dir' in powershell
    assert 'if (Test-LostResponse $status)' in powershell and r"$Status -match '^1\d\d$'" in powershell
    assert 'lost_response "$post_status"' in bash and '^(000|1[0-9][0-9]|502|504)$' in bash
    assert 'Test-DeltaApplied $base $targetVersion $Deadline' in powershell


def test_bash_robot_python_one_liners_compile():
    """Однострочники python3 -c '…' в Linux-роботе компилируются (опечатка ломает итоговую строку журнала)."""
    import re
    bash = (Path(__file__).parent.parent / 'scripts' / 'update_from_infobase.sh').read_text(encoding='utf-8')
    snippets = re.findall(r"python3 -c '([^']+)'", bash)
    assert len(snippets) >= 5
    for code in snippets:
        compile(code, 'update_from_infobase.sh', 'exec')


class _LostResponseServer:
    """Сервер, который принимает разницу после «100 Continue» и закрывает соединение без ответа —
    как прокси, оборвавший молчащее соединение во время индексации. Манифест после этого — уже целевой."""

    def __init__(self):
        import http.server
        import threading
        state = self.state = {'version': 'v0', 'posts': 0}

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def _json(self, data):
                body = json.dumps(data).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path.endswith('/manifest'):
                    self._json({'version': state['version'], 'templates': 'dcs', 'files': {}})
                elif self.path.endswith('/status'):
                    self._json({'status': 'ready'})
                else:
                    self.send_error(404)

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get('Content-Length') or 0))
                if self.path.endswith('/reindex'):
                    self._json({'status': 'started'})    # общая переиндексация после всех источников
                    return
                state['posts'] += 1
                # Целевая версия — из поля target_manifest многочастной формы.
                marker = b'name="target_manifest"'
                tail = body[body.index(marker):]
                start = tail.index(b'{')
                target, _ = json.JSONDecoder().raw_decode(tail[start:].decode('utf-8', 'replace'))
                state['version'] = target['version']
                self.close_connection = True          # ответа нет: соединение просто закрывается

        self.httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.httpd.server_address[1]}'
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()


def _robot_dump(tmp_path):
    config = tmp_path / 'dump' / 'config'
    (config / 'CommonModules' / 'Общий' / 'Ext').mkdir(parents=True)
    (config / 'Configuration.xml').write_text('<x/>', encoding='utf-8')
    (config / 'CommonModules' / 'Общий' / 'Ext' / 'Module.bsl').write_text('Процедура А() КонецПроцедуры',
                                                                         encoding='utf-8')
    # Архив больше 1 МБ: curl отправляет «Expect: 100-continue» и получает «100 Continue» —
    # без этого обрыв выглядит как 000, а не как 100 (случай из жизни).
    (config / 'CommonModules' / 'Общий' / 'Ext' / 'Big.bsl').write_text(os.urandom(1_500_000).hex(), encoding='utf-8')
    return tmp_path / 'dump'


def test_powershell_robot_recovers_when_upload_response_is_lost(tmp_path):
    """HTTP 100 без итогового ответа: робот сверяет манифест и завершается успешно."""
    if os.name != 'nt' or shutil.which('powershell.exe') is None or shutil.which('curl.exe') is None \
            or shutil.which('python.exe') is None:
        pytest.skip('нужны Windows PowerShell, curl.exe и python.exe')
    server = _LostResponseServer()
    try:
        script = Path(__file__).parent.parent / 'scripts' / 'update_from_infobase.ps1'
        proc = subprocess.run(['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(script),
                               '-SkipDump', '-DumpDir', str(_robot_dump(tmp_path)), '-AriadnaUrl', server.url,
                               '-Project', 'p', '-TimeoutMinutes', '2'],
                              capture_output=True, timeout=300)
        out = proc.stdout.decode('utf-8', 'replace') + proc.stderr.decode('utf-8', 'replace')
        assert server.state['posts'] == 1, out
        assert proc.returncode == 0, out
        log = next((tmp_path / 'dump' / 'logs').glob('update_*.log')).read_text(encoding='utf-8-sig')
        assert 'ответ на передачу был потерян' in log
    finally:
        server.close()


def _portable_python(tmp_path):
    """Архив с самостоятельным python.exe (запускатель venv и pyvenv.cfg рядом) — вместо настоящего переносного."""
    import sys
    import zipfile
    env = tmp_path / 'venv'
    subprocess.run([sys.executable, '-m', 'venv', '--without-pip', str(env)], check=True, timeout=120)
    archive = tmp_path / 'portable.zip'
    with zipfile.ZipFile(archive, 'w') as zf:
        zf.write(env / 'Scripts' / 'python.exe', 'python.exe')
        zf.write(env / 'pyvenv.cfg', 'pyvenv.cfg')
    return archive.read_bytes()


def test_powershell_robot_does_not_need_get_filehash():
    """Запущенный из PowerShell 7, Windows PowerShell 5.1 команду Get-FileHash не находит."""
    text = (Path(__file__).parent.parent / 'scripts' / 'update_from_infobase.ps1').read_text(encoding='utf-8-sig')
    assert not re.search(r'\(Get-FileHash|= *Get-FileHash', text)


@pytest.mark.parametrize('case', ['ok', 'bad-sum', 'blocked', 'no-portal'])
def test_powershell_robot_brings_portable_python(tmp_path, case):
    """Python на компьютере нет: робот скачивает переносной в свою папку и передаёт разницу;
    не вышло — передаёт всю выгрузку, запуск успешен. Запрещённый архив второй раз не качается."""
    import hashlib
    import http.server
    import threading
    if os.name != 'nt' or shutil.which('powershell.exe') is None or shutil.which('curl.exe') is None:
        pytest.skip('нужны Windows PowerShell и curl.exe')
    archive = _portable_python(tmp_path)
    if case == 'blocked':
        import io
        import zipfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as zf:
            zf.writestr('python.exe', b'not a program')
        archive = buf.getvalue()
    calls = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, body, status=200):
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            calls.append(self.path)
            if self.path == '/downloads/manifest.json':
                digest = '0' * 64 if case == 'bad-sum' else hashlib.sha256(archive).hexdigest()
                self._send(json.dumps({'files': {}, 'python': {'name': 'python-windows.zip', 'sha256': digest}}).encode())
            elif self.path == '/downloads/python-windows.zip':
                self._send(archive)
            elif self.path.endswith('/manifest'):
                self._send(json.dumps({'version': 'v0', 'templates': 'dcs', 'files': {}}).encode())
            else:
                self._send(b'{"status": "ready"}')

        def do_POST(self):
            calls.append(self.path)
            self.rfile.read(int(self.headers.get('Content-Length') or 0))
            self._send(json.dumps({'status': 'applied' if self.path.endswith('/delta') else 'ready', 'duration_sec': 1,
                                   'index': {'total_modules': 1, 'total_procedures': 1}}).encode())

    httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f'http://127.0.0.1:{httpd.server_address[1]}'
    robot = tmp_path / 'Робот базы'
    (robot / 'bin').mkdir(parents=True)
    for name in ('update_from_infobase.ps1', 'build_delta.py'):
        shutil.copy(Path(__file__).parent.parent / 'scripts' / name, robot / 'bin' / name)
    if case != 'no-portal':
        (robot / 'config.json').write_text(json.dumps({'portal': url}), encoding='utf-8')
    system = Path(os.environ['SystemRoot']) / 'System32'
    env = {**os.environ, 'PATH': f'{system};{system / "WindowsPowerShell" / "v1.0"}'}
    dump = _robot_dump(tmp_path)

    def run():
        calls.clear()
        proc = subprocess.run(['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
                               str(robot / 'bin' / 'update_from_infobase.ps1'), '-SkipDump', '-DumpDir', str(dump),
                               '-AriadnaUrl', url, '-Project', 'p', '-TimeoutMinutes', '2', '-SkipPlatformHelp'],
                              capture_output=True, timeout=300, env=env)
        out = proc.stdout.decode('utf-8', 'replace') + proc.stderr.decode('utf-8', 'replace')
        assert proc.returncode == 0, out
        return [c.rsplit('/', 1)[-1] for c in calls]

    try:
        first, second = run(), run()
    finally:
        httpd.shutdown()
    left = {p.name for p in (robot / 'bin').iterdir()} - {'update_from_infobase.ps1', 'build_delta.py'}
    log = '\n'.join(p.read_text(encoding='utf-8-sig') for p in (dump / 'logs').glob('update_*.log'))
    if case == 'ok':
        assert 'python-windows.zip' in first and 'delta' in first and left == {'python'}, log
        assert 'python-windows.zip' not in second and 'delta' in second
    else:
        assert 'delta' not in first + second and first[-1] != 'delta'
        assert ('python-windows.zip' in first) == (case != 'no-portal')
        assert ('python-windows.zip' in second) == (case == 'bad-sum'), log
        assert left == ({'python.blocked'} if case == 'blocked' else set())


def test_bash_robot_recovers_when_upload_response_is_lost(tmp_path):
    if os.name == 'nt' or shutil.which('bash') is None or shutil.which('python3') is None \
            or shutil.which('curl') is None:
        pytest.skip('нужны bash, curl и python3 (POSIX)')
    server = _LostResponseServer()
    try:
        script = Path(__file__).parent.parent / 'scripts' / 'update_from_infobase.sh'
        proc = subprocess.run(['bash', str(script), '--skip-dump', '--dump-dir', str(_robot_dump(tmp_path)),
                               '--ariadna-url', server.url, '--project', 'p', '--timeout-minutes', '2'],
                              capture_output=True, text=True, timeout=300)
        assert server.state['posts'] == 1, proc.stdout + proc.stderr
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert 'ответ на передачу был потерян' in proc.stdout
    finally:
        server.close()


class _PlatformHelpServer:
    """Ариадна для робота: манифеста нет (полная передача), справка проекта
    запоминается после первой загрузки."""

    def __init__(self):
        import http.server
        import threading
        state = self.state = {'help_posts': [], 'help': set()}

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def _json(self, data, status=200):
                body = json.dumps(data).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                version = self.path.rsplit('/', 1)[-1]
                if '/platform-help/' in self.path and version in state['help']:
                    self._json({'version': version})
                else:
                    self._json({'detail': 'нет'}, 404)

            def do_POST(self):
                body = self.rfile.read(int(self.headers['Content-Length']))
                if self.path.endswith('/platform-help'):
                    fields = {name.decode() for name in
                              __import__('re').findall(rb'; name="([^"]+)"', body)}
                    version = body.split(b'name="version"', 1)[1].split(b'\r\n\r\n', 1)[1].split(b'\r\n', 1)[0]
                    state['help_posts'].append(fields)
                    state['help'].add(version.decode())
                    self._json({'version': version.decode(), 'entries': 1})
                else:
                    self._json({'status': 'ready', 'duration_sec': 1,
                                'index': {'total_modules': 1, 'total_procedures': 1}})

        self.httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.httpd.server_address[1]}'
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()


def _fake_platform(tmp_path, exe):
    """Каталог платформы с книгами справки: …/8.3.27.9/bin/1cv8.exe (Windows) или …/8.3.27.9/1cv8."""
    bin_dir = tmp_path / 'platform' / '8.3.27.9' / ('bin' if exe.endswith('.exe') else '')
    bin_dir.mkdir(parents=True)
    (bin_dir / exe).write_bytes(b'')
    (bin_dir / 'shcntx_ru.hbk').write_bytes(b'context')
    (bin_dir / 'shquery_ru.hbk').write_bytes(b'query')
    return bin_dir / exe


def _small_dump(tmp_path):
    config = tmp_path / 'dump' / 'config'
    config.mkdir(parents=True)
    (config / 'Configuration.xml').write_text('<x/>', encoding='utf-8')
    return tmp_path / 'dump'


def _assert_help_sent_once(server, runs):
    for proc, out in runs:
        assert proc.returncode == 0, out
    assert server.state['help_posts'] == [{'version', 'context', 'query'}], runs[-1][1]
    assert server.state['help'] == {'8.3.27.9'}


def test_powershell_robot_sends_platform_help_once(tmp_path):
    if os.name != 'nt' or shutil.which('powershell.exe') is None or shutil.which('curl.exe') is None:
        pytest.skip('нужны Windows PowerShell и curl.exe')
    server = _PlatformHelpServer()
    try:
        script = Path(__file__).parent.parent / 'scripts' / 'update_from_infobase.ps1'
        platform = _fake_platform(tmp_path, '1cv8.exe')
        dump = _small_dump(tmp_path)
        runs = []
        for _ in range(2):
            proc = subprocess.run(['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(script),
                                   '-SkipDump', '-FullTransfer', '-DumpDir', str(dump), '-AriadnaUrl', server.url,
                                   '-Project', 'p', '-Platform', str(platform), '-TimeoutMinutes', '2'],
                                  capture_output=True, timeout=300)
            runs.append((proc, proc.stdout.decode('utf-8', 'replace') + proc.stderr.decode('utf-8', 'replace')))
        _assert_help_sent_once(server, runs)
    finally:
        server.close()


def test_bash_robot_sends_platform_help_once(tmp_path):
    if os.name == 'nt' or shutil.which('bash') is None or shutil.which('curl') is None:
        pytest.skip('нужны bash и curl (POSIX)')
    server = _PlatformHelpServer()
    try:
        script = Path(__file__).parent.parent / 'scripts' / 'update_from_infobase.sh'
        platform = _fake_platform(tmp_path, '1cv8')
        dump = _small_dump(tmp_path)
        runs = []
        for _ in range(2):
            proc = subprocess.run(['bash', str(script), '--skip-dump', '--full', '--dump-dir', str(dump),
                                   '--ariadna-url', server.url, '--project', 'p', '--platform', str(platform),
                                   '--timeout-minutes', '2'],
                                  capture_output=True, text=True, timeout=300)
            runs.append((proc, proc.stdout + proc.stderr))
        _assert_help_sent_once(server, runs)
    finally:
        server.close()


def test_delta_without_reindex_then_one_project_reindex(web):
    """reindex=0: разница только применяется, /status показывает pending_reindex;
    полная переиндексация проекта (POST /reindex) учитывает её и снимает признак."""
    pm, client, _ = web
    manifest = client.get('/api/projects/p1/sources/main/manifest').json()
    path = pm.get_source_xml_path('p1', 'main') / Path(*MODULE.split('/'))
    payload = path.read_bytes() + '\nПроцедура ПослеОбщейИндексации() Экспорт\nКонецПроцедуры\n'.encode()
    target_files = dict(manifest['files'])
    target_files[MODULE] = {'sha256': hashlib.sha256(payload).hexdigest(), 'size': len(payload)}
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(MODULE, payload)
    response = client.post('/api/projects/p1/sources/main/delta', data={
        'base_version': manifest['version'], 'reindex': '0', 'wait': '1', 'timeout': '30',
        'target_manifest': json.dumps({'version': _manifest_version(target_files), 'files': target_files},
                                      ensure_ascii=False)},
        files={'delta_archive': ('delta.zip', archive.getvalue(), 'application/zip')})
    assert response.status_code == 200 and response.json()['status'] == 'applied', response.text
    assert 'ПослеОбщейИндексации' not in _procs(pm)
    assert client.get('/api/projects/p1/status').json()['pending_reindex'] is True
    # Переиндексация одного источника признак не снимает: принятые разницы могли быть и в других.
    pm.reindex('p1', source_id='main')
    assert client.get('/api/projects/p1/status').json()['pending_reindex'] is True
    started = client.post('/api/projects/p1/reindex', headers={'Accept': 'application/json'})
    assert started.status_code == 200 and started.json()['status'] == 'started'
    import time
    for _ in range(300):
        state = client.get('/api/projects/p1/status').json()
        if state['status'] != 'indexing':
            break
        time.sleep(0.1)
    assert state['status'] == 'ready' and state['pending_reindex'] is False
    assert 'ПослеОбщейИндексации' in _procs(pm)


class _BatchServer:
    """Ариадна для робота: main уже совпадает с выгрузкой, расширение новое.
    Разница принимается без индексации (reindex=0), в конце — одна переиндексация проекта."""

    def __init__(self, manifests, queue_script=None):
        import http.server
        import threading
        import urllib.parse
        # queue_script — ответы /status после переиндексации по очереди (последний повторяется).
        state = self.state = {'calls': [], 'status': 'ready', 'pending': False, 'script': None}

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def _json(self, data, status=200):
                body = json.dumps(data).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                path = urllib.parse.unquote(self.path)
                if path.endswith('/manifest'):
                    source = path.split('/sources/')[1].split('/')[0]
                    self._json(manifests.get(source) or {'version': 'v0', 'templates': 'dcs', 'files': {}})
                elif path.endswith('/status') and state['script']:
                    script = state['script']
                    item = script.pop(0) if len(script) > 1 else script[0]
                    self._json({'pending_reindex': False, 'error': '', **item})
                elif path.endswith('/status'):
                    current = state['status']
                    if current == 'indexing':                     # следующий опрос — уже готово
                        state['status'], state['pending'] = 'ready', False
                    self._json({'status': current, 'pending_reindex': state['pending'], 'error': ''})
                else:
                    self._json({'detail': 'нет'}, 404)

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get('Content-Length') or 0))
                path = urllib.parse.unquote(self.path)
                state['calls'].append((path, b'name="reindex"' in body and b'\r\n\r\n0\r\n' in body))
                if path.endswith('/extension'):
                    self._json({'created': False})
                elif path.endswith('/delta'):
                    state['pending'] = True
                    self._json({'status': 'applied', 'duration_sec': 0.1})
                elif path.endswith('/reindex'):
                    state['status'] = 'indexing'
                    if queue_script:
                        state['script'] = [dict(item) for item in queue_script]
                    self._json({'status': 'started'})
                else:
                    self._json({'detail': 'нет'}, 404)

        self.httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.httpd.server_address[1]}'
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()


def _batch_dump(tmp_path, python):
    """Выгрузка: main и одно расширение; манифест main — как у Ариадны после прошлой передачи."""
    dump = _robot_dump(tmp_path)
    (dump / 'config' / 'CommonModules' / 'Общий' / 'Ext' / 'Big.bsl').unlink()
    ext = dump / 'ext-all' / 'Доработки'
    (ext / 'CommonModules' / 'Свой' / 'Ext').mkdir(parents=True)
    (ext / 'Configuration.xml').write_text('<x/>', encoding='utf-8')
    (ext / 'CommonModules' / 'Свой' / 'Ext' / 'Module.bsl').write_text('Процедура Б() КонецПроцедуры', encoding='utf-8')
    empty = tmp_path / 'empty.json'
    empty.write_text(json.dumps({'version': 'v0', 'templates': 'dcs', 'files': {}}), encoding='utf-8')
    target = tmp_path / 'main_target.json'
    subprocess.run([python, str(Path(__file__).parent.parent / 'scripts' / 'build_delta.py'), str(dump / 'config'),
                    str(empty), str(tmp_path / 'x.zip'), str(target)], check=True, capture_output=True)
    main = json.loads(target.read_text(encoding='utf-8'))
    return dump, {'main': {'version': main['version'], 'templates': 'dcs', 'files': main['files']}}


def _check_batch(server, log):
    calls = server.state['calls']
    paths = [p for p, _ in calls]
    # Перед переиндексацией — список расширений базы (удалить из Ариадны пропавшие).
    assert paths == ['/api/projects/p/sources/Доработки/extension', '/api/projects/p/sources/Доработки/delta',
                     '/api/projects/p/extensions/prune', '/api/projects/p/reindex'], log
    assert calls[1][1] is True, 'разница отправлена без reindex=0'
    assert 'main: без изменений' in log and 'индексация — после всех источников' in log
    assert 'Проект переиндексирован' in log


def test_powershell_robot_skips_unchanged_and_reindexes_once(tmp_path):
    if os.name != 'nt' or shutil.which('powershell.exe') is None or shutil.which('curl.exe') is None \
            or shutil.which('python.exe') is None:
        pytest.skip('нужны Windows PowerShell, curl.exe и python.exe')
    dump, manifests = _batch_dump(tmp_path, shutil.which('python.exe'))
    server = _BatchServer(manifests)
    try:
        script = Path(__file__).parent.parent / 'scripts' / 'update_from_infobase.ps1'
        proc = subprocess.run(['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(script),
                               '-SkipDump', '-SkipPlatformHelp', '-DumpDir', str(dump), '-AriadnaUrl', server.url,
                               '-Project', 'p', '-TimeoutMinutes', '2'], capture_output=True, timeout=300)
    finally:
        server.close()
    log = ''.join(f.read_text(encoding='utf-8-sig') for f in (dump / 'logs').glob('update_*.log'))
    assert proc.returncode == 0, log + proc.stderr.decode('utf-8', 'replace')
    _check_batch(server, log)


def test_bash_robot_skips_unchanged_and_reindexes_once(tmp_path):
    if os.name == 'nt' or shutil.which('bash') is None or shutil.which('python3') is None \
            or shutil.which('curl') is None:
        pytest.skip('нужны bash, curl и python3 (POSIX)')
    dump, manifests = _batch_dump(tmp_path, shutil.which('python3'))
    server = _BatchServer(manifests)
    try:
        script = Path(__file__).parent.parent / 'scripts' / 'update_from_infobase.sh'
        proc = subprocess.run(['bash', str(script), '--skip-dump', '--skip-platform-help', '--dump-dir', str(dump),
                               '--ariadna-url', server.url, '--project', 'p', '--timeout-minutes', '2'],
                              capture_output=True, text=True, timeout=300)
    finally:
        server.close()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    _check_batch(server, proc.stdout)


_QUEUE_ENV = {'ARIADNA_POLL_SEC': '1', 'ARIADNA_TIMEOUT_SEC': '3'}
_QUEUED = {'status': 'indexing', 'progress_phase': 'queued'}


def _run_queue_robot(tmp_path, script, env_extra, queue_script):
    """Запускает робота (PowerShell на Windows, bash на Linux) против сервера с очередью.
    Возвращает (код, журнал)."""
    windows = os.name == 'nt'
    if windows:
        if shutil.which('powershell.exe') is None or shutil.which('curl.exe') is None \
                or shutil.which('python.exe') is None:
            pytest.skip('нужны Windows PowerShell, curl.exe и python.exe')
        python = shutil.which('python.exe')
    else:
        if shutil.which('bash') is None or shutil.which('python3') is None or shutil.which('curl') is None:
            pytest.skip('нужны bash, curl и python3 (POSIX)')
        python = shutil.which('python3')
    dump, manifests = _batch_dump(tmp_path, python)
    server = _BatchServer(manifests, queue_script=queue_script)
    env = {**os.environ, **env_extra}
    try:
        if windows:
            cmd = ['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
                   str(Path(__file__).parent.parent / 'scripts' / 'update_from_infobase.ps1'),
                   '-SkipDump', '-SkipPlatformHelp', '-DumpDir', str(dump), '-AriadnaUrl', server.url,
                   '-Project', 'p', '-TimeoutMinutes', '2']
        else:
            cmd = ['bash', str(Path(__file__).parent.parent / 'scripts' / 'update_from_infobase.sh'),
                   '--skip-dump', '--skip-platform-help', '--dump-dir', str(dump), '--ariadna-url', server.url,
                   '--project', 'p', '--timeout-minutes', '2']
        proc = subprocess.run(cmd, capture_output=True, timeout=300, env=env)
    finally:
        server.close()
    logs = ''.join(f.read_text(encoding='utf-8-sig') for f in (dump / 'logs').glob('update_*.log'))
    # Только файл журнала: те же строки робот дублирует в stdout (счёт повторов был бы вдвое больше).
    return proc.returncode, logs + '\n' + proc.stderr.decode('utf-8', 'replace')


def test_robot_queue_time_is_not_counted_in_timeout(tmp_path):
    """Очередь Ариадны (позиции 2→1) длиннее таймаута, но не засчитывается: ждём индексацию и успех."""
    code, log = _run_queue_robot(tmp_path, None, _QUEUE_ENV, [
        {**_QUEUED, 'queue_position': 2}, {**_QUEUED, 'queue_position': 2}, {**_QUEUED, 'queue_position': 2},
        {**_QUEUED, 'queue_position': 1}, {**_QUEUED, 'queue_position': 1},
        {'status': 'indexing', 'progress_phase': 'indexing'}, {'status': 'ready'}])
    assert code == 0, log
    assert log.count('Ариадна: в очереди на переиндексацию, позиция 2') == 1, log
    assert log.count('Ариадна: в очереди на переиндексацию, позиция 1') == 1, log
    assert 'Проект переиндексирован' in log


def test_robot_old_server_without_queue_fields_times_out_as_before(tmp_path):
    """Старая Ариадна без progress_phase: индексация дольше таймаута прерывает робота, как раньше."""
    code, log = _run_queue_robot(tmp_path, None, _QUEUE_ENV, [{'status': 'indexing'}])
    assert code == 2 and 'Переиндексация не закончилась' in log, log
    assert 'в очереди' not in log


def test_robot_gives_up_on_endless_queue(tmp_path):
    code, log = _run_queue_robot(tmp_path, None, {**_QUEUE_ENV, 'ARIADNA_QUEUE_CAP_SEC': '3'},
                                 [{**_QUEUED, 'queue_position': 1}])
    assert code == 2 and 'стоит в очереди Ариадны' in log, log


def test_powershell_spinner_is_drawn_in_real_console(tmp_path):
    """Индикатор шага рисует отдельный поток PowerShell; его сбой не виден, а окно выглядит зависшим.
    Поэтому проверяется настоящая консоль: поток жив, а в строке экрана — текст шага."""
    import os
    import subprocess
    if os.name != 'nt' or shutil.which('powershell.exe') is None:
        pytest.skip('нужны Windows и Windows PowerShell')
    out, harness = tmp_path / 'screen.txt', tmp_path / 'h.ps1'
    harness.write_text(r'''
$out = '__OUT__'
try {
    $ast = [Management.Automation.Language.Parser]::ParseFile('__SCRIPT__', [ref]$null, [ref]$null)
    foreach ($f in $ast.FindAll({ param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] }, $false)) { . ([scriptblock]::Create($f.Extent.Text)) }
    function Test-FancyConsole { $true }
    function Write-Log { }
    $script:Ui = $null
    $init = $ast.EndBlock.Statements | Where-Object { $_.Extent.Text -match '^if \((Test-FancyConsole|\$Fancy)' } | Select-Object -First 1
    . ([scriptblock]::Create($init.Extent.Text))
    Add-Type -Namespace '' -Name Screen -MemberDefinition @'
[DllImport("kernel32.dll")] public static extern IntPtr GetStdHandle(int h);
[DllImport("kernel32.dll", CharSet = CharSet.Unicode)] public static extern bool ReadConsoleOutputCharacterW(IntPtr h, System.Text.StringBuilder s, uint n, uint xy, out uint r);
'@
    Start-UiStep 'PROBE-STEP'
    Start-Sleep -Milliseconds 1500
    $text = New-Object Text.StringBuilder 200; $read = [uint32]0
    [void][Screen]::ReadConsoleOutputCharacterW([Screen]::GetStdHandle(-11), $text, 60, [uint32]([Console]::CursorTop -shl 16), [ref]$read)
    # Консоль не ставит нулевой знак в конце: дальше $read знаков в буфере мусор.
    $line = $text.ToString(); $line = $line.Substring(0, [Math]::Min([int]$read, $line.Length))
    [IO.File]::WriteAllText($out, "$($script:Ui.Shell.InvocationStateInfo.State)|$line|$($script:Ui.Shell.InvocationStateInfo.Reason)")
    Stop-UiSpinner
} catch { [IO.File]::WriteAllText($out, "FAIL $_ $($_.ScriptStackTrace)") }
'''.replace('__OUT__', str(out)).replace('__SCRIPT__', str(Path(__file__).parent.parent / 'scripts' / 'update_from_infobase.ps1')), encoding='utf-8-sig')
    hidden = subprocess.STARTUPINFO()
    hidden.dwFlags, hidden.wShowWindow = subprocess.STARTF_USESHOWWINDOW, 0
    subprocess.run(['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(harness)],
                   timeout=90, creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=hidden)
    state = out.read_text(encoding='utf-8')
    assert state.startswith('Running|') and 'PROBE-STEP' in state, state


@pytest.mark.parametrize('kind', ['ps1', 'sh'])
def test_robot_removes_own_old_logs(tmp_path, kind):
    """Журналы робота старше 30 дней удаляются, свежие и чужие файлы остаются."""
    import time
    text = (Path(__file__).parent.parent / 'scripts' / f'update_from_infobase.{kind}').read_text(encoding='utf-8-sig')
    logs = tmp_path / 'logs'
    logs.mkdir()
    old = ['update_20260101_030000.log', 'manifest_7.json', 'target_7.json', 'run.log', 'update_заметки.log']
    for name in old + ['update_20261220_030000.log']:
        (logs / name).write_text('x', encoding='utf-8')
    for name in old:
        os.utime(logs / name, (time.time() - 40 * 86400,) * 2)
    if kind == 'ps1':
        if shutil.which('powershell.exe') is None:
            pytest.skip('нужен Windows PowerShell')
        start = text.index('Get-ChildItem -LiteralPath $LogDir -File')
        script = tmp_path / 'c.ps1'
        script.write_text(f"$LogDir = '{logs}'\n" + text[start:text.index('function ', start)], encoding='utf-8-sig')
        run = ['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(script)]
    else:
        if os.name == 'nt':
            pytest.skip('проверяется на Linux')
        start = text.index('find "$LOG_DIR" -maxdepth 1')
        run = ['bash', '-c', f"LOG_DIR='{logs}'\n" + text[start:text.index('|| true', start) + 7]]
    subprocess.run(run, check=True, timeout=60)
    assert {p.name for p in logs.iterdir()} == {'run.log', 'update_заметки.log', 'update_20261220_030000.log'}
