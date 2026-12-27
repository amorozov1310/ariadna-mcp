"""Routes: вход по личному токену и управление токенами (src/auth.py).

Пока токенов нет, авторизация выключена и Web UI работает как раньше. С
первым токеном каждый запрос требует его: заголовок `Authorization: Bearer`
(скрипты, API) или cookie после входа на /login (браузер). Роль `user` не
может создавать и удалять проекты и источники, менять их настройки и
управлять токенами — это `admin`.
"""

import os
import re
import tempfile
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse

from ..auth import ROLES, TokenStore, bearer
from .. import __version__
from ..license import LicenseError, release_date
from .app import app, get_pm, templates

router = APIRouter()

COOKIE = 'ariadna_token'
_NEW_COOKIE = 'ariadna_new_token'       # только что созданный токен — показать один раз
_COOKIE_MAX_AGE = 30 * 24 * 3600

# Текст лицензионного соглашения открыт и до входа: условия видны любому.
_PUBLIC = re.compile(r'^/(health$|login$|login/ticket$|logout$|license/agreement$|static/|favicon)')
# Действия администратора: проекты, источники, их настройки, токены.
# Обновление выгрузки существующего источника (…/sources/<id>/refresh — робот
# выгрузки, docs/update.md) — не админское: проекты и источники не меняются.
_ADMIN_POST = re.compile(r'^/api/(projects$|projects/[^/]+/(update|delete|comparison|base)$'
                         r'|projects/[^/]+/sources(/[^/]+/(update|delete))?$|admin/)')
_ADMIN_GET = re.compile(r'^/(projects/new$|(?:api/)?admin(/|$))')

# Действия уровня всего сервера — только администратору без привязки к
# проектам: создание проектов, токены, лицензия, справка платформы.
_SERVER_ADMIN_POST = re.compile(r'^/api/(projects$|admin/)')
_SERVER_ADMIN_GET = _ADMIN_GET
# Проект в пути: /projects/<id>…, /api/projects/<id>… (кроме формы создания).
_PROJECT_PATH = re.compile(r'^/(?:api/)?projects/([^/]+)(?:/|$)')

# Что недоступно сессии входа по ссылке (src/web_sessions.py), даже с ролью «пользователь».
_WEB_SESSION_DENIED = re.compile(r'^/api/projects/[^/]+/(reindex$|platform-help|sources/|extensions(/prune)?$)')

_stores: dict[str, TokenStore] = {}  # резерв для запуска Web UI без main.py
_DELTA_ROUTE = re.compile(r'^/api/projects/[^/]+/sources/[^/]+/delta$')


async def _call_next_with_delta_limit(request: Request, call_next):
    """Ограничить тело разницы до того, как FastAPI начнёт разбирать multipart."""
    if request.method != 'POST' or not _DELTA_ROUTE.match(request.url.path):
        return await call_next(request)
    limit = int(os.environ.get('ARIADNA_DELTA_MAX_BODY', str(34 * 1024**3)))
    try:
        declared = int(request.headers.get('content-length', ''))
    except ValueError:
        return JSONResponse({'detail': 'Для архива разницы нужен Content-Length'}, status_code=411)
    if declared > limit:
        return JSONResponse({'detail': 'Размер запроса превышает лимит'}, status_code=413)
    spool = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024, mode='w+b')
    size = 0
    try:
        async for block in request.stream():
            size += len(block)
            if size > limit:
                return JSONResponse({'detail': 'Размер запроса превышает лимит'}, status_code=413)
            spool.write(block)
        spool.seek(0)
        remaining = size

        async def replay():
            nonlocal remaining
            if remaining <= 0:
                return {'type': 'http.request', 'body': b'', 'more_body': False}
            block = spool.read(min(64 * 1024, remaining))
            remaining -= len(block)
            return {'type': 'http.request', 'body': block, 'more_body': remaining > 0}

        request._receive = replay
        # BaseHTTPMiddleware's cached receive wrapper emits an empty body after
        # Request.stream() completes, so make it consume the spooled replay.
        request._stream_consumed = False
        return await call_next(request)
    finally:
        spool.close()


