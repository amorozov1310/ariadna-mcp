"""Инварианты единой точки записи реестра (раунд 14, PR #104).

Каждый тест падает на 41bebf3 (прежняя голова PR) и проходит после правки:
запись реестра идёт только через _mutate_registry (R2/R3/R7), файловый замок
источника — только через _source_transaction (R5), копия индекса проверяется
по целостности (R10), ожидания на пути close_all ограничены (R11).

Фикстуры только синтетические, без реальных конфигураций.
"""

import contextlib
import io
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.core import project_manager as pm_module, source_delta
from src.core.project_manager import (ProjectManager, RegistryWriteBlocked,
                                     REGISTRY_WRITE_BLOCKED_TEXT)
from src.mcp_server.tools import execute_tool, is_error_text

FIXTURES = Path(__file__).parent / 'fixtures'


@pytest.fixture
def pm(tmp_path):
    manager = ProjectManager(str(tmp_path / 'registry'))
    manager.create_project('p', 'P')
    try:
        yield manager
    finally:
        manager.close_all()


def project_record(pm):
    return json.loads(pm.registry_path.read_bytes())['projects']['p']


def empty_zip():
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w'):
        pass
    stream.seek(0)
    return stream


def fail_replace_at(pm, monkeypatch, nth, *, persistent=False):
    """Публикация projects.json падает на nth-м (и далее) вызове os.replace."""
    actual = os.replace
    writes = []

    def observe(src, dst):
        if Path(dst) == pm.registry_path:
            writes.append(json.loads(Path(src).read_bytes()))
            if len(writes) == nth or (persistent and len(writes) > nth):
                raise OSError('контрольный отказ os.replace')
        return actual(src, dst)

    monkeypatch.setattr(os, 'replace', observe)
    return writes


def prepare_journal(pm):
    """Состояние после регистрации нового xml_path, до commit транзакции."""
    pm.add_source('p', 's', 'S', xml_archive=empty_zip(), xml_archive_filename='s.zip')
    assert pm.get_project('p').sources[0].xml_path == 'sources/s/xml'
    workspace = pm._source_delta_workspace('p', 's')
    backup = workspace / 'rollback'
    backup.mkdir(parents=True, exist_ok=True)
    source_delta._atomic_json(source_delta._journal_path(workspace), {
        'backup': str(backup), 'old': [], 'new': [],
        'prior_xml_path': '', 'committed': False,
    })


# ───────────── R2: соседние правки не публикуются чужой записью ─────────────

@pytest.mark.parametrize('other_operation', ['create', 'delete'])
def test_foreign_in_memory_status_stays_off_disk(pm, monkeypatch, other_operation):
    """(а) R2: статус чужого проекта, выставленный в памяти до сбоя его
    записи, не попадает на диск при записи соседнего проекта."""
    if other_operation == 'delete':
        pm.create_project('q', 'Q')
    at_write, resume = threading.Event(), threading.Event()
    real_save = pm._save_project_to_disk
    replace = os.replace
    result = []

    def pause(pid, project):
        at_write.set()
        assert resume.wait(8)
        return real_save(pid, project)

    def cut(src, dst):
        if threading.current_thread() is thread and Path(dst) == pm.registry_path:
            raise OSError('контрольный отказ публикации статуса')
        return replace(src, dst)

    thread = threading.Thread(target=lambda: result.append(pm.reindex_async('p')), daemon=True)
    with monkeypatch.context() as m:
        m.setattr(pm, '_save_project_to_disk', pause)
        m.setattr(os, 'replace', cut)
        thread.start()
        try:
            assert at_write.wait(4)
            before = project_record(pm)['status']
            if other_operation == 'create':
                pm.create_project('q', 'Q')
            else:
                assert pm.delete_project('q')
            published_by_other = project_record(pm)['status']
        finally:
            resume.set()
            thread.join(8)
    assert not thread.is_alive() and result[0]['status'] == 'error', result
    final_disk = project_record(pm)['status']
    assert published_by_other == final_disk == before


