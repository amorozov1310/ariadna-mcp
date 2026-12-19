"""Routes: metadata search, procedure search, code search, object detail, calltree.

Source-aware: every search accepts `source_id` to filter by a specific
data source (main config vs extension), and every result carries its
`source_id` / `source_label` so the UI can show where each match came from.
"""

from fastapi import APIRouter, Depends, Request, HTTPException
from fastapi.responses import HTMLResponse

from ..core.project_manager import PROJECT_GONE
from .app import templates, get_pm, project_read_lease

router = APIRouter()


PAGE = 50                               # строк результата за раз; «Показать ещё» — +PAGE


@router.get("/projects/{project_id}/search", response_class=HTMLResponse,
            dependencies=[Depends(project_read_lease)])
def search_page(request: Request, project_id: str, q: str = '', kind: str = '',
                mode: str = 'metadata', module_filter: str = '', export_only: str = '',
                source_id: str = '', n: int = PAGE):
    """Поиск: объекты, процедуры, текст кода. Без запроса, но с видом объекта
    (ссылка с «Обзора») — список объектов этого вида. n — сколько строк
    показать («Показать ещё» увеличивает его); одна лишняя строка из движка
    говорит, что есть продолжение, без дорогого подсчёта общего числа."""
    pm = get_pm()
    try:
        project = pm.get_project(project_id)
    except KeyError:
        raise HTTPException(404)

    engine = pm.get_search(project_id)
    sources = engine.list_sources()
    mode = mode if mode in ('metadata', 'procedures', 'code') else 'metadata'
    n = max(PAGE, min(int(n or PAGE), 2000))

    # Виды объектов — из индекса проекта, по убыванию количества.
    kinds: dict[str, int] = {}
    try:
        kinds = pm.get_db(project_id).get_kind_counts()
    except PROJECT_GONE:
        raise          # проект удалён во время запроса — 404 (app.py)
    except Exception:
        kinds = {}

    results: list = []
    src = source_id or None
    listing = mode == 'metadata' and not q and bool(kind)
    if q or listing:
        if mode == 'procedures':
            results = engine.search_procedures(
                q, module_filter=module_filter or None,
                export_only=bool(export_only), source_id=src, limit=n + 1)
        elif mode == 'code':
            results = engine.search_code(q, source_id=src, limit=n + 1)
        elif listing:
            results = engine.list_objects(kind=kind, source_id=src, limit=n + 1)
        else:
            results = engine.search_metadata(q, kind=kind or None, source_id=src, limit=n + 1)
    has_more = len(results) > n
    results = results[:n]

    labels = {s_['id']: s_ for s_ in sources}
    return templates.TemplateResponse(name="search.html", request=request, context={
        "project": project,
        "query": q,
        "kind": kind,
        "mode": mode,
        "module_filter": module_filter,
        "export_only": export_only,
        "source_id": source_id,
        "sources": sources,
        "source_info": labels,
        "kinds": kinds,
        "results": results,
        "listing": listing,
        "shown": n,
        "has_more": has_more,
        "page": PAGE,
    })


PROCEDURE_LINES = 400                   # строк кода сразу; дальше — «Показать полностью»


@router.get("/projects/{project_id}/procedure", response_class=HTMLResponse,
            dependencies=[Depends(project_read_lease)])