def tokens() -> TokenStore:
    # Только путь к data/ — без создания ProjectManager (и каталогов) на
    # каждый запрос: токены читаются из файла, а ProjectManager нужен роутам.
    from . import app as app_module
    pm = app_module._pm
    data_dir = str(pm.data_dir) if pm is not None else os.environ.get('DATA_DIR', '/data')
    if (app_module._token_store is not None
            and app_module._token_store.path.parent.resolve() == Path(data_dir).resolve()):
        return app_module._token_store
    store = _stores.get(data_dir)
    if store is None:
        store = _stores[data_dir] = TokenStore(data_dir)
    return store


def current_user(request: Request):
    """Пользователь запроса или None (авторизация выключена)."""
    return getattr(request.state, 'user', None)


def is_admin(request: Request) -> bool:
    """Админ — или авторизация выключена (локальная установка)."""
    user = current_user(request)
    return user is None or user.role == 'admin'


def _wants_json(request: Request) -> bool:
    return (request.url.path.startswith('/api/')
            or 'application/json' in request.headers.get('accept', ''))


@app.middleware('http')
async def auth_middleware(request: Request, call_next):
    store = tokens()
    path = request.url.path
    if not store.enabled() or _PUBLIC.match(path):
        return await _call_next_with_delta_limit(request, call_next)
    credential = bearer(request.headers.get('authorization')) or request.cookies.get(COOKIE)
    user = store.verify(credential)
    if user is None:
        if _wants_json(request):
            return JSONResponse({'detail': 'Нужен токен Ариадны: Authorization: Bearer <токен>'},
                                status_code=401, headers={'WWW-Authenticate': 'Bearer'})
        target = path + (f'?{request.url.query}' if request.url.query else '')
        return RedirectResponse(f'/login?next={quote(target)}', status_code=303)
    request.state.user = user
    reason = store.denied(user)
    if reason:
        if _wants_json(request):
            return JSONResponse({'detail': reason}, status_code=403)
        from .app import http_exception_handler
        return await http_exception_handler(request, HTTPException(403, reason))
    # Токен с привязкой к проектам: чужой проект — 404, как несуществующий.
    if user.scoped:
        found = _PROJECT_PATH.match(path)
        if found and found.group(1) != 'new' and not user.can_see(found.group(1)):
            if _wants_json(request):
                return JSONResponse({'detail': f'проект {found.group(1)} не найден'},
                                    status_code=404)
            from .app import http_exception_handler
            return await http_exception_handler(
                request, HTTPException(404, f"Проект «{found.group(1)}» не найден"))
        server_wide = (_SERVER_ADMIN_POST.match(path) if request.method in ('POST', 'DELETE')
                       else _SERVER_ADMIN_GET.match(path))
        if server_wide:
            message = ('Это действие уровня всего сервера — оно доступно только администратору '
                       'без привязки к проектам.')
            if _wants_json(request):
                return JSONResponse({'detail': message}, status_code=403)
            from .app import http_exception_handler
            return await http_exception_handler(request, HTTPException(403, message))
    # Сессия входа по ссылке из кабинета — только просмотр и поиск: без переиндексации,
    # загрузки выгрузок и справки (это делают робот и кабинет своими токенами).
    if (credential or '').startswith('ws1.') and request.method in ('POST', 'PUT', 'DELETE') \
            and _WEB_SESSION_DENIED.match(path):
        message = 'Это действие выполняется из кабинета, а не из браузерной сессии Ариадны.'
        if _wants_json(request):
            return JSONResponse({'detail': message}, status_code=403)
        from .app import http_exception_handler
        return await http_exception_handler(request, HTTPException(403, message))
    # DELETE — то же, что POST …/delete: действие администратора.
    admin_only = (_ADMIN_POST.match(path) if request.method in ('POST', 'DELETE')
                  else _ADMIN_GET.match(path))
    if request.method == 'DELETE' and re.match(r'^/api/projects/[^/]+$', path):
        admin_only = True
    if admin_only and user.role != 'admin':
        if _wants_json(request):
            return JSONResponse({'detail': 'Только для администратора'}, status_code=403)
        raise_page = HTTPException(403, 'Это действие доступно только администратору.')
        from .app import http_exception_handler
        return await http_exception_handler(request, raise_page)
    return await _call_next_with_delta_limit(request, call_next)


