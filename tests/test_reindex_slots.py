"""Общая очередь переиндексаций сервера (src/core/reindex_slots.py).

Несколько экземпляров Ариадны на одном хосте делят каталог слотов
(ARIADNA_REINDEX_SLOTS_DIR): переиндексация, не получившая слот, ждёт со
статусом indexing, фазой 'queued' и местом в очереди. Без переменной
окружения (и на Windows, где нет fcntl) поведение прежнее.

Экземпляры моделируются двумя ProjectManager с разными data_dir в одном
процессе: flock принадлежит открытому файлу, поэтому потоки соревнуются за
слоты так же, как разные контейнеры. Убитый владелец — отдельный подпроцесс.
"""

import io
import os
import sqlite3
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.core import reindex_slots
from src.core.indexer import Indexer
from src.core.project_manager import ProjectManager
from src.mcp_server.tools import execute_tool

FIXTURES = Path(__file__).parent / 'fixtures'
ROOT = Path(__file__).parent.parent

posix_only = pytest.mark.skipif(reindex_slots.fcntl is None,
                                reason='flock есть только на POSIX')


@pytest.fixture(autouse=True)
def _fast_poll(monkeypatch):
    monkeypatch.setattr(reindex_slots, 'POLL_SEC', 0.02)
    monkeypatch.delenv(reindex_slots.ENV_DIR, raising=False)
    monkeypatch.delenv(reindex_slots.ENV_SLOTS, raising=False)


def _archive():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as zf:
        for path in (FIXTURES / 'xml_ru').rglob('*'):
            if path.is_file():
                zf.write(path, path.relative_to(FIXTURES / 'xml_ru'))
    buf.seek(0)
    return buf


def _pm(data_dir: Path) -> ProjectManager:
    pm = ProjectManager(str(data_dir))
    pm.create_project('p1', 'p1')
    pm.add_source('p1', 'main', 'Main', xml_archive=_archive(), xml_archive_filename='x.zip')
    return pm