def procedure_page(request: Request, project_id: str, module: str, name: str = '',
                   source_id: str = '', line: int = 0, tab: str = 'code', full: str = ''):
    """Страница процедуры: объявление, код с номерами строк, кто вызывает и что
    вызывает. Адрес — модуль + имя (+ часть проекта: имя модуля бывает и в
    конфигурации, и в расширении). Из поиска по тексту кода приходит модуль и
    строка без имени — процедура находится по строке, строка подсвечивается.
    Данные — те же функции ядра, что у get_procedure_context / get_procedure_code."""
    pm = get_pm()
    try:
        project = pm.get_project(project_id)
    except KeyError:
        raise HTTPException(404)
    engine = pm.get_search(project_id)
    src = source_id or None

    error, excerpt = '', []
    if not name and line:
        outline = engine.get_module_outline(module, source_id=src)
        found = next((p_ for p_ in (outline or {}).get('procedures', [])
                      if p_['start_line'] <= line <= p_['end_line']), None)
        if found:
            name = found['name']
        elif outline:
            # Строка вне процедур (комментарий над процедурой, раздел
            # переменных, основная программа) — кусок модуля вокруг неё.
            content = engine.db.read_module_text(outline['module']['id'])
            if content is not None:
                lines = content.split('\n')
                first = max(1, line - 10)
                excerpt = [(first + i, t) for i, t in enumerate(lines[first - 1:line + 10])]
            error = f"Строка {line} — вне процедур модуля."
        else:
            error = f"Модуль «{module}» не найден."
    ctx = engine.get_procedure_context(module, name, source_id=src) if name and not error else None
    if isinstance(ctx, str):
        error, ctx = f"Процедура «{name}» в модуле «{module}» не найдена.", None
    elif ctx is None and not error:
        error = 'Не указана процедура.'

    code_lines, truncated, file_note = [], False, ''
    if ctx:
        proc, mod = ctx['procedure'], ctx['module']
        content = engine.db.read_module_text(mod['id'])
        if content is None:
            file_note = 'Текст модуля отсутствует в индексе. Обновите индекс проекта.'
        else:
            all_lines = content.split('\n')[proc['start_line'] - 1:proc['end_line']]
            truncated = len(all_lines) > PROCEDURE_LINES and not full
            shown = all_lines[:PROCEDURE_LINES] if truncated else all_lines
            code_lines = [(proc['start_line'] + i, text) for i, text in enumerate(shown)]

    sources = engine.list_sources()
    return templates.TemplateResponse(name="procedure.html", request=request, context={
        "project": project,
        "ctx": ctx,
        "error": error,
        "module": module,
        "name": name,
        "source_id": source_id,
        "line": line,
        "tab": tab if tab in ('code', 'callers', 'callees') else 'code',
        "code_lines": code_lines,
        "excerpt": excerpt,
        "truncated": truncated,
        "file_note": file_note,
        "source_info": {s_['id']: s_ for s_ in sources},
        "many_parts": len(sources) > 1,
    })


@router.get("/projects/{project_id}/object/{full_name:path}", response_class=HTMLResponse,
            dependencies=[Depends(project_read_lease)])
def object_detail(request: Request, project_id: str, full_name: str, source_id: str = '',
                  tab: str = ''):
    pm = get_pm()
    try:
        project = pm.get_project(project_id)
    except KeyError:
        raise HTTPException(404)

    from ..core.register_info import RECORDS, VALUE_TYPE, query_hints
    from ..core.standard_attributes import standard_attributes_line
    engine = pm.get_search(project_id)
    details = engine.get_object_details(full_name, source_id=source_id or None)
    if not details:
        raise HTTPException(404, f"Объект «{full_name}» не найден")

    obj = details['object']
    props = details.get('properties') or {}
    # Реквизиты шапки: реквизиты табличных частей («ТЧ.Имя.Реквизит») — только
    # во вкладке «Табличные части», без повторов.
    attributes = [a for a in details['attributes'] if not a['name'].startswith('ТЧ.')]
    resources = [a['name'] for a in attributes if a['kind'] == 'Ресурс']

    # Модули объекта (модуль объекта, менеджера, форм) с их процедурами.
    conn = pm.get_db(project_id).read_conn()
    modules = []
    for m in conn.execute(
            """SELECT id, name FROM modules WHERE object_id = ? ORDER BY name""", (obj['id'],)):
        procs = [dict(r) for r in conn.execute(
            """SELECT name, kind, is_export, directive, start_line, end_line
               FROM procedures WHERE module_id = ? ORDER BY start_line""", (m['id'],))]
        modules.append({'name': m['name'], 'procedures': procs})

    # find_references ищет подстроку имени в типе; «где используется» — только
    # ссылка именно на этот объект (СправочникСсылка.X, не ...XПоставщиков и не
    # ДокументСсылка.X).
    from .app import _REF_KINDS, _split_types

    def refers_here(type_desc: str) -> bool:
        for part in _split_types(type_desc or ''):
            head, _, tail = part.partition('.')
            if _REF_KINDS.get(head) == obj['kind'] and tail.casefold() == obj['name'].casefold():
                return True
        return False

    refs = [r for r in engine.find_references(obj['name'], limit=1000)
            if refers_here(r.get('type_desc'))]

    tabs = []
    if attributes: tabs.append(('attributes', 'Реквизиты', len(attributes)))
    if details['tabular_sections']: tabs.append(('tables', 'Табличные части', len(details['tabular_sections'])))
    if details['enum_values']: tabs.append(('values', 'Значения', len(details['enum_values'])))
    if details.get('subsystem_content') or details.get('child_subsystems'):
        tabs.append(('content', 'Состав', len(details.get('subsystem_content') or [])))
    if details['forms']: tabs.append(('forms', 'Формы', len(details['forms'])))
    if modules: tabs.append(('modules', 'Модули и процедуры', sum(len(m['procedures']) for m in modules)))
    # «Где используется» — ссылки на объект в типах реквизитов: только у видов,
    # которые бывают типом (у общего модуля или регистра вкладка «· 0» вводила в заблуждение).
    if obj['kind'] in set(_REF_KINDS.values()):
        tabs.append(('refs', 'Где используется', len(refs)))
    active = tab if tab in {t[0] for t in tabs} else tabs[0][0]

    return templates.TemplateResponse(name="object_detail.html", request=request, context={
        "project": project,
        "details": details,
        "current_source_id": details.get('source_id', ''),
        "attributes": attributes,
        "modules": modules,
        "refs": refs[:200],
        "refs_more": len(refs) > 200,
        "tabs": tabs,
        "tab": active,
        "value_type": (props.get(VALUE_TYPE) or [''])[0],
        "hints": query_hints(obj['full_name'], obj.get('kind', ''), props, resources),
        "records": props.get(RECORDS) or [],
        "standard": standard_attributes_line(obj.get('kind', ''), props),
        "many_parts": len(engine.list_sources()) > 1,
    })