def _safe_next(target: str) -> str:
    """Только относительный адрес этого же сервера — не открытый редирект."""
    return target if target.startswith('/') and not target.startswith('//') else '/'


@router.get('/login', response_class=HTMLResponse)
def login_page(request: Request, next: str = '/', error: str = ''):
    return templates.TemplateResponse(name='login.html', request=request, context={
        'next': _safe_next(next), 'error': error, 'enabled': tokens().enabled()})


@router.post('/login')
def login(token: str = Form(''), next: str = Form('/')):
    target = _safe_next(next)
    if tokens().verify(token) is None:
        return RedirectResponse(f'/login?next={quote(target)}&error=1', status_code=303)
    resp = RedirectResponse(target, status_code=303)
    resp.set_cookie(COOKIE, token.strip(), max_age=_COOKIE_MAX_AGE, httponly=True,
                    samesite='strict')
    return resp


@router.get('/logout')
def logout():
    resp = RedirectResponse('/login', status_code=303)
    resp.delete_cookie(COOKIE)
    return resp


@router.get('/admin/tokens', response_class=HTMLResponse)
def tokens_page(request: Request, created: str = '', first: str = '', error: str = '',
                enable: str = ''):
    store = tokens()
    new_token = request.cookies.get(_NEW_COOKIE, '') if created else ''
    new_info = next((t for t in store.list() if t.id == created), None) if new_token else None
    resp = templates.TemplateResponse(name='tokens.html', request=request, context={
        'tokens': store.list(), 'usage': {t.id: store.usage.summary(t.id) for t in store.list()}, 'roles': ROLES, 'error': error,
        'limit': store.limit(), 'license': store.license.state(),
        'project_options': get_pm().list_projects(),
        'enabled': store.enabled(), 'me': current_user(request),
        'new_token': new_token if new_info else '', 'new_info': new_info, 'first': bool(first),
        # Шаг «Включить вход по токенам» — экран с последствиями перед первым токеном.
        'enable': bool(enable)})
    if new_token:
        resp.delete_cookie(_NEW_COOKIE, path='/admin/tokens')
    return resp


@router.post('/api/admin/tokens', response_class=HTMLResponse)
def create_token(request: Request, name: str = Form(''), role: str = Form('user'),
                 projects: list[str] = Form(default=[])):
    store = tokens()
    first = not store.enabled()
    try:
        # Первый токен включает авторизацию — он всегда администраторский,
        # иначе сервер закрылся бы от собственного владельца.
        # Привязка к проектам — необязательна; у первого токена её нет.
        info, token = store.create(name, 'admin' if first else role,
                                   None if first else (projects or None))
    except ValueError as e:
        return RedirectResponse(f'/admin/tokens?error={quote(str(e))}', status_code=303)
    # Токен показывается один раз: переход на страницу токенов (обновление
    # страницы не создаст второй токен), сам токен — в cookie на одну минуту,
    # страница её читает и сразу удаляет.
    resp = RedirectResponse(f'/admin/tokens?created={info.id}' + ('&first=1' if first else ''),
                            status_code=303)
    resp.set_cookie(_NEW_COOKIE, token, max_age=60, httponly=True, samesite='strict',
                    path='/admin/tokens')
    if first:
        resp.set_cookie(COOKIE, token, max_age=_COOKIE_MAX_AGE, httponly=True, samesite='strict')
    return resp