def test_updating_one_source_keeps_other_sources(pm):
    """(б) R2: переименование одного источника не откатывает метку другого,
    записанную другим менеджером при совпавшей сигнатуре файла."""
    pm.add_source('p', 'first', 'One')
    pm.add_source('p', 'second', 'Old')
    other = ProjectManager(str(pm.data_dir))
    try:
        timestamp = pm.registry_path.stat()
        other.update_source('p', 'second', label='New')
        os.utime(pm.registry_path, ns=(timestamp.st_atime_ns, timestamp.st_mtime_ns))
        assert pm._registry_signature() == pm._registry_sig
        assert project_record(pm)['sources'][1]['label'] == 'New'
        pm.update_source('p', 'first', label='Uno')
        labels = [source['label'] for source in project_record(pm)['sources']]
        assert labels == ['Uno', 'New']
    finally:
        other.close_all()


# ─────────── R3: структурно битый реестр блокирует запись ───────────────────

def test_structurally_invalid_registry_blocks_reindex(pm):
    """(в) R3: валидный JSON с невалидной записью проекта — reindex отклоняется
    тем же валидатором, что и чтение; байты файла не меняются. При валидном
    кэше чтение обслуживает его без пометки повреждения (приёмка #116)."""
    disk = json.loads(pm.registry_path.read_bytes())
    disk['projects']['other'] = {}
    broken = json.dumps(disk).encode('utf-8')
    pm.registry_path.write_bytes(broken)
    assert [p.id for p in pm.list_projects()] == ['p'] and pm._registry_error is None
    with pytest.raises(RegistryWriteBlocked):
        pm.reindex('p')
    assert pm.registry_path.read_bytes() == broken


@pytest.mark.parametrize('pending', [[{}], {}, None, 'gone', 1])
def test_invalid_service_field_blocks_write(pm, pending):
    """R3: битый pending_deletions (и поле не-список) — RegistryWriteBlocked,
    байты projects.json не меняются."""
    disk = json.loads(pm.registry_path.read_bytes())
    disk['pending_deletions'] = pending
    pm.registry_path.write_text(json.dumps(disk), encoding='utf-8')
    before = pm.registry_path.read_bytes()
    with pytest.raises(RegistryWriteBlocked):
        pm.update_project('p', name='Изменено')
    after = pm.registry_path.read_bytes()
    assert after == before
    assert json.loads(after)['projects']['p']['name'] == 'P'


def test_registry_temp_removed_when_encode_fails(pm):
    """R7: сбой кодирования при записи реестра не оставляет projects.json.*.tmp."""
    data = json.loads(pm.registry_path.read_bytes())
    data['projects']['p']['description'] = chr(0xD800)
    pm.registry_path.write_text(json.dumps(data, ensure_ascii=True), encoding='utf-8')
    before = pm.registry_path.read_bytes()
    assert pm.list_projects()[0].id == 'p'
    with pytest.raises(UnicodeEncodeError):
        pm.update_project('p', name='Red')
    leftovers = list(pm.data_dir.glob('projects.json.*.tmp'))
    assert leftovers == []
    assert pm.registry_path.read_bytes() == before


def test_cache_matches_disk_after_refused_stale_schema_status(tmp_path, monkeypatch):
    """R7: отказ записать статус после пересоздания старой схемы не оставляет
    в кэше статус, которого нет в последнем снимке на диске."""
    monkeypatch.setattr(pm_module, '_REGISTRY_MISSING_WAIT_SEC', 0.01)
    first = ProjectManager(str(tmp_path))
    first.create_project('p', 'P')
    db = first.get_db('p')
    db.conn.execute('DROP TABLE module_text')
    db.conn.commit()
    first.close_all()
    pm = ProjectManager(str(tmp_path))
    try:
        assert pm.get_project('p').status == 'empty'
        held = tmp_path / 'registry.previous'
        pm.registry_path.rename(held)
        with pytest.raises(RegistryWriteBlocked):
            pm.get_db('p')
        disk = json.loads(held.read_bytes())['projects']['p']['status']
        assert disk == 'empty'
        assert pm.get_project('p').status == disk
        assert not pm.registry_path.exists()
    finally:
        pm.close_all()


