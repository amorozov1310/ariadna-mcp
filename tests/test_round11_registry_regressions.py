import json
import threading
import time
from pathlib import Path

import pytest

from src.core.project_manager import ProjectManager, ReindexInProgressError


def test_corrupt_migrated_registry_is_preserved(tmp_path):
    path = tmp_path / 'projects.json'
    original = {
        'projects': {
            'legacy': {'id': 'legacy', 'name': 'legacy', 'dump': 'old'},
            'broken': {'id': 'broken'},
        },
        'pending_deletions': [],
    }
    path.write_text(json.dumps(original), encoding='utf-8')
    before = path.read_bytes()

    pm = ProjectManager(str(tmp_path))
    try:
        assert path.read_bytes() == before
        assert pm._registry_error
        copies = list(tmp_path.glob('projects.json.corrupt-*'))
        assert copies and copies[0].read_bytes() == before
    finally:
        pm.close_all()


def test_delete_uses_same_reindex_key_for_case_alias(tmp_path):
    pm = ProjectManager(str(tmp_path))
    pm.create_project('Example', 'Example')
    lock = pm._reindex_lock('Example')
    assert lock.acquire(blocking=False)
    try:
        with pytest.raises(ReindexInProgressError):
            pm.delete_project('example')
        assert (tmp_path / 'projects' / 'Example').exists()
    finally:
        lock.release()
        pm.close_all()


def test_delete_casefold_duplicate_uses_registry_spelling_and_keeps_survivor(tmp_path):
    import copy

    seed = ProjectManager(str(tmp_path))
    try:
        template = seed._project_to_dict(seed.create_project('seed', 'Seed'))
        first = copy.deepcopy(template)
        first.update(id='Example', name='First')
        second = copy.deepcopy(template)
        second.update(id='example', name='Second')
        seed._write_registry_file({'projects': {'Example': first, 'example': second},
                                   'pending_deletions': []})
        for project_id in ('Example', 'example'):
            directory = seed.projects_dir / project_id
            directory.mkdir(parents=True, exist_ok=True)
            (directory / f'{project_id}.marker').write_text(project_id, encoding='utf-8')
    finally:
        seed.close_all()

    pm = ProjectManager(str(tmp_path))
    try:
        assert pm.delete_project('Example') is True
        saved = json.loads(pm.registry_path.read_text(encoding='utf-8'))
        assert list(saved['projects']) == ['example']
        assert saved['pending_deletions'] == []
        projects = pm.list_projects()
        assert [project.id for project in projects] == ['example']
        assert (pm.projects_dir / 'example' / 'example.marker').read_text(encoding='utf-8') == 'example'
        if (pm.projects_dir / 'Example').resolve() != (pm.projects_dir / 'example').resolve():
            assert not (pm.projects_dir / 'Example').exists()
    finally:
        pm.close_all()


def test_reindex_thread_start_failure_cleans_state(tmp_path, monkeypatch):
    pm = ProjectManager(str(tmp_path))
    pm.create_project('p', 'p')
    real_start = threading.Thread.start

    def reject_reindex(thread):
        if thread.name.startswith('reindex-p'):
            raise RuntimeError('injected start failure')
        return real_start(thread)

    monkeypatch.setattr(threading.Thread, 'start', reject_reindex)
    try:
        with pytest.raises(RuntimeError, match='injected'):
            pm.reindex_async('p')
        assert not pm._reindexing
        assert pm.get_project('p').status == 'error'
        assert pm.get_db('p').read_conn().execute(
            'SELECT status FROM index_state').fetchone()[0] == 'error'
    finally:
        monkeypatch.setattr(threading.Thread, 'start', real_start)
        pm.close_all()


