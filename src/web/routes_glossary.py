"""Routes: словарь проекта (src/core/glossary.py) — слова пользователей →
объекты, реквизиты, процедуры. То же, что инструменты MCP add_glossary_term,
list_glossary, remove_glossary_term, но для человека: таблица, правка,
удаление."""

from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from ..core.glossary import split_terms
from .app import get_pm, templates, project_read_lease, registry_writable

router = APIRouter()

_KIND_LABEL = {'object': 'объект', 'attribute': 'реквизит', 'procedure': 'процедура'}


def _project(project_id: str):
    """Канонический проект по ID (R9): ключи ядра и ссылки — от project.id."""
    try:
        return get_pm().get_project(project_id)
    except KeyError:
        raise HTTPException(404, f"Проект «{project_id}» не найден")


def target_link(project_id: str, target: str, kind: str) -> str:
    """Ссылка на то, что называет запись: карточка объекта (у реквизита — его
    объекта) или страница процедуры."""
    if kind == 'procedure' and '.' in target:
        module, name = target.rsplit('.', 1)
        return f"/projects/{project_id}/procedure?module={quote(module)}&name={quote(name)}"
    obj = '.'.join(target.split('.')[:2])
    tab = '?tab=attributes' if kind == 'attribute' else ''
    return f"/projects/{project_id}/object/{quote(obj)}{tab}"


@router.get("/projects/{project_id}/glossary", response_class=HTMLResponse)
def glossary_page(request: Request, project_id: str, error: str = '', saved: str = '',
                  target: str = ''):
    project = _project(project_id)
    # R9: ссылки записей словаря — с каноническим ID.
    project_id = project.id
    entries = get_pm().get_glossary(project_id).entries()
    return templates.TemplateResponse(name="glossary.html", request=request, context={
        "project": project,
        "entries": entries,
        "links": {e.id: target_link(project_id, e.target, e.target_kind) for e in entries},
        "kind_label": _KIND_LABEL,
        "error": error,
        "saved": saved,
        "target": target,
    })


@router.post("/api/projects/{project_id}/glossary",
             dependencies=[Depends(registry_writable), Depends(project_read_lease)])
async def glossary_save(
    project_id: str,
    target: str = Form(...),
    terms: str = Form(...),
    note: str = Form(''),
    entry_id: str = Form(''),
):
    """Новая запись или правка существующей (entry_id): термины и
    примечание заменяются, а не дописываются, как у агента."""
    project_id = _project(project_id).id
    pm = get_pm()
    # R1/R3/R6: пропавший, нечитаемый или занятый реестр — тот же 409,
    # что у остальных маршрутов записи. Проверки только registry_readonly
    # не хватало: термин сохранялся, пока каталог ещё числился за процессом.
    blocked = pm.registry_write_blocked_reason()
    if blocked:
        raise HTTPException(409, blocked)

    def save():
        resolved = pm.get_search(project_id).resolve_glossary_target(target)
        if resolved is None:
            return None, f"«{target.strip()}» нет в индексе проекта — укажите полное имя объекта, реквизита или процедуры"
        if not split_terms(terms):
            return None, "Нужен хотя бы один термин"
        glossary = pm.get_glossary(project_id)
        old = glossary.get(entry_id) if entry_id else None
        if old is not None and old.target.casefold() != resolved[0].casefold():
            glossary.remove(old.id)
        entry = glossary.save(resolved[0], resolved[1], split_terms(terms), note=note.strip(),
                              author='Web UI', merge=False)
        return entry, ''

    entry, error = await run_in_threadpool(save)
    if error:
        return RedirectResponse(f"/projects/{project_id}/glossary?error={quote(error)}", status_code=303)
    return RedirectResponse(f"/projects/{project_id}/glossary?saved={quote(entry.target)}", status_code=303)


@router.post("/api/projects/{project_id}/glossary/{entry_id}/delete",
             dependencies=[Depends(registry_writable)])
def glossary_delete(project_id: str, entry_id: str):
    project_id = _project(project_id).id
    pm = get_pm()
    blocked = pm.registry_write_blocked_reason()
    if blocked:
        raise HTTPException(409, blocked)
    pm.get_glossary(project_id).remove(entry_id)
    return RedirectResponse(f"/projects/{project_id}/glossary", status_code=303)


@router.get("/api/projects/{project_id}/glossary/suggest",
            dependencies=[Depends(project_read_lease)])
def glossary_suggest(project_id: str, q: str = ''):
    """Подсказка поля «Объект конфигурации»: объекты, реквизиты и процедуры
    по началу имени — полные имена, как их принимает словарь."""
    project_id = _project(project_id).id
    q = q.strip()
    if len(q) < 2:
        return []
    search = get_pm().get_search(project_id)
    out: list[dict] = []
    for r in search.search_metadata(q, limit=8):
        out.append({'value': r['full_name'], 'label': r.get('synonym') or 'объект'})
    for r in search.search_attributes(q, limit=5):
        out.append({'value': f"{r['object_full_name']}.{r['name']}", 'label': 'реквизит'})
    for r in search.search_procedures(q, limit=5):
        out.append({'value': f"{r['module_name']}.{r['name']}", 'label': 'процедура'})
    seen, uniq = set(), []
    for item in out:
        if item['value'].casefold() not in seen:
            seen.add(item['value'].casefold())
            uniq.append(item)
    return uniq
