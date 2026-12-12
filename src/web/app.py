"""
Web UI: FastAPI + Jinja2 for managing 1C projects.
Routes split into routes_projects, routes_search, routes_playground.
"""

import logging
import os
import re
import traceback
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from jinja2 import pass_context
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from ..core.db import IndexRemovedError
from ..core.manifest import project_manifest as build_manifest, project_readiness, readiness
from ..core.project_manager import (ProjectManager, ProjectNotFoundError,
                                    REGISTRY_WRITE_BLOCKED_TEXT)
from ..security import LOCAL_BIND_NOTICE, NetworkLicenseMiddleware, web_allowed_hosts

logger = logging.getLogger('ariadna')

WEB_DIR = Path(__file__).parent
TEMPLATES_DIR = WEB_DIR / 'templates'
STATIC_DIR = WEB_DIR / 'static'

app = FastAPI(title="Ариадна")
# Защита от DNS rebinding: чужой Host (страница в браузере, резолвящая свой
# домен на 127.0.0.1) получает 400. Список общий с MCP, расширяется через
# MCP_ALLOWED_HOSTS (src/security.py). Healthcheck ходит на localhost — он в списке.
app.add_middleware(TrustedHostMiddleware, allowed_hosts=web_allowed_hosts())

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

# ProjectManager процесса. src/main.py задаёт общий для Web UI и MCP через
# set_pm() до запуска сервера. Без него (режим разработки
# `uvicorn src.web.app:app --reload`, Web UI один в процессе) get_pm создаёт
# свой из DATA_DIR/INDEX_DIR.
_pm: ProjectManager | None = None
_token_store = None


def set_pm(pm: ProjectManager) -> None:
    global _pm, _token_store
    _pm = pm
    _token_store = getattr(pm, 'token_store', None)


def set_token_store(store) -> None:
    """Задать общее для процесса хранилище токенов, также используемое MCP."""
    global _token_store
    _token_store = store


def get_pm() -> ProjectManager:
    global _pm
    if _pm is None:
        data_dir = os.environ.get('DATA_DIR', '/data')
        _pm = ProjectManager(data_dir, os.environ.get('INDEX_DIR') or None)
        _pm.shared_platform_help = os.environ.get('PLATFORM_HELP_SHARED', '1').strip() != '0'
    return _pm


def project_read_lease(project_id: str):
    """Закрепить Database в пуле на HTTP-запрос, не занимая reader-поток."""
    # FastAPI может запускать вход и выход синхронной зависимости в разных
    # потоках. Читательскую аренду получают непосредственно SQL-операции.
    with get_pm().project_pin(project_id):
        yield


def registry_writable() -> None:
    """R6: единый отказ записи (409, REGISTRY_WRITE_BLOCKED_TEXT) — первой
    зависимостью всех маршрутов записи Web UI, до разрешения проекта, до
    открытия БД и до создания каталогов и файлов.

    Холодный повреждённый реестр (перезапуск при уже битом projects.json,
    валидного снимка в памяти нет) отвечает тем же кодом и текстом, что
    тёплый и что MCP-инструменты записи, — а не 404 «проект не найден».
    Идущая следом project_read_lease при этом не открывает index.db
    отклонённого запроса (иначе оставался бы пустой файл индекса)."""
    blocked = get_pm().registry_write_blocked_reason()
    if blocked:
        raise HTTPException(409, blocked)


# ============================================
# Template globals (Этап U0)
# ============================================

def request_user(request: Request):
    """Пользователь запроса (кладёт auth_middleware) или None — авторизация
    выключена."""
    return getattr(request.state, 'user', None) if request is not None else None


def visible_projects(request: Request, projects) -> list:
    """Проекты (объекты с `.id`), которые видит токен запроса: токен без
    привязки к проектам и выключенная авторизация видят все."""
    user = request_user(request)
    return list(projects) if user is None else user.visible_projects(projects)


def project_visible(request: Request, project_id: str) -> bool:
    user = request_user(request)
    return user is None or user.can_see(project_id)


def _all_projects(context=None) -> list[dict]:
    """Backs the project switcher in the shared shell (U8) — every page has
    it, so it's a template global rather than something each route has to
    remember to put in its context. Только проекты, видимые токену запроса."""
    try:
        request = context.get('request') if context is not None else None
        return [{'id': p.id, 'name': p.name, 'status': p.status}
                for p in visible_projects(request, get_pm().list_projects())]
    except Exception:
        logger.exception("Could not list projects for the header switcher")
        return []


def _registry_readonly_reason() -> str:
    """R1: каталог данных занят другим процессом — баннер «только чтение»
    на каждой странице и скрытие действий записи."""
    pm = get_pm()
    if getattr(pm, 'registry_readonly', False):
        return getattr(pm, 'registry_readonly_reason', '') or 'запись недоступна'
    return ''