@pytest.mark.parametrize('state', ['structural', 'missing', 'corrupt'])
def test_glossary_write_refused_when_registry_bad(pm, monkeypatch, state):
    """(в) R3: запись словаря MCP отклоняется, когда реестр структурно бит,
    пропал или не разбирается; термин не сохраняется, файл не меняется."""
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w') as out:
        for file in FIXTURES.joinpath('xml_ru').rglob('*'):
            if file.is_file():
                out.write(file, file.relative_to(FIXTURES / 'xml_ru'))
    stream.seek(0)
    pm.add_source('p', 's', 'S', xml_archive=stream, xml_archive_filename='s.zip')
    pm.reindex('p')
    pm.get_db('p')
    monkeypatch.setattr(pm_module, '_REGISTRY_MISSING_WAIT_SEC', 0.01)
    reg = pm.registry_path
    before = reg.read_bytes()
    if state == 'missing':
        reg.rename(reg.with_suffix('.held'))
    elif state == 'corrupt':
        reg.write_bytes(b'{broken')
    else:
        data = json.loads(before)
        data['projects']['other'] = {}
        reg.write_bytes(json.dumps(data).encode('utf-8'))
    assert [p.id for p in pm.list_projects()] == ['p']
    result = execute_tool(pm, 'add_glossary_term',
                          {'project_id': 'p', 'target': 'Справочник.Склады', 'terms': 'пример'})
    glossary = pm.get_glossary('p')
    terms = [item.terms for item in glossary.entries()]
    assert is_error_text(result) and not terms


@pytest.mark.parametrize('state', ['missing', 'corrupt'])
def test_glossary_http_save_refused_when_registry_unreadable(pm, monkeypatch, state):
    """R3/R6: сохранение термина через Web UI при пропавшем или нечитаемом
    реестре — тот же 409, термин не записан."""
    from fastapi.testclient import TestClient
    from src.web import app as app_module

    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w') as out:
        for file in FIXTURES.joinpath('xml_ru').rglob('*'):
            if file.is_file():
                out.write(file, file.relative_to(FIXTURES / 'xml_ru'))
    stream.seek(0)
    pm.add_source('p', 's', 'S', xml_archive=stream, xml_archive_filename='s.zip')
    pm.reindex('p')
    monkeypatch.setattr(pm_module, '_REGISTRY_MISSING_WAIT_SEC', 0.01)
    reg = pm.registry_path
    if state == 'missing':
        reg.rename(reg.with_suffix('.held'))
    else:
        reg.write_bytes(b'{broken')
    monkeypatch.setattr(app_module, '_pm', pm)
    client = TestClient(app_module.app, headers={'Host': '127.0.0.1:19878'},
                        follow_redirects=False)
    response = client.post('/api/projects/p/glossary',
                           data={'target': 'Справочник.Склады', 'terms': 'пример'})
    terms = [item.terms for item in pm.get_glossary('p').entries()]
    assert response.status_code == 409
    assert response.json()['detail'] == REGISTRY_WRITE_BLOCKED_TEXT
    assert terms == []


# ─────────── R7: сбой os.replace на каждом публичном пути записи ────────────

