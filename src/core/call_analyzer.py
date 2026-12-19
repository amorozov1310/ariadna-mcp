"""
Call Analyzer: builds call trees from indexed procedures and calls.
Supports up/down traversal with depth limiting.

Source-aware: each node tracks its source_id/source_label so calls across
data sources (main config ↔ extensions) are visible in the output.

Обход — по уровням (BFS): каждая процедура раскрывается один раз, на
кратчайшей глубине от корня. Повторное вхождение выводится с пометкой
«повтор» (её вызовы показаны у первого вхождения), вызов процедуры, которая
уже есть выше по той же ветке, — с пометкой «цикл». Раньше обход в глубину
с общим visited раскрывал узел на первом встреченном (а не кратчайшем) пути
и печатал повтор листом без пометки: агент читал это как «больше ничего не
вызывает», а достижимые процедуры терялись.
"""

from dataclasses import dataclass, field
from .db import Database

# Больше одноимённых корней дерево не строит: выводит список кандидатов и
# просит указать module_name. В крупной конфигурации одно имя (ОбработкаПроведения,
# ПриСозданииНаСервере) совпадает тысячи раз — это десятки тысяч строк в
# контекст агента и ни одного полезного дерева.
ROOTS_EXPAND_LIMIT = 20


@dataclass
class CallTreeNode:
    module_name: str = ''
    procedure_name: str = ''
    full_name: str = ''
    line: int = 0
    directive: str = ''
    source_id: str = ''
    source_label: str = ''
    # Whether this edge was found in calls_resolved at all (False = the
    # call couldn't be matched to any indexed procedure — likely platform
    # or external code; shown as a leaf, never expanded further).
    resolved: bool = True
    # exact | name_only | override — from calls_resolved.confidence.
    # Meaningless when resolved=False.
    confidence: str = 'exact'
    children: list['CallTreeNode'] = field(default_factory=list)
    # True only on the tree actually returned by build_call_tree() (root or
    # virtual_root): узлы действительно отброшены из-за max_nodes. Дерево,
    # которое целиком уложилось ровно в лимит, не обрезано.
    truncated: bool = False
    # Уровень узла от корня (корень — 0).
    level: int = 0
    # Повтор: процедура уже есть в дереве (первое вхождение — на уровне
    # repeat_level), здесь она не раскрывается.
    repeat: bool = False
    repeat_level: int = 0
    # Цикл: процедура уже есть выше по этой же ветке (рекурсия).
    cycle: bool = False
    # Только у виртуального корня: одноимённых процедур больше
    # ROOTS_EXPAND_LIMIT (или max_nodes) — children — список кандидатов
    # без раскрытия, candidates_total — сколько совпадений всего.
    candidates_total: int = 0