# ------------------------------------------------ JSON-API токенов (для сервисов)
# Тот же TokenStore, что у страницы «Доступ и токены», но без cookie и
# перенаправлений: внешний сервис (кабинет клиента SaaS) выпускает и отзывает
# токены программно. Доступ — как у /api/admin/*: администратор без привязки к
# проектам (auth_middleware, _SERVER_ADMIN_*). Значение токена отдаётся один раз —
# в ответе на создание, с Cache-Control: no-store.

def _token_json(info) -> dict:
    return {'id': info.id, 'name': info.name, 'role': info.role,
            'projects': list(info.projects) if info.projects else None,
            'created_at': info.created_at, 'last_used': info.last_used,
            'usage': tokens().usage.summary(info.id)}


@router.get('/api/admin/v1/tokens')
def api_list_tokens(project: str = ''):
    """Токены сервера; project — только привязанные к этому проекту."""
    store = tokens()
    items = store.list()
    if project:
        key = project.casefold()
        items = [t for t in items if t.projects and key in {p.casefold() for p in t.projects}]
    return {'enabled': store.enabled(), 'limit': store.limit(), 'used': len(store.list()),
            'tokens': [_token_json(t) for t in items]}


@router.post('/api/admin/v1/tokens')
async def api_create_token(request: Request):
    """{"name", "role": "user"|"admin", "projects": [...]} → 201 и значение токена."""
    store = tokens()
    if not store.enabled():
        # Первый токен включает авторизацию для всех — только осознанно,
        # через страницу «Доступ и токены» или python -m src.auth.
        raise HTTPException(409, 'Вход по токенам не включён: первый токен создаётся на странице '
                                 '«Доступ и токены» или командой python -m src.auth create')
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, 'Тело запроса — JSON: {"name", "role", "projects"}') from None
    if not isinstance(body, dict):
        raise HTTPException(400, 'Тело запроса — JSON-объект')
    try:
        info, token = store.create(str(body.get('name') or ''), str(body.get('role') or 'user'),
                                   body.get('projects'))
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    return JSONResponse({**_token_json(info), 'token': token}, status_code=201,
                        headers={'Cache-Control': 'no-store'})


@router.post('/api/admin/v1/tokens/{token_id}/revoke')
def api_revoke_token(token_id: str):
    store = tokens()
    target = next((t for t in store.list() if t.id == token_id), None)
    if target is None:
        raise HTTPException(404, 'Токен не найден')
    if (target.role == 'admin' and len(store.list()) > 1
            and not any(t.role == 'admin' and t.id != token_id for t in store.list())):
        raise HTTPException(409, 'Нельзя отозвать последний токен администратора, пока есть другие токены')
    try:
        info = store.revoke(token_id)
    except KeyError:
        raise HTTPException(404, 'Токен не найден') from None
    except ValueError as e:
        raise HTTPException(409, str(e)) from None
    return _token_json(info)


@router.post('/api/admin/v1/tokens/{token_id}/web-login')
async def api_web_login(request: Request, token_id: str):
    """Одноразовая ссылка входа в Web UI для токена пользователя (src/web_sessions.py).
    Для кабинета клиента: браузер переходят по ссылке и получает сессию этого токена —
    с его привязкой к проектам. Только для токенов с ролью «пользователь»."""
    store = tokens()
    target = next((t for t in store.list() if t.id == token_id), None)
    if target is None:
        raise HTTPException(404, 'Токен не найден')
    if target.role != 'user':
        raise HTTPException(409, 'Вход по ссылке — только для токенов с ролью «пользователь»')
    try:
        body = await request.json()
    except ValueError:
        body = {}
    target_path = _safe_next(body.get('next', '/') if isinstance(body, dict) and isinstance(body.get('next'), str) else '/')
    if not store.sessions.key_path.exists():
        from .app import registry_writable
        registry_writable()             # ключ создаёт только процесс-владелец data/ (ADR 0004)
    try:
        ticket = store.sessions.ticket(target.id)
    except OSError as e:
        raise HTTPException(503, f'Вход по ссылке недоступен: {e}') from None
    from .. import web_sessions
    return JSONResponse({'path': f'/login/ticket?t={quote(ticket)}&next={quote(target_path)}',
                         'expires_in': web_sessions.TICKET_TTL},
                        headers={'Cache-Control': 'no-store'})