def _procedure_matches(pm, project_id: str, procedure: str, module: str = '',
                       source_id: str = '') -> list[dict]:
    """Процедуры с таким именем (с учётом модуля и части проекта, если заданы)
    — чтобы при одноимённых процедурах в разных модулях предложить выбор,
    а не строить все деревья подряд."""
    from ..core.search import resolve_module_ids
    conn = pm.get_db(project_id).read_conn()
    conds, params = ["p.name_cf = ?"], [procedure.strip().casefold()]
    if module:
        ids = resolve_module_ids(conn, module, source_id or None)
        if not ids:
            return []
        conds.append(f"m.id IN ({','.join('?' * len(ids))})")
        params.extend(ids)
    if source_id:
        conds.append("m.source_id = ?")
        params.append(source_id)
    return [dict(r) for r in conn.execute(
        f"""SELECT p.name, m.name AS module_name, m.source_id, s.label AS source_label,
                   s.source_type, p.start_line
            FROM procedures p JOIN modules m ON m.id = p.module_id
            LEFT JOIN sources s ON s.id = m.source_id
            WHERE {' AND '.join(conds)} ORDER BY m.source_id, m.name""", params)]


def _calls_context(request: Request, project_id: str, view: str, procedure: str, module: str,
                   direction: str, depth, source_id: str, obj: str = '') -> tuple:
    """Общее для «Вызовов» в обоих видах: форма, выбор при одноимённых
    процедурах, ошибка «не найдена»."""
    pm = get_pm()
    try:
        project = pm.get_project(project_id)
    except KeyError:
        raise HTTPException(404)
    engine = pm.get_search(project_id)
    try:
        depth_int = max(1, min(int(depth or 3), 10))
    except (ValueError, TypeError):
        depth_int = 3
    direction = 'up' if direction == 'up' else 'down'
    matches, error = [], ''
    if procedure:
        matches = _procedure_matches(pm, project_id, procedure, module, source_id)
        if not matches:
            error = f"Процедура «{procedure}» не найдена" + (f" в модуле «{module}»" if module else '') + '.'
        elif len(matches) == 1 and not module:
            module = matches[0]['module_name']        # однозначно — модуль известен
    ctx = {
        "project": project,
        "view": view,
        "procedure": procedure,
        "module": module,
        "direction": direction,
        "depth": depth_int,
        "source_id": source_id,
        "sources": engine.list_sources(),
        "choices": matches if len(matches) > 1 else [],
        "error": error,
        "object": obj,
    }
    return pm, ctx


@router.get("/projects/{project_id}/calltree", response_class=HTMLResponse,
            dependencies=[Depends(project_read_lease)])