class CallAnalyzer:
    """Analyzes call relationships between procedures."""

    def __init__(self, db: Database):
        self.db = db

    def build_call_tree(
        self,
        procedure_name: str,
        module_name: str | None = None,
        direction: str = 'down',
        depth: int = 3,
        source_id: str | None = None,
        max_nodes: int = 200,
    ) -> CallTreeNode | None:
        """Строит дерево, удерживая соединение до завершения всех SQL-запросов."""
        with self.db.read_lease():
            return self._build_call_tree(
                procedure_name, module_name, direction, depth, source_id, max_nodes)

    @staticmethod
    def _root_node(row) -> CallTreeNode:
        return CallTreeNode(
            module_name=row['module_name'],
            procedure_name=row['name'],
            full_name=f"{row['module_name']}.{row['name']}",
            directive=row['directive'] or '',
            source_id=row['source_id'] or '',
            source_label=row['source_label'] or row['source_id'] or '',
        )

    def _build_call_tree(
        self,
        procedure_name: str,
        module_name: str | None = None,
        direction: str = 'down',
        depth: int = 3,
        source_id: str | None = None,
        max_nodes: int = 200,
    ) -> CallTreeNode | None:
        """
        Build call tree.
        direction='down': who does this procedure call?
        direction='up': who calls this procedure?
        source_id: optional — restrict root to procedures from one source.
        max_nodes: общий бюджет узлов всего дерева, корни (в том числе
            одноимённые) входят в него. ``truncated`` у возвращённого корня
            ставится, только если что-то действительно отброшено.

        Если совпадений несколько (не больше ROOTS_EXPAND_LIMIT и max_nodes),
        строится общее дерево с виртуальным корнем; если больше — виртуальный
        корень со списком кандидатов без раскрытия (candidates_total).
        """
        # Этап 4/D7: per-thread reader — doesn't contend with a background
        # reindex's writer connection.
        conn = self.db.read_conn()
        max_nodes = max(1, int(max_nodes))
        depth = max(0, int(depth))

        conds = ["p.name_cf = ?"]
        params: list = [procedure_name.strip().casefold()]
        if module_name:
            from .search import resolve_module_ids
            module_ids = resolve_module_ids(conn, module_name, source_id)
            if not module_ids:
                return None
            conds.append(f"m.id IN ({','.join('?' * len(module_ids))})")
            params.extend(module_ids)
        if source_id:
            conds.append("m.source_id = ?")
            params.append(source_id)
        where = ' AND '.join(conds)

        roots_cap = min(ROOTS_EXPAND_LIMIT, max_nodes)
        rows = conn.execute(
            f"""SELECT p.id, p.name, p.directive,
                      m.name as module_name, m.source_id,
                      s.label as source_label
               FROM procedures p
               JOIN modules m ON m.id = p.module_id
               LEFT JOIN sources s ON s.id = m.source_id
               WHERE {where}
               ORDER BY m.source_id, m.name
               LIMIT ?""", params + [roots_cap + 1]).fetchall()

        if not rows:
            return None

        if len(rows) > roots_cap:
            total = conn.execute(
                f"""SELECT COUNT(*) FROM procedures p
                   JOIN modules m ON m.id = p.module_id
                   WHERE {where}""", params).fetchone()[0]
            virtual_root = CallTreeNode(
                full_name=f'{procedure_name} ({total} совпадений)',
                procedure_name=procedure_name,
                candidates_total=total,
            )
            virtual_root.children = [self._root_node(r) for r in rows[:roots_cap]]
            return virtual_root

        roots = [(self._root_node(r), r['id']) for r in rows]
        budget = {'count': len(roots), 'limit': max_nodes}
        truncated = self._bfs(conn, roots, direction, depth, budget)

        if len(roots) == 1:
            root = roots[0][0]
            root.truncated = truncated
            return root

        virtual_root = CallTreeNode(
            full_name=f'{procedure_name} ({len(roots)} совпадений)',
            procedure_name=procedure_name,
            children=[node for node, _ in roots],
            truncated=truncated,
        )
        return virtual_root

    def _bfs(self, conn, roots: list[tuple[CallTreeNode, int]], direction: str,
             depth: int, budget: dict) -> bool:
        """Обход по уровням от всех корней сразу. Возвращает True, если
        бюджет узлов не дал добавить хотя бы одно ребро."""
        # proc_id → уровень первого вхождения (там узел и раскрыт).
        seen: dict[int, int] = {pid: 0 for _, pid in roots}
        frontier = [(node, pid, frozenset((pid,))) for node, pid in roots]
        for level in range(depth):
            next_frontier = []
            for node, pid, ancestors in frontier:
                remaining = budget['limit'] - budget['count']
                if remaining <= 0:
                    # Бюджет исчерпан ровно здесь: обрезано, только если у
                    # узла действительно есть рёбра, которые не показаны.
                    if self._edges(conn, pid, direction, 1):
                        return True
                    continue
                edges = self._edges(conn, pid, direction, remaining + 1)
                dropped = len(edges) > remaining
                for edge in edges[:remaining]:
                    child = self._edge_node(edge)
                    child.level = level + 1
                    node.children.append(child)
                    budget['count'] += 1
                    target = edge['target_id'] if child.resolved else None
                    if target is None:
                        continue
                    if target in ancestors:
                        child.cycle = True
                    elif target in seen:
                        child.repeat = True
                        child.repeat_level = seen[target]
                    else:
                        seen[target] = level + 1
                        next_frontier.append((child, target, ancestors | {target}))
                if dropped:
                    return True
            frontier = next_frontier
        return False

    @staticmethod
    def _edge_node(edge) -> CallTreeNode:
        if edge['target_id'] is not None and edge['t_name'] is not None:
            return CallTreeNode(
                module_name=edge['t_module'],
                procedure_name=edge['t_name'],
                full_name=f"{edge['t_module']}.{edge['t_name']}",
                line=edge['line'] or 0,
                directive=edge['t_directive'] or '',
                source_id=edge['t_source_id'] or '',
                source_label=edge['t_source_label'] or edge['t_source_id'] or '',
                resolved=True,
                confidence=edge['confidence'] or 'exact',
            )
        callee_proc, callee_module = edge['callee_proc'], edge['callee_module']
        full_name = f"{callee_module}.{callee_proc}" if callee_module else callee_proc
        return CallTreeNode(
            procedure_name=callee_proc,
            full_name=full_name,
            line=edge['line'] or 0,
            resolved=False,
            confidence='none',
        )

    def _edges(self, conn, proc_id: int, direction: str, limit: int) -> list:
        return (self._edges_down(conn, proc_id, limit) if direction == 'down'
                else self._edges_up(conn, proc_id, limit))

    @staticmethod
    def _edges_down(conn, proc_id: int, limit: int) -> list:
        """Кого вызывает процедура — через calls_resolved (D4), цель берётся
        в той же выборке (JOIN), без запроса на каждое ребро. Непойманный
        вызов (нет строки calls_resolved) — скорее всего платформа/внешний
        код, выводится листом.

        Повторы одного вызова в разных строках склеиваются, разрешённая
        строка предпочитается неразрешённой; разные записи вызова, ведущие в
        одну процедуру, — тоже одно ребро."""
        rows = conn.execute(
            """SELECT c.callee_proc, c.callee_module, c.line,
                      cr.callee_id AS target_id, cr.confidence,
                      p.name AS t_name, p.directive AS t_directive,
                      m.name AS t_module, m.source_id AS t_source_id,
                      s.label AS t_source_label
               FROM calls c
               LEFT JOIN calls_resolved cr ON cr.call_id = c.id
               LEFT JOIN procedures p ON p.id = cr.callee_id
               LEFT JOIN modules m ON m.id = p.module_id
               LEFT JOIN sources s ON s.id = m.source_id
               WHERE c.caller_id = ? AND (c.callee_kind != 'manager_object' OR cr.call_id IS NOT NULL)
               ORDER BY c.line""",
            (proc_id,)).fetchall()

        def resolved(row):
            return row['target_id'] is not None and row['t_name'] is not None

        best: dict[tuple[str, str], object] = {}
        for row in rows:
            key = (row['callee_proc'], row['callee_module'])
            prev = best.get(key)
            if prev is None or (resolved(row) and not resolved(prev)):
                best[key] = row
        out, targets = [], set()
        for row in best.values():
            if resolved(row):
                if row['target_id'] in targets:
                    continue
                targets.add(row['target_id'])
            out.append(row)
            if len(out) >= limit:
                break
        return out

    @staticmethod
    def _edges_up(conn, proc_id: int, limit: int) -> list:
        """Кто вызывает процедуру — через calls_resolved (D3): по id
        конкретной процедуры, а не по имени. Одна строка на вызывающую
        процедуру (лучшая уверенность, первая строка вызова); выборка
        ограничена остатком бюджета — у популярной процедуры тысячи
        вызывающих."""
        return conn.execute(
            """SELECT p.id AS target_id, p.name AS t_name, p.directive AS t_directive,
                      m.name AS t_module, m.source_id AS t_source_id,
                      s.label AS t_source_label,
                      MIN(cr.confidence) AS confidence,
                      MIN(c.line) AS line,
                      NULL AS callee_proc, NULL AS callee_module
               FROM calls_resolved cr
               JOIN calls c ON c.id = cr.call_id
               JOIN procedures p ON p.id = c.caller_id
               JOIN modules m ON m.id = p.module_id
               LEFT JOIN sources s ON s.id = m.source_id
               WHERE cr.callee_id = ?
               GROUP BY p.id
               ORDER BY m.source_id, m.name, p.name
               LIMIT ?""",
            (proc_id, limit)).fetchall()

    def format_tree_simple(self, node: CallTreeNode | None, max_depth: int | None = None) -> str:
        """Текстовое дерево вызовов.

        Модуль и источник печатаются ТОЛЬКО когда меняются относительно
        родителя. Подавляющее большинство вызовов — локальные, внутри того
        же модуля, и раньше каждая строка начиналась с одинаковых
        «ОбщийМодуль.CommonServerCall.Модуль.» и заканчивалась одинаковым
        «@Основная»: полезное (имя процедуры и форма дерева) тонуло между двумя
        стенами повторов. Переход в другой модуль — наоборот, самое важное
        событие в дереве, и теперь он единственное, что выделяется.

        max_depth — сворачивать уровни глубже (None — не сворачивать: глубину
        и так ограничивает build_call_tree).
        """
        if not node:
            return "Procedure not found."
        if node.candidates_total:
            return self._format_candidates(node)
        lines = []
        self._format_node(node, lines, '', True, 0, max_depth,
                          inherited_module='', inherited_source='')
        if self._has_marks(node):
            lines.append(
                "(повтор — процедура уже есть в дереве, её вызовы показаны у первого "
                "вхождения на указанном уровне; цикл — вызов процедуры, которая уже "
                "выше по этой ветке)")
        if node.truncated:
            lines.append(
                "... (truncated: hit max_nodes — narrow with direction/depth "
                "or raise max_nodes for more)")
        return '\n'.join(lines)

    @staticmethod
    def _has_marks(node: CallTreeNode) -> bool:
        stack = [node]
        while stack:
            n = stack.pop()
            if n.repeat or n.cycle:
                return True
            stack.extend(n.children)
        return False

    @staticmethod
    def _format_candidates(node: CallTreeNode) -> str:
        total = node.candidates_total
        lines = [f"{node.procedure_name}: {total} одноимённых процедур — дерево не "
                 f"строится. Передайте module_name (и при необходимости source_id) "
                 f"одной из них:"]
        for c in node.children:
            c_dir = f' {c.directive}' if c.directive else ''
            src = f'  @{c.source_label}' if c.source_label else ''
            lines.append(f"  {c.full_name}(){c_dir}{src}")
        rest = total - len(node.children)
        if rest > 0:
            lines.append(f"  ... и ещё {rest} — полный список: "
                         f"search_procedures(query=\"{node.procedure_name}\")")
        return '\n'.join(lines)

    @staticmethod
    def _node_label(node: CallTreeNode, inherited_module: str) -> str:
        """Имя узла: короткое, если модуль тот же, что у родителя, и полное
        с модулем — если вызов уходит в другой модуль."""
        name = node.procedure_name or node.full_name
        if node.module_name and node.module_name != inherited_module:
            return f'{node.module_name}.{name}'
        return name

    def _format_node(self, node: CallTreeNode, lines: list, prefix: str,
                      is_root: bool, depth: int, max_depth: int | None,
                      inherited_module: str = '', inherited_source: str = ''):
        if is_root:
            dir_str = f' {node.directive}' if node.directive else ''
            src_str = f'  @{node.source_label}' if node.source_label else ''
            suffix = f'(){dir_str}' if node.module_name else ''
            lines.append(f'{node.full_name}{suffix}{src_str}')
            inherited_module = node.module_name
            inherited_source = node.source_label

        if max_depth is not None and depth >= max_depth and node.children:
            lines.append(f'{prefix}    ... ({len(node.children)} more)')
            return

        for i, child in enumerate(node.children):
            is_last = (i == len(node.children) - 1)
            connector = '└── ' if is_last else '├── '
            new_prefix = prefix + ('    ' if is_last else '│   ')

            label = self._node_label(child, inherited_module)
            c_dir = f' {child.directive}' if child.directive else ''
            c_line = f' [L{child.line}]' if child.line else ''
            # Источник — только при переходе в другой (конфигурация ↔
            # расширение): это действительно значимо, а повтор одного и
            # того же на каждой строке — нет.
            c_src = (f'  @{child.source_label}'
                     if child.source_label and child.source_label != inherited_source else '')
            # Confidence marker (1.3): a call with no calls_resolved row at
            # all is likely platform/external code (~ВозможноПлатформа); a
            # resolved-but-lower-confidence edge (name_only/override) gets
            # a lighter '?' so the agent can see the trust level.
            if not child.resolved:
                c_conf = '  ~ВозможноПлатформа'
            elif child.confidence and child.confidence != 'exact':
                c_conf = '  ?'
            else:
                c_conf = ''
            if child.cycle:
                c_mark = '  (цикл)'
            elif child.repeat:
                c_mark = f'  (повтор, см. уровень {child.repeat_level})'
            else:
                c_mark = ''
            lines.append(f'{prefix}{connector}{label}(){c_dir}{c_line}{c_src}{c_conf}{c_mark}')
            if child.children:
                self._format_node(
                    child, lines, new_prefix, False, depth + 1, max_depth,
                    inherited_module=child.module_name or inherited_module,
                    inherited_source=child.source_label or inherited_source)