@pytest.mark.parametrize('action', [
    'create_project', 'update_project', 'delete_project', 'finalize_delete',
    'set_comparison', 'add_source', 'update_source', 'remove_source',
    'ensure_source_xml_path', 'apply_source_delta', 'recover_xml_path',
    'start_reindex', 'finish_reindex', 'reset_stale', 'stale_schema_status',
])
def test_os_replace_failure_leaves_cache_equal_to_disk(pm, monkeypatch, action):
    """(г) R7: для каждого публичного пути записи инъекция OSError в os.replace
    оставляет кэш равным байтам на диске и не оставляет временный файл."""
    manager = pm
    if action == 'stale_schema_status':
        # Штатный путь открытия старой схемы без выгрузки для пересборки:
        # кэш сверяется с диском у ТОГО ЖЕ менеджера, чья запись упала.
        db = pm.get_db('p')
        db.conn.execute('DROP TABLE module_text')
        db.conn.commit()
        pm.close_all()
        manager = ProjectManager(str(pm.data_dir))
        calls = {'stale_schema_status': lambda: manager.get_db('p')}
        fail_on = 1
    else:
        pm.create_project('q', 'Q')
        if action == 'recover_xml_path':
            prepare_journal(pm)
        else:
            pm.add_source('p', 's', 'S')
        if action == 'ensure_source_xml_path':
            root = pm.projects_dir / 'p' / 'sources' / 's' / 'xml'
            root.mkdir(parents=True, exist_ok=True)
            (root / 'synthetic.xml').write_bytes(b'<root/>')
        if action == 'reset_stale':
            pm.update_project('p', status='indexing')
        if action in ('apply_source_delta',):
            manifest = pm.source_file_manifest('p', 's')
        fail_on = 2 if action in ('finalize_delete', 'finish_reindex', 'apply_source_delta') else 1
        calls = {
            'create_project': lambda: pm.create_project('new', 'New'),
            'update_project': lambda: pm.update_project('p', name='Renamed'),
            'delete_project': lambda: pm.delete_project('p'),
            'finalize_delete': lambda: pm.delete_project('p'),
            'set_comparison': lambda: pm.set_comparison('p', 'q'),
            'add_source': lambda: pm.add_source('p', 'second', 'Second'),
            'update_source': lambda: pm.update_source('p', 's', label='Other'),
            'remove_source': lambda: pm.remove_source('p', 's'),
            'ensure_source_xml_path': lambda: pm.ensure_source_xml_path('p', 's'),
            # Первая публикация (регистрация xml_path) проходит, сбой ZIP и
            # отказ компенсирующей записи — прежняя голова оставляла в кэше
            # откаченный путь, не совпадающий с диском.
            'apply_source_delta': lambda: pm.apply_source_delta(
                'p', 's', io.BytesIO(b'invalid ZIP'), manifest['version'], manifest),
            'recover_xml_path': lambda: pm.source_file_manifest('p', 's'),
            'start_reindex': lambda: pm.reindex('p'),
            'finish_reindex': lambda: pm.reindex('p'),
            'reset_stale': lambda: pm.reset_stale_indexing(),
        }
    with monkeypatch.context() as m:
        writes = fail_replace_at(manager, m, fail_on, persistent=True)
        try:
            calls[action]()
        except Exception as exc:
            failure = type(exc).__name__
        else:
            failure = None
    assert failure and len(writes) >= fail_on
    disk = json.loads(manager.registry_path.read_bytes())
    cache = {p.id: manager._project_to_dict(p) for p in manager.list_projects()}
    same = disk['projects'] == cache and \
        set(disk['pending_deletions']) == manager._pending_project_deletions
    temps = list(manager.data_dir.glob('projects.json.*.tmp'))
    if action == 'stale_schema_status':
        manager.close_all()
    assert same and not temps


# ─────────── R5: единая точка входа в файловый замок источника ──────────────

@pytest.mark.parametrize('entry', ['update_source', 'remove_source', 'apply_source_delta',
                                   'source_file_manifest', 'ensure_source_xml_path', 'reindex'])
def test_every_source_file_lock_path_holds_registry_first(pm, monkeypatch, entry):
    """R5: каждый путь к файловому замку транзакции источника входит в него,
    уже держа реестровый замок, и не берёт реестровый замок заново внутри."""
    pm.add_source('p', 's', 'S')
    manifest = pm.source_file_manifest('p', 's')
    registry = pm._registry_lock()
    transaction = source_delta.transaction_lock
    in_tx = False
    file_entry = []
    nested = []

    @contextlib.contextmanager
    def observe_transaction(*args, **kwargs):
        nonlocal in_tx
        with transaction(*args, **kwargs):
            file_entry.append(registry._is_owned())
            in_tx = True
            try:
                yield
            finally:
                in_tx = False

    @contextlib.contextmanager
    def observe_registry():
        if in_tx:
            nested.append(registry._is_owned())
        with registry:
            yield

    with monkeypatch.context() as m:
        m.setattr(source_delta, 'transaction_lock', observe_transaction)
        m.setattr(pm, '_registry_lock', observe_registry)
        try:
            if entry == 'update_source':
                pm.update_source('p', 's', label='New')
            elif entry == 'remove_source':
                pm.remove_source('p', 's')
            elif entry == 'apply_source_delta':
                pm.apply_source_delta('p', 's', empty_zip(), manifest['version'], manifest)
            elif entry == 'source_file_manifest':
                pm.source_file_manifest('p', 's')
            elif entry == 'ensure_source_xml_path':
                pm.ensure_source_xml_path('p', 's')
            else:
                pm.reindex('p')
        except source_delta.DeltaError:
            pass    # занятый источник или конфликт — порядок замков уже записан
    assert file_entry and all(file_entry), file_entry
    assert False not in nested, nested


