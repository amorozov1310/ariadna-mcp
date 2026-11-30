"""
Кэши и пути по каноническому ID (пункт 9, issue #107 доп).

R9 ввёл канонический ID: get_project находит проект по casefold, а внутренние
структуры должны ключеваться каноническим написанием реестра. Иначе «Demo» и
«demo» дают два ключа: пул открывает вторую БД, кэши сравнений/проверки/ошибок
промахиваются, а пути источников указывают на несуществующий каталог. Эти
тесты фиксируют, что один и тот же проект в разном регистре — это один ключ,
один каталог и тот же отказ.
"""

import io
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest

from src.core.project_manager import ProjectManager, ReindexInProgressError

FIXTURES = Path(__file__).parent / 'fixtures'


def _pm(tmpdir: str, project_id: str = 'Demo', *, with_source: bool = True) -> ProjectManager:
    """Проект (с источником из фикстуры) — как его создаёт Web UI."""
    pm = ProjectManager(tmpdir)
    pm.create_project(project_id, 'Демо-конфигурация')
    if with_source:
        shutil.copytree(FIXTURES / 'xml_ru',
                        pm.projects_dir / project_id / 'sources' / 'main' / 'xml')
        pm.add_source(project_id, 'main', 'Основная')
    return pm


def test_db_pool_one_key_across_case(tmp_path):
    """get_db('Demo') и get_db('demo') — один Database и один ключ пула."""
    pm = _pm(str(tmp_path), 'Demo')
    try:
        assert pm.get_db('Demo') is pm.get_db('demo')
        assert list(pm._db_pool.keys()) == ['Demo']
    finally:
        pm.close_all()


def test_delete_refuses_during_reindex_in_other_case(tmp_path):
    """delete_project('Demo') при идущем reindex('demo') — тот же отказ, что и
    при одинаковом регистре: блокировка переиндексации одна на casefold."""
    pm = _pm(str(tmp_path), 'Demo')
    try:
        lock = pm._reindex_lock('demo')          # то же, что и для 'Demo'
        lock.acquire()
        try:
            with pytest.raises(ReindexInProgressError):
                pm.delete_project('Demo')
            with pytest.raises(ReindexInProgressError):
                pm.remove_source('demo', 'main')
            # Ничего не удалено.
            assert [s.id for s in pm.get_project('Demo').sources] == ['main']
            assert (pm.projects_dir / 'Demo' / 'sources' / 'main').is_dir()
        finally:
            lock.release()
    finally:
        pm.close_all()


def test_remove_source_second_call_other_case_gets_keyerror(tmp_path):
    """remove_source('Demo', s), затем remove_source('demo', s) — второй даёт
    явный KeyError (источник уже удалён), а не двойное удаление."""
    pm = _pm(str(tmp_path), 'Demo')
    try:
        pm.remove_source('Demo', 'main')
        with pytest.raises(KeyError):
            pm.remove_source('demo', 'main')
        assert pm.get_project('Demo').sources == []
        # Второго каталога проекта не появилось: на диске только каноническое
        # написание (имя каталога, а не регистронезависимый путь — иначе на
        # Windows 'demo' разрешился бы в тот же 'Demo').
        assert [p.name for p in pm.projects_dir.iterdir()] == ['Demo']
    finally:
        pm.close_all()


def test_source_paths_use_canonical_id_across_case(tmp_path):
    """Путь источника строится по каноническому написанию, в каком бы регистре
    ни передали ID: get_source_xml_path('demo') указывает на каталог 'Demo'."""
    pm = _pm(str(tmp_path), 'Demo')
    try:
        upper = pm.get_source_xml_path('Demo', 'main')
        lower = pm.get_source_xml_path('demo', 'main')
        assert upper == lower
        assert upper == pm.projects_dir / 'Demo' / 'sources' / 'main' / 'xml'
    finally:
        pm.close_all()


def test_manifest_cache_one_directory_across_case(tmp_path):
    """Кэш манифеста пишется в один каталог проекта при разном регистре ID."""
    pm = _pm(str(tmp_path), 'Demo')
    try:
        manifest = pm.source_file_manifest('demo', 'main')
        assert 'version' in manifest
        assert pm._source_manifest_cache_path('Demo', 'main').exists()
        assert [p.name for p in pm.projects_dir.iterdir()] == ['Demo']
    finally:
        pm.close_all()


def test_index_error_cache_single_key_across_case(tmp_path):
    """Кэш причины ошибки — один ключ на проект при разном регистре ID."""
    pm = _pm(str(tmp_path), 'Demo')
    try:
        pm._set_index_error('Demo', 'сбой индексации')
        assert pm.index_error('demo') == 'сбой индексации'
        assert list(pm._index_errors.keys()) == ['Demo']
    finally:
        pm.close_all()


def _indexed_pm(tmpdir: str, project_id: str = 'Demo') -> ProjectManager:
    pm = _pm(tmpdir, project_id)
    pm.reindex(project_id)
    return pm


def test_broken_calls_cache_single_key_across_case(tmp_path):
    """Кэш проверки вызовов — один ключ на проект: готовность и результат видны
    в любом регистре ID."""
    pm = _indexed_pm(str(tmp_path), 'Demo')
    try:
        pm.broken_calls('Demo')
        assert list(pm._broken_calls.keys()) == ['Demo']
        assert pm.broken_calls_ready('demo') is True
        assert pm.broken_calls_ready('DEMO') is True
    finally:
        pm.close_all()


def test_base_diff_cache_single_key_across_case(tmp_path):
    """Кэш сравнения с базой — по каноническому ID проекта: один ключ пары."""
    pm = ProjectManager(str(tmp_path))
    try:
        for pid in ('Base', 'Demo'):
            pm.create_project(pid, pid)
            shutil.copytree(FIXTURES / 'xml_ru',
                            pm.projects_dir / pid / 'sources' / 'main' / 'xml')
            pm.add_source(pid, 'main', 'Основная')
            pm.reindex(pid)
        pm.set_base_project('Demo', 'Base')
        pm.get_base_diff('Demo')
        pairs = list(pm._base_diffs.keys())
        assert all(key[0] == 'Demo' for key in pairs)
        assert pm.get_base_diff('demo') is not None
        assert all(key[0] == 'Demo' for key in pm._base_diffs)
    finally:
        pm.close_all()
