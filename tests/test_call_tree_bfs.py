"""
Дерево вызовов: обход по уровням и честный бюджет узлов.

Синтетический граф прямо в таблицах индекса (procedures/calls/
calls_resolved), без выгрузки: так видно ровно ту форму графа, которая
ломала прежний обход в глубину с общим visited.
"""

import os
import sys
import tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest

from src.core.call_analyzer import CallAnalyzer, ROOTS_EXPAND_LIMIT
from src.core.db import Database


class Graph:
    """Процедуры в одном общем модуле Mod; рёбра caller → callee."""

    def __init__(self, db: Database):
        self.db = db
        self.ids: dict[str, int] = {}
        self.next_call = 1
        conn = db.conn
        conn.execute("INSERT INTO sources (id, label) VALUES ('main', 'Main')")
        conn.execute("INSERT INTO modules (id, source_id, name, module_type) "
                     "VALUES (1, 'main', 'Mod', 'CommonModule')")

    def proc(self, name: str, module_id: int = 1) -> int:
        key = f'{module_id}:{name}'
        if key not in self.ids:
            pid = len(self.ids) + 1
            self.db.conn.execute(
                "INSERT INTO procedures (id, module_id, name, kind, name_cf) "
                "VALUES (?, ?, ?, 'Процедура', ?)", (pid, module_id, name, name.casefold()))
            self.ids[key] = pid
        return self.ids[key]

    def edge(self, caller: str, callee: str, line: int | None = None):
        a, b = self.proc(caller), self.proc(callee)
        cid = self.next_call
        self.next_call += 1
        self.db.conn.execute(
            "INSERT INTO calls (id, caller_id, callee_name, callee_proc, callee_kind, line) "
            "VALUES (?, ?, ?, ?, 'local', ?)", (cid, a, callee, callee, line or cid))
        self.db.conn.execute(
            "INSERT INTO calls_resolved (call_id, callee_id, confidence) VALUES (?, ?, 'exact')",
            (cid, b))

    def commit(self):
        self.db.conn.commit()


@pytest.fixture
def graph():
    with tempfile.TemporaryDirectory() as tmpdir:
        db = Database(os.path.join(tmpdir, 'index.db'))
        db.connect()
        db.init_schema()
        try:
            yield Graph(db)
        finally:
            db.close()


def _tree_text(g: Graph, name: str, **kw) -> tuple:
    g.commit()
    ca = CallAnalyzer(g.db)
    tree = ca.build_call_tree(name, **kw)
    return tree, ca.format_tree_simple(tree)


def _count_nodes(node) -> int:
    return 1 + sum(_count_nodes(c) for c in node.children)


def _diamond(g: Graph):
    # R→A→X→Y→Z и короткий путь R→X: при глубине 3 прежний DFS раскрывал X
    # по длинному пути, терял Z, а под R→X печатал X листом без пометки.
    g.edge('R', 'A', 1)
    g.edge('R', 'X', 2)
    g.edge('A', 'X', 3)
    g.edge('X', 'Y', 4)
    g.edge('Y', 'Z', 5)


def test_diamond_down_expands_at_shortest_depth(graph):
    _diamond(graph)
    tree, text = _tree_text(graph, 'R', direction='down', depth=3)
    assert text == (
        "Mod.R()  @Main\n"
        "├── A() [L1]\n"
        "│   └── X() [L3]  (повтор, см. уровень 1)\n"
        "└── X() [L2]\n"
        "    └── Y() [L4]\n"
        "        └── Z() [L5]\n"
        "(повтор — процедура уже есть в дереве, её вызовы показаны у первого "
        "вхождения на указанном уровне; цикл — вызов процедуры, которая уже "
        "выше по этой ветке)"
    )
    assert tree.truncated is False


def test_diamond_up_shows_every_caller(graph):
    _diamond(graph)
    tree, text = _tree_text(graph, 'Z', direction='up', depth=4)
    assert text.splitlines()[:6] == [
        "Mod.Z()  @Main",
        "└── Y() [L5]",
        "    └── X() [L4]",
        "        ├── A() [L3]",
        "        │   └── R() [L1]  (повтор, см. уровень 3)",
        "        └── R() [L2]",
    ]
    assert tree.truncated is False
    # При глубине 3 все вызывающие тоже на месте, просто без повтора.
    _, text3 = _tree_text(graph, 'Z', direction='up', depth=3)
    assert 'A() [L3]' in text3 and 'R() [L2]' in text3 and 'повтор' not in text3


def test_cycle_is_marked(graph):
    graph.edge('A', 'B', 1)
    graph.edge('B', 'A', 2)
    graph.edge('A', 'A', 3)
    _, text = _tree_text(graph, 'A', direction='down', depth=5)
    assert text.splitlines()[:4] == [
        "Mod.A()  @Main",
        "├── B() [L1]",
        "│   └── A() [L2]  (цикл)",
        "└── A() [L3]  (цикл)",
    ]
    _, up = _tree_text(graph, 'A', direction='up', depth=5)
    assert '(цикл)' in up