def test_source_file_lock_has_single_entry_point():
    """R5: единственная точка входа в файловый замок — помощник
    _source_transaction; любой иной вызов source_delta.transaction_lock из
    project_manager обошёл бы проверку порядка замков и упал бы здесь."""
    source = Path(pm_module.__file__).read_text(encoding='utf-8')
    start = source.index('    def _source_transaction')
    end = source.index('    def ', start + len('    def _source_transaction'))
    body = source[start:end]
    assert 'source_delta.transaction_lock(' in body
    for match in re.finditer(r'source_delta\.transaction_lock\(', source):
        assert start <= match.start() < end, (
            f'вызов source_delta.transaction_lock вне _source_transaction: '
            f'строка {source[:match.start()].count(chr(10)) + 1}')


def test_source_file_lock_asserts_registry_held(pm, monkeypatch):
    """R5: проверка в коде на точке захвата файлового замка — если текущий
    поток не держит реестровый замок, помощник поднимает AssertionError."""
    # Держим реальный замок живым (карта замков слабая), но не владеем им.
    real_lock = pm._registry_lock()

    def non_owning_lock():
        @contextlib.contextmanager
        def locked():
            yield
        return locked()

    with monkeypatch.context() as m:
        m.setattr(pm, '_registry_lock', non_owning_lock)
        with pytest.raises(AssertionError, match='реестрового замка'):
            with pm._source_transaction(pm._source_delta_workspace('p', 's')):
                pass
    assert not real_lock._is_owned()


# ─────────── R10: копия индекса готова только при целостности ───────────────

@pytest.mark.parametrize('truncate', [False, True])
def test_wal_snapshot_copy_validated_by_quick_check(pm, tmp_path, monkeypatch, truncate):
    """R10: готовность копии индекса — по PRAGMA quick_check, а не по размеру
    основного файла: зафиксированные страницы WAL переносятся backup API, и
    основной файл меньше логического снимка. Полная копия принимается,
    усечённая до размера основного файла — отклоняется и удаляется."""
    db = pm.get_db('p')
    conn = db.conn
    assert conn.execute('PRAGMA journal_mode').fetchone()[0].lower() == 'wal'
    conn.execute('PRAGMA wal_autocheckpoint=0')
    conn.execute('CREATE TABLE review_probe(payload BLOB)')
    conn.commit()
    conn.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchall()
    conn.execute('INSERT INTO review_probe VALUES (zeroblob(2097152))')
    conn.commit()
    main_size = pm._index_path('p').stat().st_size
    logical_size = conn.execute('PRAGMA page_count').fetchone()[0] * \
        conn.execute('PRAGMA page_size').fetchone()[0]
    assert logical_size > main_size
    migrating = ProjectManager(str(pm.data_dir), str(tmp_path / 'index'))
    primary_backup = pm_module._copy_sqlite
    sizes = []

    def backup(src, dst):
        primary_backup(src, dst)
        sizes.append(Path(dst).stat().st_size)
        if truncate:
            with Path(dst).open('r+b') as out:
                out.truncate(main_size)

    try:
        with monkeypatch.context() as m:
            m.setattr(pm_module, '_copy_sqlite', backup)
            migrated = migrating.migrate_index_dir()
        new = migrating._index_path('p')
        validity = 'absent'
        if new.exists():
            try:
                with contextlib.closing(sqlite3.connect(new)) as check:
                    validity = check.execute('PRAGMA quick_check').fetchone()[0]
            except sqlite3.DatabaseError as exc:
                validity = str(exc)
        assert sizes == [logical_size]
        if truncate:
            assert migrated == [] and not new.exists()
        else:
            assert migrated == ['p'] and validity == 'ok'
    finally:
        migrating.close_all()