def _registry_quarantine() -> dict:
    """R4: повреждённый projects.json — баннер на каждой странице: путь
    карантинной копии и объяснение, что записи отключены. Пустой словарь —
    реестр в порядке, баннера нет."""
    try:
        return get_pm().registry_quarantine_info() or {}
    except Exception:
        logger.exception("Не удалось проверить состояние реестра для баннера")
        return {}


def _fmt_int(value) -> str:
    """534157 → '534 157' (U10). Non-numbers pass through untouched."""
    try:
        return f'{int(value):,}'.replace(',', ' ')
    except (TypeError, ValueError):
        return '' if value is None else str(value)


def _asset_version() -> str:
    """Метка версии для ?v= у статики: стилей, спрайта иконок и favicon.

    Без неё браузер, у которого закэширована прошлая таблица стилей,
    показывает страницу с чужими токенами: старый :root ещё определяет
    --accent, но правил новой оболочки в нём нет, и логотип из шапки
    (инлайновый SVG) растягивается во весь экран. Считается один раз при
    старте по mtime статики — образ пересобирается вместе с ней."""
    stamp = 0.0
    for name in ('style.css', 'fonts.css', 'icons.svg', 'favicon.svg', 'favicon.ico',
                 'apple-touch-icon.png'):
        try:
            stamp = max(stamp, (STATIC_DIR / name).stat().st_mtime)
        except OSError:
            pass
    return str(int(stamp))


templates.env.globals['all_projects'] = pass_context(_all_projects)
templates.env.globals['asset_v'] = _asset_version()
# Оформление сервера SaaS (docs/team.md): ARIADNA_BRAND=niti — палитра niti «Графит»,
# ARIADNA_BRAND_HOME — адрес кабинета для ссылки «← Кабинет». Без переменных — как раньше.
_brand = os.environ.get('ARIADNA_BRAND', '').strip().lower()
templates.env.globals['brand'] = _brand if _brand == 'niti' else ''
_brand_home = os.environ.get('ARIADNA_BRAND_HOME', '').strip()
templates.env.globals['brand_home'] = _brand_home if re.match(r'^https://[A-Za-z0-9.-]+(/[^\s"<>]*)?$', _brand_home) else ''
templates.env.globals['registry_readonly_reason'] = _registry_readonly_reason
templates.env.globals['registry_quarantine'] = _registry_quarantine
templates.env.globals['registry_write_blocked_text'] = REGISTRY_WRITE_BLOCKED_TEXT
templates.env.filters['num'] = _fmt_int


def _plural(n, one: str, few: str, many: str) -> str:
    """«1 часть», «2 части», «5 частей» — число со словом в нужной форме."""
    n = int(n or 0)
    tail = n % 100
    if 11 <= tail <= 14:
        word = many
    else:
        word = {1: one, 2: few, 3: few, 4: few}.get(n % 10, many)
    return f'{_fmt_int(n)} {word}'


def _dt(value) -> str:
    """Дата и время из ISO: «сегодня 10:12», «вчера 23:00», «13.11.2026 22:50»."""
    from datetime import date, datetime, timedelta
    if not value:
        return ''
    try:
        moment = datetime.fromisoformat(str(value)[:19])
    except ValueError:
        return str(value)
    day = moment.date()
    if day == date.today():
        return f'сегодня {moment:%H:%M}'
    if day == date.today() - timedelta(days=1):
        return f'вчера {moment:%H:%M}'
    return f'{moment:%d.%m.%Y %H:%M}'


ROLE_NAMES = {'admin': 'администратор', 'user': 'участник'}

# Токен, выданный кабинетом для входа по ссылке, называется
# «Web UI: <e-mail> (<организация>)» — это техническое имя в списке токенов.
# В шапке показываем человека: имя без префикса, организацию отдельно.
_ACCOUNT_PREFIX = re.compile(r'^\s*web\s*ui\s*[:—–-]\s*', re.IGNORECASE)
_ACCOUNT_ORG = re.compile(r'^(?P<who>.*\S)\s*\((?P<org>[^()]+)\)\s*$')


def _account(name) -> dict:
    """Имя токена → {'who', 'org', 'initial'} для меню учётной записи.
    Хранимое имя и API не меняются — только представление."""
    raw = str(name or '').strip()
    who, org = _ACCOUNT_PREFIX.sub('', raw).strip() or raw, ''
    m = _ACCOUNT_ORG.match(who)
    if m:
        who, org = m.group('who').strip(), m.group('org').strip()
    initial = next((ch for ch in who if ch.isalnum()), '?').upper()
    return {'who': who, 'org': org, 'initial': initial}


templates.env.filters['account'] = _account
templates.env.filters['plural'] = _plural
templates.env.filters['dt'] = _dt
templates.env.filters['role'] = lambda r: ROLE_NAMES.get(r, r)