def test_reindex_error_retries_sqlite_status_write(tmp_path, monkeypatch):
    from src.core.db import Database

    pm = ProjectManager(str(tmp_path))
    pm.create_project('p', 'p')
    pm.reindex = lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError('injected worker failure'))
    original = Database.update_state
    attempts = []

    def fail_once(db, **kwargs):
        if kwargs.get('status') == 'error' and not attempts:
            attempts.append(True)
            raise __import__('sqlite3').OperationalError('injected once')
        return original(db, **kwargs)

    monkeypatch.setattr(Database, 'update_state', fail_once)
    try:
        assert pm.reindex_async('p')['status'] == 'started'
        deadline = time.monotonic() + 4
        while pm._reindexing and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not pm._reindexing
        assert attempts
        assert pm.get_project('p').status == 'error'
        assert pm.get_db('p').read_conn().execute(
            'SELECT status FROM index_state').fetchone()[0] == 'error'
    finally:
        pm.close_all()


def test_help_copy_partial_failure_does_not_commit_manifest(tmp_path, monkeypatch):
    import src.core.project_manager as pm_module

    data, indexes = tmp_path / 'data', tmp_path / 'index'
    legacy = indexes / 'platform-help' / '8.3.27.1'
    legacy.mkdir(parents=True)
    payload = b'complete-help-payload'
    (legacy / 'help.db').write_bytes(payload)
    destination = indexes / '.ariadna-service' / 'platform-help' / '8.3.27.1' / 'help.db'
    original_copy = pm_module.shutil.copy2

    def interrupted_copy(source, target, *args, **kwargs):
        Path(target).write_bytes(payload[:4])
        raise OSError('injected interrupted copy')

    monkeypatch.setattr(pm_module.shutil, 'copy2', interrupted_copy)
    first = ProjectManager(str(data), index_dir=str(indexes))
    first.close_all()
    assert not destination.exists()

    monkeypatch.setattr(pm_module.shutil, 'copy2', original_copy)
    second = ProjectManager(str(data), index_dir=str(indexes))
    try:
        assert destination.read_bytes() == payload
    finally:
        second.close_all()

def test_two_managers_share_source_reservation(tmp_path, monkeypatch):
    import io
    import src.core.project_manager as pm_module

    pm1 = ProjectManager(str(tmp_path))
    pm2 = ProjectManager(str(tmp_path))
    pm1.create_project('p', 'p')
    extraction_entered = threading.Event()
    finish_extraction = threading.Event()
    outcomes = []

    def slow_extract(_archive, _filename, dest, allowed_root=None, prune=None):
        extraction_entered.set()
        assert finish_extraction.wait(3)
        dest.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(pm_module, 'extract_archive', slow_extract)

    def first_writer():
        try:
            pm1.add_source('p', 'main', 'main', xml_archive=io.BytesIO(b'archive'),
                           xml_archive_filename='x.zip')
            outcomes.append('added')
        except Exception as exc:
            outcomes.append(type(exc).__name__)

    def second_writer():
        try:
            pm2.add_source('p', 'main', 'duplicate', xml_archive=io.BytesIO(b'archive'),
                           xml_archive_filename='x.zip')
            outcomes.append('duplicate-added')
        except ValueError:
            outcomes.append('duplicate-rejected')

    first = threading.Thread(target=first_writer)
    second = threading.Thread(target=second_writer)
    first.start()
    try:
        assert extraction_entered.wait(2)
        second.start()
        time.sleep(0.05)
        finish_extraction.set()
        first.join(3)
        second.join(3)
        assert not first.is_alive() and not second.is_alive()
        assert sorted(outcomes) == ['added', 'duplicate-rejected']
    finally:
        finish_extraction.set()
        pm1.close_all()
        pm2.close_all()


def test_archive_pruning_fails_closed_on_parent_stat_error(tmp_path, monkeypatch):
    from src.core.platform_check import prune_report_archives

    db_path = tmp_path / 'projects' / 'p' / 'index.db'
    report_dir = tmp_path / 'projects' / '.ariadna-service' / 'reports' / 'p'
    report_dir.mkdir(parents=True)
    archive = report_dir / ('platform-check-' + 'a' * 64 + '.zip')
    archive.write_bytes(b'keep')
    original_stat = Path.stat

    def denied_stat(path, *args, **kwargs):
        if path == report_dir:
            raise PermissionError('parent ACL denied')
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'stat', denied_stat)
    result = prune_report_archives(db_path)
    assert not result
    assert archive.exists()