def calltree_page(
    request: Request, project_id: str,
    procedure: str = '', module: str = '', direction: str = 'down', depth: int = 3,
    source_id: str = '',
):
    """«Вызовы», вид «Дерево»: вложенный список, каждый узел — ссылка на
    страницу процедуры (работает и без JS)."""
    pm, ctx = _calls_context(request, project_id, 'tree', procedure, module, direction,
                             depth, source_id)
    tree_node = None
    if procedure and not ctx['error'] and not ctx['choices']:
        from ..core.call_analyzer import CallAnalyzer
        tree_node = CallAnalyzer(pm.get_db(project_id)).build_call_tree(
            procedure, module_name=ctx['module'] or None, direction=ctx['direction'],
            depth=ctx['depth'], source_id=source_id or None)
        if tree_node is None:
            ctx['error'] = f"Процедура «{procedure}» не найдена."
    ctx['tree_node'] = tree_node
    return templates.TemplateResponse(name="calltree.html", request=request, context=ctx)


@router.get("/projects/{project_id}/graph", response_class=HTMLResponse,
            dependencies=[Depends(project_read_lease)])
def graph_page(
    request: Request, project_id: str,
    procedure: str = '', module: str = '', direction: str = 'down', depth: int = 3,
    source_id: str = '', object: str = '',
):
    """«Вызовы», вид «Схема» (vis-network). С object= — схема ссылок на объект
    конфигурации (из «Где используется» карточки объекта)."""
    _, ctx = _calls_context(request, project_id, 'graph', procedure, module, direction,
                            depth, source_id, obj=object)
    return templates.TemplateResponse(name="graph.html", request=request, context=ctx)


@router.get("/api/projects/{project_id}/procedures/suggest",
            dependencies=[Depends(project_read_lease)])
def suggest_procedures(project_id: str, q: str = ''):
    """Подсказка имени процедуры в форме «Вызовов»: имя, модуль, часть проекта."""
    pm = get_pm()
    try:
        pm.get_project(project_id)
    except KeyError:
        raise HTTPException(404)
    if len(q.strip()) < 2:
        return []
    rows = pm.get_search(project_id).search_procedures(q.strip(), limit=15)
    return [{'name': r['name'], 'module': r['module_name'], 'source_id': r.get('source_id') or ''}
            for r in rows]


@router.get("/api/projects/{project_id}/graph/calltree",
            dependencies=[Depends(project_read_lease)])
def api_calltree_graph(
    project_id: str,
    procedure: str = '', module: str = '', direction: str = 'down', depth: int = 3,
    source_id: str = '',
):
    """Return call tree as vis.js-compatible {nodes, edges} JSON."""
    from fastapi.responses import JSONResponse
    from ..core.call_analyzer import CallAnalyzer

    pm = get_pm()
    try:
        pm.get_project(project_id)
    except KeyError:
        raise HTTPException(404)

    if not procedure:
        return JSONResponse({'nodes': [], 'edges': [], 'error': 'procedure required'})

    db = pm.get_db(project_id)
    ca = CallAnalyzer(db)
    try:
        depth_int = max(1, min(int(depth or 3), 10))
    except (ValueError, TypeError):
        depth_int = 3

    root = ca.build_call_tree(
        procedure,
        module_name=module or None,
        direction=direction or 'down',
        depth=depth_int,
        source_id=source_id or None,
    )
    if root is None:
        return JSONResponse({
            'nodes': [], 'edges': [],
            'error': f"Процедура '{procedure}' не найдена"
        })

    nodes: list[dict] = []
    edges: list[dict] = []
    seen: set[str] = set()
    next_id = [0]

    # Colour palette per source_id (stable across requests via simple hash)
    def _color_for_source(sid: str) -> str:
        palette = ['#3b82f6', '#10b981', '#f59e0b', '#ec4899', '#8b5cf6',
                   '#06b6d4', '#ef4444', '#84cc16', '#6366f1', '#f97316']
        if not sid:
            return '#94a3b8'
        return palette[hash(sid) % len(palette)]

    def _walk(node, parent_id: int | None, level: int):
        # Build a stable node key
        key = f"{node.full_name}|{node.source_id}"
        if key in seen:
            # Already drawn — just add an edge from parent
            existing_id = next((n['id'] for n in nodes if n.get('_key') == key), None)
            if existing_id is not None and parent_id is not None:
                if direction == 'up':
                    edges.append({'from': existing_id, 'to': parent_id, 'arrows': 'to'})
                else:
                    edges.append({'from': parent_id, 'to': existing_id, 'arrows': 'to'})
            return
        seen.add(key)
        nid = next_id[0]
        next_id[0] += 1

        label = node.procedure_name or node.full_name
        title_parts = [f"{node.full_name}"]
        if node.directive:
            title_parts.append(f"Директива: {node.directive}")
        if node.source_label:
            title_parts.append(f"Источник: {node.source_label}")
        if node.line:
            title_parts.append(f"Строка: {node.line}")

        nodes.append({
            'id': nid,
            '_key': key,
            'label': label,
            'title': '\n'.join(title_parts),   # tooltip
            'group': node.source_id or 'unknown',
            'color': _color_for_source(node.source_id),
            'level': level,
            'source_label': node.source_label,
            'module': node.module_name,
        })

        if parent_id is not None:
            if direction == 'up':
                # up-mode: child is a CALLER of parent, so edge points from child -> parent
                edges.append({'from': nid, 'to': parent_id, 'arrows': 'to'})
            else:
                # down-mode: parent calls child
                edges.append({'from': parent_id, 'to': nid, 'arrows': 'to'})

        for ch in node.children:
            _walk(ch, nid, level + 1)

    _walk(root, None, 0)

    # Strip internal _key before sending
    for n in nodes:
        n.pop('_key', None)

    # Build legend: unique sources present
    legend = {}
    for n in nodes:
        sid = n.get('group')
        if sid and sid not in legend:
            legend[sid] = {
                'source_id': sid,
                'source_label': n.get('source_label') or sid,
                'color': n.get('color'),
            }

    return JSONResponse({
        'nodes': nodes,
        'edges': edges,
        'root_procedure': procedure,
        'direction': direction,
        'depth': depth_int,
        'total_nodes': len(nodes),
        'total_edges': len(edges),
        'legend': list(legend.values()),
    })