def _highlight(text, needle):
    """Текст с найденной подстрокой в <mark> (без учёта регистра); остальное
    экранируется — в коде бывают < и &."""
    import re
    from markupsafe import Markup, escape
    text = str(text or '')
    needle = str(needle or '').strip()
    if not needle:
        return escape(text)
    parts = re.split('(' + re.escape(needle) + ')', text, flags=re.IGNORECASE)
    return Markup(''.join(
        f'<mark>{escape(part)}</mark>' if i % 2 else str(escape(part))
        for i, part in enumerate(parts)))


templates.env.filters['highlight'] = _highlight

_REF_KINDS = {
    'СправочникСсылка': 'Справочник', 'ДокументСсылка': 'Документ',
    'ПеречислениеСсылка': 'Перечисление', 'ПланВидовХарактеристикСсылка': 'ПланВидовХарактеристик',
    'ПланСчетовСсылка': 'ПланСчетов', 'ПланВидовРасчетаСсылка': 'ПланВидовРасчета',
    'ПланОбменаСсылка': 'ПланОбмена', 'БизнесПроцессСсылка': 'БизнесПроцесс',
    'ЗадачаСсылка': 'Задача', 'ОпределяемыйТип': 'ОпределяемыйТип',
    'CatalogRef': 'Справочник', 'DocumentRef': 'Документ', 'EnumRef': 'Перечисление',
    'ChartOfCharacteristicTypesRef': 'ПланВидовХарактеристик', 'ChartOfAccountsRef': 'ПланСчетов',
    'ChartOfCalculationTypesRef': 'ПланВидовРасчета', 'ExchangePlanRef': 'ПланОбмена',
    'BusinessProcessRef': 'БизнесПроцесс', 'TaskRef': 'Задача', 'DefinedType': 'ОпределяемыйТип',
}


def _split_types(type_desc: str) -> list[str]:
    """Части составного типа: запятые внутри скобок («Строка(25, Переменная)»)
    не разделяют."""
    parts, depth, cur = [], 0, ''
    for ch in type_desc or '':
        if ch == '(':
            depth += 1
        elif ch == ')':
            depth -= 1
        if ch == ',' and depth == 0:
            parts.append(cur.strip())
            cur = ''
        else:
            cur += ch
    if cur.strip():
        parts.append(cur.strip())
    return parts


def _type_links(type_desc, project_id):
    from markupsafe import Markup, escape
    out = []
    for part in _split_types(str(type_desc or '')):
        head, dot, tail = part.partition('.')
        kind = _REF_KINDS.get(head)
        if kind and dot and tail:
            out.append(Markup('<a href="/projects/{}/object/{}.{}">{}</a>').format(
                project_id, kind, tail, part))
        else:
            out.append(escape(part))
    return Markup(', ').join(out)


templates.env.filters['type_links'] = _type_links


# ============================================
# Error pages (Этап U0/U13)
# ============================================

def _wants_json(request: Request) -> bool:
    """API callers (and the dashboard's own fetch() polling) must keep
    getting JSON — only page navigation gets the rendered error page."""
    return (request.url.path.startswith('/api/')
            or 'application/json' in request.headers.get('accept', ''))


def _error_context(request: Request, status: int, title: str, message: str,
                    detail: str = '') -> dict:
    """The error page renders inside the normal shell where possible, so a
    404 still has navigation instead of dead-ending the user."""
    project = None
    parts = [p for p in request.url.path.split('/') if p]
    if len(parts) >= 2 and parts[0] == 'projects':
        try:
            # Чужой для токена проект в оболочке не показываем: неотличим от несуществующего.
            if project_visible(request, parts[1]):
                project = get_pm().get_project(parts[1])
        except Exception:
            project = None
    return {'status': status, 'title': title, 'message': message,
            'detail': detail, 'project': project}


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    if _wants_json(request):
        return JSONResponse({'detail': exc.detail}, status_code=exc.status_code)

    titles = {
        404: ('Страница не найдена', 'Проверьте адрес — возможно, проект или объект был удалён.'),
        403: ('Доступ запрещён', 'У вас нет прав на этот раздел.'),
        405: ('Метод не поддерживается', 'Этот адрес не отвечает на такой запрос.'),
    }
    title, message = titles.get(
        exc.status_code, ('Ошибка', 'Запрос не удалось выполнить.'))
    detail = str(exc.detail) if exc.detail and str(exc.detail) != message else ''

    return templates.TemplateResponse(
        name="error.html", request=request, status_code=exc.status_code,
        context=_error_context(request, exc.status_code, title, message, detail))


async def _project_gone_response(request: Request):
    """Проект удалили, пока шёл запрос (delete_project под нагрузкой): 404
    «проект удалён», одна строка в лог без трассировки и без пути индекса."""
    logger.info("Проект удалён во время запроса %s", request.url.path)
    exc = StarletteHTTPException(404, 'Проект удалён.')
    return await http_exception_handler(request, exc)