def test_wide_vertex_up_respects_budget(graph):
    for i in range(500):
        graph.edge(f'Caller{i:03d}', 'Target', i + 1)
    tree, text = _tree_text(graph, 'Target', direction='up', depth=2, max_nodes=50)
    assert len(tree.children) == 49          # корень + 49 = 50
    assert _count_nodes(tree) == 50
    assert tree.truncated is True
    assert 'truncated' in text


def test_many_same_named_roots_list_candidates(graph):
    conn = graph.db.conn
    for i in range(300):
        conn.execute("INSERT INTO modules (id, source_id, name, module_type) "
                     "VALUES (?, 'main', ?, 'ObjectModule')", (i + 2, f'Doc{i:03d}'))
        graph.proc('ОбработкаПроведения', module_id=i + 2)
    tree, text = _tree_text(graph, 'ОбработкаПроведения', direction='up', max_nodes=200)
    assert tree.candidates_total == 300
    assert len(tree.children) == ROOTS_EXPAND_LIMIT
    lines = text.splitlines()
    assert len(lines) == ROOTS_EXPAND_LIMIT + 2
    assert 'module_name' in lines[0] and '300' in lines[0]
    assert 'и ещё 280' in lines[-1]
    # max_nodes меньше числа совпадений — тоже список кандидатов, не дерево.
    tree, _ = _tree_text(graph, 'ОбработкаПроведения', direction='up', max_nodes=5)
    assert tree.candidates_total == 300 and len(tree.children) == 5


def test_few_same_named_roots_share_budget_and_visited(graph):
    conn = graph.db.conn
    conn.execute("INSERT INTO modules (id, source_id, name, module_type) "
                 "VALUES (2, 'main', 'Mod2', 'CommonModule')")
    graph.proc('Run', module_id=1)
    graph.proc('Run', module_id=2)
    shared = graph.proc('Shared')
    for i, mod in enumerate((1, 2)):
        cid = 100 + i
        conn.execute("INSERT INTO calls (id, caller_id, callee_name, callee_proc, callee_kind, line) "
                     "VALUES (?, ?, 'Shared', 'Shared', 'common', 7)",
                     (cid, graph.ids[f'{mod}:Run']))
        conn.execute("INSERT INTO calls_resolved (call_id, callee_id, confidence) "
                     "VALUES (?, ?, 'exact')", (cid, shared))
    graph.edge('Shared', 'Leaf', 9)
    tree, text = _tree_text(graph, 'Run', direction='down', depth=3)
    assert len(tree.children) == 2
    assert _count_nodes(tree) - 1 == 5       # 2 корня + 2×Shared + Leaf
    assert text.count('Leaf()') == 1 and '(повтор, см. уровень 1)' in text
    # Корни входят в бюджет: при лимите 2 остаются только они.
    tree, _ = _tree_text(graph, 'Run', direction='down', depth=3, max_nodes=2)
    assert [len(c.children) for c in tree.children] == [0, 0] and tree.truncated


def test_depth_8_is_printed_in_full(graph):
    names = [f'P{i}' for i in range(10)]
    for a, b in zip(names, names[1:]):
        graph.edge(a, b)
    tree, text = _tree_text(graph, 'P0', direction='down', depth=8)
    assert 'more)' not in text
    assert 'P8()' in text and 'P9()' not in text
    assert len(text.splitlines()) == 9
    assert tree.truncated is False


def test_limit_exactly_tree_size_is_not_truncated(graph):
    graph.edge('R', 'A')
    graph.edge('R', 'B')
    graph.edge('A', 'C')
    graph.edge('B', 'D')
    tree, text = _tree_text(graph, 'R', direction='down', depth=5, max_nodes=5)
    assert _count_nodes(tree) == 5 and tree.truncated is False and 'truncated' not in text
    tree, text = _tree_text(graph, 'R', direction='down', depth=5, max_nodes=4)
    assert _count_nodes(tree) == 4 and tree.truncated is True and 'truncated' in text


def test_mcp_caps_depth_and_max_nodes(tmp_path):
    from src.core.project_manager import ProjectManager
    from src.mcp_server.tools import execute_tool, CALL_TREE_MAX_DEPTH, CALL_TREE_MAX_NODES

    pm = ProjectManager(data_dir=str(tmp_path))
    pm.create_project('p1', 'p1')
    try:
        g = Graph(pm.get_db('p1'))
        names = [f'P{i}' for i in range(15)]
        for a, b in zip(names, names[1:]):
            g.edge(a, b)
        g.commit()
        text = execute_tool(pm, 'get_call_tree', {
            'project_id': 'p1', 'procedure_name': 'P0', 'depth': 50, 'max_nodes': 100000})
        assert f'P{CALL_TREE_MAX_DEPTH}()' in text
        assert f'P{CALL_TREE_MAX_DEPTH + 1}()' not in text
        assert f'depth ограничена до {CALL_TREE_MAX_DEPTH}' in text
        assert f'max_nodes ограничен до {CALL_TREE_MAX_NODES}' in text
        plain = execute_tool(pm, 'get_call_tree', {
            'project_id': 'p1', 'procedure_name': 'P0', 'depth': 3})
        assert 'ограничен' not in plain
    finally:
        pm.close_all()
