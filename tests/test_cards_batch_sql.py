"""
Сборка карточек партиями: фильтр module_ids — в SQL, синонимы объектов —
один раз на всю сборку (src/core/cards.py: build_cards, refresh_card_index).

Раньше каждая партия refresh_card_index выбирала и сортировала все процедуры
индекса и строила _synonym_lookup заново, а нужные модули отбирались в
Python. Карточки от этого не меняются — проверяется по content_hash.
"""

import re
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from fixture_zip import zip_dir
from src.core import cards
from src.core.cards import build_cards, refresh_card_index
from src.core.project_manager import ProjectManager

FIXTURES = Path(__file__).parent / 'fixtures'


@pytest.fixture
def pm():
    with tempfile.TemporaryDirectory() as tmpdir:
        manager = ProjectManager(tmpdir)
        manager.create_project('p1', 'p1')
        manager.add_source('p1', 'main', 'Main', xml_archive=zip_dir(FIXTURES / 'xml_ru'),
                           xml_archive_filename='x.zip')
        manager.reindex('p1')
        try:
            yield manager
        finally:
            manager.close_all()


def _hashes(conn) -> dict:
    return {(r[0], r[1]): r[2] for r in conn.execute(
        """SELECT p.module_id || ':' || p.name, c.chunk_no, c.content_hash
           FROM card_chunks c JOIN procedures p ON p.id = c.procedure_id""")}


def test_batched_rebuild_selects_only_batch_and_keeps_hashes(pm, monkeypatch):
    db = pm.get_db('p1')
    conn = db.conn
    before = _hashes(conn)
    modules = conn.execute(
        "SELECT COUNT(DISTINCT module_id) FROM procedures").fetchone()[0]
    assert modules > 4 and before

    # Всё пересобрать заново, партиями по 2 модуля.
    conn.execute("DELETE FROM card_modules")
    conn.execute("DELETE FROM card_chunks")
    conn.commit()

    lookups = []
    original_lookup = cards._synonym_lookup
    monkeypatch.setattr(cards, '_synonym_lookup',
                        lambda c: lookups.append(1) or original_lookup(c))
    trace: list[str] = []
    reader = db.read_conn()
    reader._conn.set_trace_callback(trace.append)
    try:
        stats = refresh_card_index(pm.get_search('p1'), batch=2)
    finally:
        reader._conn.set_trace_callback(None)

    assert stats['modules'] == modules
    assert _hashes(conn) == before
    assert len(lookups) == 1, 'синонимы объектов — один раз на всю сборку'

    selects = [s for s in trace if 'FROM procedures p JOIN modules m' in s]
    assert len(selects) == (modules + 1) // 2
    for sql in selects:
        found = re.search(r'm\.id IN \(([^)]*)\)', sql)
        assert found, sql
        assert len(found.group(1).split(',')) <= 2


def test_module_ids_filter_matches_full_build(pm, monkeypatch):
    engine = pm.get_search('p1')
    full = {c.procedure_id: c.content_hash for c in build_cards(engine)}
    ids = [r[0] for r in pm.get_db('p1').conn.execute("SELECT id FROM modules ORDER BY id")]
    some = set(ids[::2])
    part = {c.procedure_id: c.content_hash for c in build_cards(engine, module_ids=some)}
    assert part and all(full[pid] == h for pid, h in part.items())
    expected = {pid for pid, in pm.get_db('p1').conn.execute(
        f"SELECT id FROM procedures WHERE module_id IN ({','.join(map(str, some))})")}
    assert set(part) == expected
    assert list(build_cards(engine, module_ids=set())) == []

    # Больше id, чем уходит в один запрос, — несколько запросов, тот же итог.
    monkeypatch.setattr(cards, 'MODULE_IDS_PER_QUERY', 1)
    split = [c.procedure_id for c in build_cards(engine, module_ids=set(ids))]
    assert split == list(full)