@app.exception_handler(IndexRemovedError)
async def index_removed_handler(request: Request, exc: IndexRemovedError):
    return await _project_gone_response(request)


@app.exception_handler(ProjectNotFoundError)
async def project_not_found_handler(request: Request, exc: ProjectNotFoundError):
    return await _project_gone_response(request)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    """Anything that escaped a route (U13: the audit hit a bare
    'Internal Server Error' with no way back). Starlette re-raises after
    this so the traceback still reaches the server log."""
    logger.exception("Unhandled error serving %s", request.url.path)
    if _wants_json(request):
        return JSONResponse({'detail': f'{type(exc).__name__}: {exc}'}, status_code=500)

    return templates.TemplateResponse(
        name="error.html", request=request, status_code=500,
        context=_error_context(
            request, 500, 'Внутренняя ошибка',
            'Сервер не смог обработать запрос. Часто помогает просто повторить — '
            'часть таких ошибок разовые.',
            detail=''.join(traceback.format_exception(type(exc), exc, exc.__traceback__))))


# Health check
@app.get("/health")
def health():
    """Процесс жив — без обращения к индексам (healthcheck контейнера).
    Готовность проектов — /ready."""
    return {"status": "ok"}


@app.get("/ready")
def ready(request: Request, project: str | None = None):
    """Готовность проектов отвечать на запросы (docs/operations.md): 200 —
    готовы, 503 — нет (идёт переиндексация, ошибка, не проиндексирован).
    ?project=ID — один проект, 404 — его нет. Только реестр и строка
    index_state — годится для частого опроса.

    Повреждённый projects.json — не «проектов нет», а явное состояние с
    причиной и путём карантинной копии (503): реестр не читается, записи
    заблокированы. /health от этого не меняется — healthcheck контейнера
    остаётся «процесс жив». """
    pm = get_pm()
    state = pm.registry_state()
    if state['status'] == 'corrupt':
        return JSONResponse({'ready': False, **state}, status_code=503)
    if project is None:
        body = readiness(pm)
        # Токен с привязкой видит готовность только своих проектов.
        body['projects'] = [p for p in body['projects'] if project_visible(request, p['id'])]
        body['ready'] = all(p['ready'] for p in body['projects'])
    else:
        try:
            if not project_visible(request, project):
                raise KeyError(project)
            body = project_readiness(pm, project)
        except (KeyError, ProjectNotFoundError, IndexRemovedError):
            # JSON и без Accept: /ready опрашивают curl и оркестраторы.
            return JSONResponse({'detail': f'проект {project} не найден'}, status_code=404)
    return JSONResponse(body, status_code=200 if body['ready'] else 503)


@app.get("/api/projects/{project_id}/manifest")
def project_manifest(project_id: str):
    """Из чего и чем построен индекс проекта: источники, версии
    конфигураций, время индексации, отпечаток парсера, покрытие карточками
    (src/core/manifest.py, docs/operations.md)."""
    try:
        return build_manifest(get_pm(), project_id)
    except KeyError:
        raise StarletteHTTPException(404, f"проект {project_id} не найден")


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    """Браузеры просят /favicon.ico независимо от <link rel="icon">; без
    этого маршрута каждый такой запрос рендерил бы страницу 404."""
    # no-cache: этот адрес браузер запрашивает сам, без ?v=, и без
    # явного указания держал бы прежнюю иконку после ребрендинга.
    return FileResponse(STATIC_DIR / 'favicon.ico', media_type='image/x-icon',
                        headers={'Cache-Control': 'no-cache'})


# Include routers
from .routes_projects import router as projects_router
from .routes_search import router as search_router
from .routes_playground import router as playground_router
from .routes_glossary import router as glossary_router
from .routes_diff import router as diff_router
from .routes_checks import router as checks_router
from .routes_auth import router as auth_router, tokens as auth_tokens
from .routes_update import router as update_router
from .routes_platform_help import router as platform_help_router

app.include_router(projects_router)
app.include_router(search_router)
app.include_router(playground_router)
app.include_router(glossary_router)
app.include_router(diff_router)
app.include_router(checks_router)
app.include_router(auth_router)
app.include_router(update_router)
app.include_router(platform_help_router)


def _network_license_valid() -> bool:
    return auth_tokens().license.state().valid


templates.env.globals['network_license_valid'] = _network_license_valid
templates.env.globals['local_bind_notice'] = LOCAL_BIND_NOTICE
# Добавляем после middleware авторизации, чтобы запрос сначала проверялся здесь.
app.add_middleware(NetworkLicenseMiddleware, license_valid=_network_license_valid,
                   check_local_interface=lambda: getattr(app.state, 'check_local_interface', False))