@router.get('/login/ticket')
def login_ticket(request: Request, t: str = '', next_path: str = Query('/', alias='next')):
    """Обменять одноразовый билет на сессию Web UI и открыть страницу."""
    store = tokens()
    token_id = store.sessions.redeem(t)
    info = None
    if token_id is not None:
        info = next((x for x in store.list() if x.id == token_id), None)
    if info is None or info.role != 'user':
        return RedirectResponse('/login?error=ticket', status_code=303)
    from .. import web_sessions
    resp = RedirectResponse(_safe_next(next_path), status_code=303)
    https = request.url.scheme == 'https' or request.headers.get('x-forwarded-proto') == 'https'
    resp.set_cookie(COOKIE, store.sessions.session(info.id), max_age=web_sessions.SESSION_TTL,
                    httponly=True, samesite='lax', secure=https)
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@router.post('/api/admin/tokens/{token_id}/revoke')
def revoke_token(request: Request, token_id: str):
    store = tokens()
    me = current_user(request)
    others_admins = [t for t in store.list() if t.role == 'admin' and t.id != token_id]
    target = next((t for t in store.list() if t.id == token_id), None)
    if target is None:
        raise HTTPException(404, 'Токен не найден')
    if target.role == 'admin' and not others_admins and len(store.list()) > 1:
        return RedirectResponse('/admin/tokens?error=' + quote(
            'Нельзя отозвать последний токен администратора, пока есть другие токены'),
            status_code=303)
    store.revoke(token_id)
    if me is not None and me.id == token_id:
        return RedirectResponse('/logout', status_code=303)
    return RedirectResponse('/admin/tokens', status_code=303)


# ---------------------------------------------------------------- лицензия

@router.get('/license/agreement', response_class=PlainTextResponse)
def license_agreement():
    path = Path(__file__).resolve().parents[2] / 'LICENSE'
    if path.is_file():
        return FileResponse(path, media_type='text/plain')

    # В установленном колесе LICENSE лежит в каталоге .dist-info/licenses.
    try:
        package = distribution('ariadna')
    except PackageNotFoundError:
        raise HTTPException(404, 'Файл лицензионного соглашения не найден') from None
    for file in package.files or ():
        if file.parts[-2:] == ('licenses', 'LICENSE'):
            path = Path(package.locate_file(file))
            if path.is_file():
                return FileResponse(path, media_type='text/plain')
    raise HTTPException(404, 'Файл лицензионного соглашения не найден')


@router.get('/admin/license', response_class=HTMLResponse)
def license_page(request: Request, error: str = '', installed: str = ''):
    store = tokens()
    return templates.TemplateResponse(name='license.html', request=request, context={
        'state': store.license.state(), 'used': len(store.list()), 'limit': store.limit(),
        'released': release_date(), 'version': __version__, 'error': error, 'installed': bool(installed)})


@router.post('/api/admin/license')
async def install_license(request: Request, key: str = Form(''),
                          key_file: UploadFile | None = File(None)):
    # Форма страницы — редирект, скрипт (Accept: application/json) — JSON.
    json_reply = 'application/json' in request.headers.get('accept', '')
    text = key
    if key_file is not None and key_file.filename:
        text = (await key_file.read(64 * 1024)).decode('utf-8', errors='replace')
    try:
        state = tokens().license.install(text)
    except LicenseError as e:
        if json_reply:
            return JSONResponse({'detail': f'Ключ не принят: {e}'}, status_code=400)
        return RedirectResponse(f'/admin/license?error={quote(str(e))}', status_code=303)
    if json_reply:
        return JSONResponse({'status': state.status, 'detail': state.message})
    return RedirectResponse('/admin/license?installed=1', status_code=303)