# ─────────── R11: ожидания на пути close_all ограничены ─────────────────────

def test_close_all_reports_idle_trim_thread_after_deadline(pm, monkeypatch, caplog):
    """R11: ожидание sqlite-reader-idle-trim ограничено единым помощником;
    имя неостановленного потока — в логе, закрытие продолжается."""
    monkeypatch.setattr(pm_module, 'READER_IDLE_SEC', 0.1)
    db = pm.get_db('p')
    entered, release = threading.Event(), threading.Event()

    def slow_trim(*args, **kwargs):
        entered.set()
        release.wait(12)

    monkeypatch.setattr(db, 'trim_idle_readers', slow_trim)
    worker = pm._reader_trim_thread
    try:
        assert entered.wait(3)
        with caplog.at_level(logging.ERROR, logger='ariadna'):
            start = time.monotonic()
            pm.close_all()
            elapsed = time.monotonic() - start
        logs = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
        assert worker.is_alive()
        assert any(worker.name in msg for msg in logs)
        assert elapsed < 10
    finally:
        release.set()
        worker.join(3)


def test_close_all_bounds_wait_for_index_opening(pm, monkeypatch, caplog):
    """R11: событие открытия индекса на пути close_all ждётся с таймаутом —
    ни одного event.wait() без срока; имя зависшего потока — в логе."""
    monkeypatch.setattr(pm_module, '_REPORT_JOBS_WAIT_SEC', 0.1)
    connected, release = threading.Event(), threading.Event()
    connect = pm_module.Database.connect
    name = 'review-report-opening-index'

    def gated_connect(self, *args, **kwargs):
        if threading.current_thread().name == name:
            connected.set()
            assert release.wait(8)
        return connect(self, *args, **kwargs)

    def open_db():
        try:
            pm.get_db('p')
        except RuntimeError:
            pass    # Закрытие меняет поколение пула, текущее открытие прекращается.

    monkeypatch.setattr(pm_module.Database, 'connect', gated_connect)
    pm._start_platform_worker(open_db, name)
    closer = threading.Thread(target=pm.close_all, daemon=True)
    try:
        assert connected.wait(3)
        event = pm._db_opening['p']
        wait = event.wait
        observed_timeouts = []

        def observe(timeout=None):
            observed_timeouts.append(timeout)
            return wait(timeout)

        monkeypatch.setattr(event, 'wait', observe)
        with caplog.at_level(logging.ERROR, logger='ariadna'):
            closer.start()
            assert connected.wait(3)
            closer.join(0.2)
            still_waiting = closer.is_alive()
            logs = [r.getMessage() for r in caplog.records if name in r.getMessage()]
        assert all(t is not None for t in observed_timeouts), observed_timeouts
        assert still_waiting and logs
    finally:
        release.set()
        if closer.ident:
            closer.join(5)
        assert not closer.is_alive()


# ─────────── R1/R10: индекс переносит только процесс-писатель ───────────────

_READER_MIGRATE = """
import json, sys
from pathlib import Path
from src.core.project_manager import ProjectManager
data, index = sys.argv[1], sys.argv[2]
pm = ProjectManager(data, index_dir=index)
try:
    migrated = pm.migrate_index_dir()
    dest = Path(index) / 'p' / 'index.db'
    print(json.dumps({
        'readonly': bool(pm.registry_readonly),
        'migrated': migrated,
        'dest': dest.is_file(),
    }))
finally:
    pm.close_all()
"""