def _wait(predicate, what: str, timeout: float = 20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError(f'не дождались: {what}')


def _phase(pm) -> str:
    with pm.read_lease('p1') as db:
        return db.get_index_progress().get('progress_phase', '')


def _status_text(pm) -> str:
    return execute_tool(pm, 'get_index_status', {'project_id': 'p1'})


def _enable(monkeypatch, slots_dir: Path, slots: int = 1):
    monkeypatch.setenv(reindex_slots.ENV_DIR, str(slots_dir))
    monkeypatch.setenv(reindex_slots.ENV_SLOTS, str(slots))


def _waiter(slots: reindex_slots.ReindexSlots, project: str, positions: list,
            acquired: list, hold: float = 0.0):
    """Поток: встать в очередь, записать порядок получения слота, отпустить."""
    def run():
        slot = slots.acquire(project, on_wait=positions.append)
        acquired.append(project)
        time.sleep(hold)
        slot.release()
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


# ---------------------------------------------------------------- без очереди

def test_without_env_queue_is_disabled(tmp_path, monkeypatch):
    assert reindex_slots.from_env() is None
    calls = []
    real = reindex_slots.ReindexSlots.acquire
    monkeypatch.setattr(reindex_slots.ReindexSlots, 'acquire',
                        lambda self, *a, **kw: calls.append(1) or real(self, *a, **kw))
    pm = _pm(tmp_path / 'a')
    try:
        pm.reindex('p1')
        assert pm.get_project('p1').status == 'ready'
        assert calls == []
        assert pm.reindex_queue_position('p1') == 0
        text = _status_text(pm)
        assert 'queued' not in text and 'Queue position' not in text, text
    finally:
        pm.close_all()


def test_windows_without_fcntl_is_noop(tmp_path, monkeypatch):
    _enable(monkeypatch, tmp_path / 'slots')
    monkeypatch.setattr(reindex_slots, 'fcntl', None)
    assert reindex_slots.from_env() is None


# --------------------------------------------------------------- сам семафор

@posix_only
def test_fifo_order_of_three_waiters(tmp_path):
    slots = reindex_slots.ReindexSlots(tmp_path, 1)
    holder = slots.acquire('holder')
    acquired, threads, positions = [], [], {}
    for n, name in enumerate(('w1', 'w2', 'w3'), start=1):
        positions[name] = []
        threads.append(_waiter(slots, name, positions[name], acquired, hold=0.05))
        # Следующий встаёт в очередь только после того, как этот её увидел.
        _wait(lambda name=name: positions[name], f'{name} в очереди')
        assert positions[name][0] == n
    holder.release()
    for thread in threads:
        thread.join(10)
    assert acquired == ['w1', 'w2', 'w3']
    # Позиция только убывает по мере продвижения очереди.
    assert positions['w3'] == sorted(positions['w3'], reverse=True)
    assert not list((tmp_path / 'wait').iterdir())


@posix_only
def test_two_slots_run_two_at_once(tmp_path):
    slots = reindex_slots.ReindexSlots(tmp_path, 2)
    first = slots.acquire('a')
    second = slots.acquire('b')       # второй слот свободен — без ожидания
    assert {first.index, second.index} == {0, 1}
    positions, acquired = [], []
    thread = _waiter(slots, 'c', positions, acquired)
    _wait(lambda: positions, 'c в очереди')
    assert positions == [1] and acquired == []
    second.release()
    thread.join(10)
    assert acquired == ['c']
    first.release()


_HOLDER = r'''
import sys, time
sys.path.insert(0, sys.argv[1])
from src.core import reindex_slots
slots = reindex_slots.ReindexSlots(sys.argv[2], 1)
mode = sys.argv[3]
if mode == 'slot':
    slots.acquire('killed')
    print('held', flush=True)
else:
    slots.acquire('killed', on_wait=lambda p: print('waiting', flush=True))
time.sleep(600)
'''


def _spawn(slots_dir: Path, mode: str) -> subprocess.Popen:
    proc = subprocess.Popen([sys.executable, '-c', _HOLDER, str(ROOT), str(slots_dir), mode],
                            stdout=subprocess.PIPE, text=True)
    line = proc.stdout.readline().strip()
    assert line in ('held', 'waiting'), line
    return proc


@posix_only
def test_killed_process_releases_its_slot(tmp_path):
    proc = _spawn(tmp_path, 'slot')
    try:
        slots = reindex_slots.ReindexSlots(tmp_path, 1)
        positions, acquired = [], []
        thread = _waiter(slots, 'next', positions, acquired)
        _wait(lambda: positions, 'ожидание слота, занятого подпроцессом')
        time.sleep(0.2)
        assert acquired == []
        proc.kill()
        proc.wait(10)
        thread.join(10)
        assert acquired == ['next']
    finally:
        proc.kill()
        proc.wait(10)


@posix_only
def test_killed_waiter_leaves_queue(tmp_path):
    slots = reindex_slots.ReindexSlots(tmp_path, 1)
    holder = slots.acquire('holder')
    proc = _spawn(tmp_path, 'wait')      # подпроцесс — первый в очереди
    try:
        positions, acquired = [], []
        thread = _waiter(slots, 'mine', positions, acquired)
        _wait(lambda: positions, 'второй в очереди')
        assert positions == [2]
        proc.kill()
        proc.wait(10)
        _wait(lambda: positions[-1] == 1, 'мёртвый билет убран')
        holder.release()
        thread.join(10)
        assert acquired == ['mine']
        assert not list((tmp_path / 'wait').iterdir())
    finally:
        proc.kill()
        proc.wait(10)


# ------------------------------------------------------------- ProjectManager

@posix_only
def test_second_instance_is_queued_until_first_finishes(tmp_path, monkeypatch):
    _enable(monkeypatch, tmp_path / 'slots', 1)
    pm_a = _pm(tmp_path / 'a')
    pm_b = _pm(tmp_path / 'b')
    release = threading.Event()
    entered = threading.Event()
    real = Indexer.index_bsl

    def held(self, *a, **kw):
        # Первый прогон (экземпляр A) держит слот, пока тест не отпустит.
        if not entered.is_set():
            entered.set()
            release.wait(30)
        return real(self, *a, **kw)

    monkeypatch.setattr(Indexer, 'index_bsl', held)
    try:
        assert pm_a.reindex_async('p1')['status'] == 'started'
        assert entered.wait(20)

        assert pm_b.reindex_async('p1')['status'] == 'started'
        _wait(lambda: _phase(pm_b) == 'queued', 'B в очереди')
        assert pm_b.get_project('p1').status == 'indexing'
        assert pm_b.reindex_queue_position('p1') == 1
        text = _status_text(pm_b)
        assert text.startswith('Status: indexing'), text
        assert 'Progress phase: queued' in text and 'Queue position: 1' in text, text
        # Повторный запрос, пока B ждёт в очереди, — прежний ответ.
        assert pm_b.reindex_async('p1')['status'] == 'already_running'
        # A работает, а не ждёт.
        assert _phase(pm_a) != 'queued' and pm_a.reindex_queue_position('p1') == 0

        release.set()
        _wait(lambda: pm_a.get_project('p1').status == 'ready', 'A готов')
        _wait(lambda: pm_b.get_project('p1').status == 'ready', 'B готов')
        assert pm_b.reindex_queue_position('p1') == 0
        assert 'queued' not in _status_text(pm_b)
    finally:
        release.set()
        pm_a.close_all()
        pm_b.close_all()


@posix_only
def test_web_status_reports_queue_position(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from src.web import app as web_app

    _enable(monkeypatch, tmp_path / 'slots', 1)
    holder = reindex_slots.ReindexSlots(tmp_path / 'slots', 1).acquire('other-instance')
    pm = _pm(tmp_path / 'a')
    previous = web_app._pm
    try:
        web_app.set_pm(pm)
        client = TestClient(web_app.app, headers={'Host': '127.0.0.1:19878'})
        assert client.get('/api/projects/p1/status').json()['queue_position'] == 0
        assert pm.reindex_async('p1')['status'] == 'started'
        _wait(lambda: client.get('/api/projects/p1/status').json()['progress_phase'] == 'queued',
              'queued в /status')
        body = client.get('/api/projects/p1/status').json()
        assert body['status'] == 'indexing' and body['queue_position'] == 1, body
        holder.release()
        _wait(lambda: client.get('/api/projects/p1/status').json()['status'] == 'ready', 'ready')
        assert client.get('/api/projects/p1/status').json()['queue_position'] == 0
    finally:
        holder.release()
        web_app.set_pm(previous)
        pm.close_all()


@posix_only
def test_schema_rebuild_goes_through_slots(tmp_path, monkeypatch):
    pm = _pm(tmp_path / 'a')
    pm.reindex('p1')
    pm.close_all()
    conn = sqlite3.connect(tmp_path / 'a' / 'projects' / 'p1' / 'index.db')
    try:
        conn.execute('DROP TABLE module_text')
        conn.commit()
    finally:
        conn.close()

    _enable(monkeypatch, tmp_path / 'slots', 1)
    holder = reindex_slots.ReindexSlots(tmp_path / 'slots', 1).acquire('other-instance')
    pm = ProjectManager(str(tmp_path / 'a'))
    try:
        pm.get_db('p1')                    # старая схема — автопересборка
        _wait(lambda: _phase(pm) == 'queued', 'автопересборка в очереди')
        assert pm.reindex_queue_position('p1') == 1
        holder.release()
        _wait(lambda: pm.get_project('p1').status == 'ready', 'автопересборка завершена')
    finally:
        holder.release()
        pm.close_all()