# Схема ссылок на объект: строк на один запрос «кто ссылается» и запросов на
# всю схему (каждый — просмотр attributes).
REF_GRAPH_ROWS = 100
REF_GRAPH_MAX_QUERIES = 60


@router.get("/api/projects/{project_id}/graph/references",
            dependencies=[Depends(project_read_lease)])
def api_references_graph(
    project_id: str,
    object_name: str = '',
    depth: int = 1,
    source_id: str = '',
):
    """Return object-reference graph: for a given object, which objects reference it
    (via attribute types like СправочникСсылка.X) and which objects it references."""
    from fastapi.responses import JSONResponse

    pm = get_pm()
    try:
        pm.get_project(project_id)
    except KeyError:
        raise HTTPException(404)

    if not object_name:
        return JSONResponse({'nodes': [], 'edges': [], 'error': 'object_name required'})

    engine = pm.get_search(project_id)
    db = pm.get_db(project_id)
    conn = db.read_conn()  # read-only (Этап 4/D7)

    try:
        depth_int = max(1, min(int(depth or 1), 3))
    except (ValueError, TypeError):
        depth_int = 1

    nodes: list[dict] = []
    edges: list[dict] = []
    seen: set[str] = set()
    id_by_key: dict[str, int] = {}
    next_id = [0]

    palette = ['#3b82f6', '#10b981', '#f59e0b', '#ec4899', '#8b5cf6',
               '#06b6d4', '#ef4444', '#84cc16', '#6366f1', '#f97316']

    def _color(sid: str) -> str:
        return palette[hash(sid or '') % len(palette)] if sid else '#94a3b8'

    def _add_node(full_name: str, kind: str, src_id: str, src_label: str,
                   is_root: bool = False) -> int:
        key = f"{full_name}|{src_id}"
        if key in id_by_key:
            return id_by_key[key]
        nid = next_id[0]
        next_id[0] += 1
        id_by_key[key] = nid
        nodes.append({
            'id': nid,
            'label': full_name.split('.')[-1] if '.' in full_name else full_name,
            'title': f"{full_name}\nТип: {kind}\nИсточник: {src_label}",
            'group': src_id or 'unknown',
            'color': _color(src_id),
            'shape': 'diamond' if is_root else ('box' if kind in ('Справочник', 'Документ') else 'dot'),
            'size': 30 if is_root else 18,
            'full_name': full_name,
            'kind': kind,
            'source_label': src_label,
            'source_id': src_id,
        })
        return nid

    # Root: find the object itself (prefer exact match in all sources)
    root_conds = ["(m.full_name = ? OR m.name = ?)"]
    root_params: list = [object_name, object_name]
    if source_id:
        root_conds.append("m.source_id = ?")
        root_params.append(source_id)
    root_rows = conn.execute(
        f"""SELECT m.full_name, m.kind, m.source_id, s.label as source_label
            FROM metadata_objects m LEFT JOIN sources s ON s.id = m.source_id
            WHERE {' AND '.join(root_conds)}""",
        root_params).fetchall()

    if not root_rows:
        return JSONResponse({
            'nodes': [], 'edges': [],
            'error': f"Объект '{object_name}' не найден"
        })

    root_ids = []
    for r in root_rows:
        rid = _add_node(r['full_name'], r['kind'], r['source_id'] or '',
                        r['source_label'] or r['source_id'] or '', is_root=True)
        root_ids.append((rid, r['full_name'], r['source_id']))

    def _inbound(full_name: str) -> list:
        """Кто ссылается на объект типом реквизита. Тот же casefold, что в
        MCP find_references (a.type_desc LIKE без casefold — регистрозависим
        для кириллицы), и только точное имя типа: «Номенклатура» не цепляет
        «НоменклатураПоставщиков»."""
        short_name = full_name.split('.')[-1]
        ref_conds = ["casefold(a.type_desc) LIKE '%' || casefold(?) || '%'"]
        ref_params: list = [short_name]
        if source_id:
            ref_conds.append("m.source_id = ?")
            ref_params.append(source_id)
        rows = conn.execute(
            f"""SELECT DISTINCT m.full_name, m.kind, m.source_id, s.label as source_label,
                       a.name as attr_name, a.type_desc
                FROM attributes a JOIN metadata_objects m ON m.id = a.object_id
                LEFT JOIN sources s ON s.id = m.source_id
                WHERE {' AND '.join(ref_conds)}
                ORDER BY CASE WHEN casefold(a.type_desc) LIKE '%.' || casefold(?)
                               OR casefold(a.type_desc) LIKE '%.' || casefold(?) || ',%'
                          THEN 0 ELSE 1 END, m.full_name, a.name
                LIMIT ?""",
            ref_params + [short_name, short_name, REF_GRAPH_ROWS]).fetchall()
        short_cf = short_name.casefold()
        return [r for r in rows
                if any(part.strip().split('.')[-1].casefold() == short_cf
                       for part in (r['type_desc'] or '').split(','))]

    # Обход по уровням: каждый объект обходится один раз (раньше рекурсия без
    # visited повторяла обход на каждом пути — до 1 + 100 + 10 000 полных
    # просмотров attributes на глубине 3), а общее число запросов ограничено.
    truncated = False
    queries = 0
    walked = {(rname, rsrc or '') for _rid, rname, rsrc in root_ids}
    frontier = list(root_ids)
    for _level in range(depth_int):
        next_frontier = []
        for node_id, full_name, src in frontier:
            if queries >= REF_GRAPH_MAX_QUERIES:
                truncated = True
                break
            queries += 1
            for r in _inbound(full_name):
                if r['full_name'] == full_name:
                    continue   # skip self-refs for clarity
                nid = _add_node(r['full_name'], r['kind'], r['source_id'] or '',
                                r['source_label'] or r['source_id'] or '')
                edges.append({
                    'from': nid, 'to': node_id,
                    'arrows': 'to',
                    'label': r['attr_name'],
                    'font': {'size': 9, 'color': '#64748b'},
                })
                key = (r['full_name'], r['source_id'] or '')
                if key not in walked:
                    walked.add(key)
                    next_frontier.append((nid, r['full_name'], r['source_id']))
        if truncated:
            break
        frontier = next_frontier

    legend = {}
    for n in nodes:
        sid = n.get('group')
        if sid and sid not in legend:
            legend[sid] = {
                'source_id': sid,
                'source_label': n.get('source_label') or sid,
                'color': n.get('color'),
            }

    return JSONResponse({
        'nodes': nodes,
        'edges': edges,
        'root_object': object_name,
        'depth': depth_int,
        'total_nodes': len(nodes),
        'total_edges': len(edges),
        'truncated': truncated,
        'legend': list(legend.values()),
    })