def test_reader_process_does_not_migrate_index(tmp_path):
    """R1/R10: два процесса на одном каталоге. Читатель индекс не переносит;
    после публикации писателем целевой index.db цел и хранит данные."""
    data = tmp_path / 'data'
    index = tmp_path / 'index'
    pm = ProjectManager(str(data))
    try:
        pm.create_project('p', 'P')
        db = pm.get_db('p')
        db.conn.execute('CREATE TABLE review_marker (i INTEGER)')
        db.conn.execute('INSERT INTO review_marker VALUES (17)')
        db.conn.commit()
        dest = index / 'p' / 'index.db'
        assert pm._index_path('p').is_file() and not dest.exists()
        env = os.environ.copy()
        root = Path(__file__).resolve().parents[1]
        env['PYTHONPATH'] = str(root)
        child = subprocess.run(
            [sys.executable, '-c', _READER_MIGRATE, str(data), str(index)],
            cwd=str(root), env=env, capture_output=True, text=True,
            timeout=30, check=True)
        report = json.loads(child.stdout.strip().splitlines()[-1])
        assert report['readonly'] is True
        assert report['migrated'] == []
        assert report['dest'] is False and not dest.exists()
        writer = ProjectManager(str(data), index_dir=str(index))
        try:
            assert writer.migrate_index_dir() == ['p']
            with contextlib.closing(sqlite3.connect(dest.as_uri() + '?mode=ro', uri=True)) as check:
                assert check.execute('SELECT i FROM review_marker').fetchone() == (17,)
            size = dest.stat().st_size
            assert size > 0
            assert writer.migrate_index_dir() == []
            assert dest.stat().st_size == size
            with contextlib.closing(sqlite3.connect(dest.as_uri() + '?mode=ro', uri=True)) as check:
                assert check.execute('SELECT i FROM review_marker').fetchone() == (17,)
        finally:
            writer.close_all()
    finally:
        pm.close_all()


def _thread_stack(thread: threading.Thread) -> list[str]:
    frame = sys._current_frames().get(thread.ident)
    found = []
    while frame is not None:
        found.append(frame.f_code.co_name)
        frame = frame.f_back
    return found


def _wait_blocked(thread: threading.Thread, names: set[str], seconds: float = 5) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if names.intersection(_thread_stack(thread)):
            return True
        time.sleep(0.01)
    return False


def test_get_db_and_remove_source_do_not_deadlock(tmp_path):
    """R5: get_db и remove_source на одном индексе заканчиваются за 10 с.

    Сценарий приёмки: чужая транзакция держит запись SQLite, открытие индекса
    блокируется в схеме, удаление источника доходит до connect, затем запись
    отпускается. На прежней голове потоки оставались в _load_registry и connect.
    """
    pm = ProjectManager(str(tmp_path))
    pm.create_project('p', 'P')
    pm.add_source('p', 's', 'S')
    path = pm._index_path('p')
    initial = pm_module.Database(str(path))
    initial.connect()
    initial.close()
    holder = sqlite3.connect(path)
    holder.execute('BEGIN IMMEDIATE')
    errors: list[BaseException] = []

    def open_index():
        try:
            pm.get_db('p')
        except BaseException as exc:
            errors.append(exc)

    def remove():
        try:
            pm.remove_source('p', 's')
        except BaseException as exc:
            errors.append(exc)

    opening = threading.Thread(target=open_index, name='open-index', daemon=True)
    removing = threading.Thread(target=remove, name='remove-source', daemon=True)
    finished = False
    try:
        opening.start()
        assert _wait_blocked(opening, {'init_schema', 'connect', '_open_conn'})
        removing.start()
        assert _wait_blocked(removing, {'connect', '_open_conn'})
        holder.rollback()
        started = time.monotonic()
        opening.join(10)
        remaining = max(0.0, 10 - (time.monotonic() - started))
        removing.join(remaining)
        finished = not opening.is_alive() and not removing.is_alive()
        assert finished
        assert not errors
        assert all(source.id != 's' for source in pm.get_project('p').sources)
    finally:
        holder.close()
        # Зависшие потоки держат реестровый замок: close_all встал бы
        # в ту же очередь. Они демоны и живут только до конца процесса.
        if finished:
            pm.close_all()
