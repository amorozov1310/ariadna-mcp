"""Справка платформы: общая для проектов (настройки сервера, администратор)
и своя у проекта — копия с платформы клиента, загружается по токену проекта
(робот выгрузки, кабинет). Своя справка проекта важнее общей."""

import logging
import shutil
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlencode
from zipfile import BadZipFile

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import FormData, UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect

from ..core import platform_help as ph
from ..core.project_manager import REGISTRY_WRITE_BLOCKED_TEXT, RegistryWriteBlocked
from .app import get_pm, registry_writable, templates

router = APIRouter()
logger = logging.getLogger('ariadna')
_PAGE = '/admin/platform-help'
_MULTIPART_OVERHEAD = 64 * 1024
_REQUEST_SIZE_ERROR = 'размер запроса превышает допустимый предел'


async def _request_stream(request: Request, limit: int):
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise MultiPartException(_REQUEST_SIZE_ERROR)
        yield chunk


class _HelpMultipartParser(MultiPartParser):
    def __init__(self, request: Request, limit: int, *,
                 files: frozenset[str] = frozenset({'context', 'query', 'index'}),
                 fields: frozenset[str] = frozenset({'version'})):
        super().__init__(request.headers, _request_stream(request, limit),
                         max_files=len(files), max_fields=len(fields), max_part_size=1024)
        self._allowed_files = files
        self._allowed_fields = fields
        self._file_fields: set[str] = set()
        self._file_size = 0

    def on_headers_finished(self) -> None:
        super().on_headers_finished()
        part = self._current_part
        if part.file is None:
            if part.field_name not in self._allowed_fields:
                raise MultiPartException(f'неожиданное поле формы: {part.field_name}')
            return
        name = part.field_name
        if name not in self._allowed_files:
            raise MultiPartException(f'неожиданное файловое поле: {name}')
        if name in self._file_fields:
            raise MultiPartException(f'повторяющееся файловое поле: {name}')
        if self._file_fields and (name == 'index' or 'index' in self._file_fields):
            raise MultiPartException('загружайте готовый индекс отдельно от книг справки')
        self._file_fields.add(name)
        self._file_size = 0

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        if self._current_part.file is not None:
            self._file_size += end - start
            if self._file_size > ph.MAX_UPLOAD_BYTES:
                raise MultiPartException(ph.UPLOAD_SIZE_ERROR)
        super().on_part_data(data, start, end)


def _back(**message):
    return RedirectResponse(_PAGE + '?' + urlencode(message), status_code=303)


@router.get(_PAGE)
def platform_settings(request: Request, message: str = '', error: str = ''):
    store = get_pm().platform_help
    versions, listing_error = store.version_listing()
    return templates.TemplateResponse(name='platform_help.html', request=request, context={
        'versions': versions, 'status': store.status(), 'message': message, 'error': error,
        'listing_error': listing_error,
    })


@router.get('/admin/platform-help/status')
def build_status():
    return get_pm().platform_help.status()


def _install_upload(form: FormData) -> None:
    pm = get_pm()
    store = pm.platform_help
    version = form.get('version', '').strip()
    context, query, index = (form.get(field) for field in ('context', 'query', 'index'))
    if isinstance(index, UploadFile) and index.filename:
        version = store.install_index(version, index.file.read())['version']
    elif isinstance(context, UploadFile) and context.filename:
        # Браузер отправляет невыбранный файл частью multipart с пустым именем.
        query_data = query.file.read() if isinstance(query, UploadFile) and query.filename else None
        store.build_from_bytes(version, context.file.read(), query_data)
    else:
        raise ValueError('выберите shcntx_ru.hbk или готовый help.db')
    pm.warm_platform_checks(version)


@router.post('/api/admin/platform-help', openapi_extra={
    'requestBody': {'content': {'multipart/form-data': {'schema': {
        'type': 'object',
        'properties': {
            'version': {'type': 'string', 'default': ''},
            'context': {'type': 'string', 'format': 'binary'},
            'query': {'type': 'string', 'format': 'binary'},
            'index': {'type': 'string', 'format': 'binary'},
        },
    }}}},
})
async def upload_help(request: Request):
    try:
        # В одной форме могут быть две книги по 256 МБ и служебные поля multipart.
        limit = 2 * ph.MAX_UPLOAD_BYTES + _MULTIPART_OVERHEAD
        if int(request.headers.get('content-length', '0')) > limit:
            return _back(error=_REQUEST_SIZE_ERROR)
        media_type = request.headers.get('content-type', '').partition(';')[0].strip().lower()
        if media_type != 'multipart/form-data':
            return _back(error='выберите shcntx_ru.hbk или готовый help.db')
        form = await _HelpMultipartParser(request, limit).parse()
        try:
            await run_in_threadpool(_install_upload, form)
        finally:
            await form.close()
    except ClientDisconnect:
        # MultiPartParser закрывает временные файлы при исключении из потока.
        message = 'Загрузка справки прервана клиентом.'
        logger.info(message)
        raise HTTPException(status_code=400, detail=message) from None
    except (MultiPartException, ValueError, OSError, BadZipFile, sqlite3.DatabaseError) as e:
        return _back(error=str(e))
    return _back(message='Справка загружена и доступна агентам.')


@router.get('/api/admin/platform-help/{version}/download')
def download_help(version: str):
    store = get_pm().platform_help
    missing = 'Версия справки платформы не найдена.'
    try:
        source = store.path(version).resolve()
    except ValueError:
        raise HTTPException(status_code=404, detail=missing) from None
    if not source.is_relative_to(store.root.resolve()) or not any(
            item['version'] == version for item in store.versions()):
        raise HTTPException(status_code=404, detail=missing)

    # Хранилище публикует готовый файл атомарной заменой и больше его не пишет.
    # Копия позволяет завершить скачивание, даже если версию заменят или удалят.
    directory = TemporaryDirectory(prefix='ariadna-platform-help-')
    snapshot = Path(directory.name) / ph.INDEX_FILE
    try:
        shutil.copyfile(source, snapshot)
    except FileNotFoundError:
        directory.cleanup()
        raise HTTPException(status_code=404, detail=missing) from None
    except OSError:
        directory.cleanup()
        raise
    return FileResponse(snapshot, media_type='application/octet-stream', filename=f'help-{version}.db',
                        background=BackgroundTask(directory.cleanup))


@router.post('/api/admin/platform-help/{version}/delete')
def remove_help(version: str):
    pm = get_pm()
    store = pm.platform_help
    try:
        from ..core.platform_check import forget_report_version
        result = forget_report_version(
            version, allowed_root=pm.index_dir or pm.projects_dir,
            protected_roots=pm._protected_project_roots())
        if not result:
            raise OSError(result.reason or 'не удалось удалить архивы справки')
        removed = store.remove(version)
        if removed:
            pm.warm_platform_checks()
    except (ValueError, OSError) as e:
        return _back(error=str(e))
    return _back(message=f'Справка {version} удалена.')


# --- Своя справка проекта ---------------------------------------------------

_PROJECT_HELP = '/api/projects/{project_id}/platform-help'


def _project_listing(project_id: str) -> dict:
    pm = get_pm()
    project = pm.get_project(project_id)
    store = pm.project_help_store(project.id)
    status = store.status()
    return {
        'project': project.id,
        'version': pm.platform_help_version(project.id),
        'selected': project.platform_version,
        'own': [{key: value for key, value in item.items() if not key.startswith('_')}
                for item in store.versions()],
        'shared': pm.shared_platform_help,
        'building': status['building'],
        'errors': status['errors'],
    }


def _not_found(project_id: str):
    return JSONResponse({'detail': f'проект {project_id} не найден'}, status_code=404)


@router.get(_PROJECT_HELP)
def project_help(project_id: str):
    """Справка проекта: своя загруженная, выбранная и действующая версии."""
    try:
        return _project_listing(project_id)
    except KeyError:
        return _not_found(project_id)


@router.get(_PROJECT_HELP + '/{version}')
def project_help_version(project_id: str, version: str):
    """200 — у проекта есть своя актуальная справка версии, 404 — нужно загрузить
    (робот выгрузки отправляет книги только в этом случае)."""
    pm = get_pm()
    try:
        store = pm.project_help_store(pm.get_project(project_id).id)
    except KeyError:
        return _not_found(project_id)
    item = next((v for v in store.versions() if v['version'] == version), None)
    if item is None or item['stale'] or item['corrupt']:
        return JSONResponse({'detail': f'справка {version} у проекта не загружена'}, status_code=404)
    return {key: value for key, value in item.items() if not key.startswith('_')}


def _install_project_upload(project_id: str, form: FormData) -> dict:
    pm = get_pm()
    project = pm.get_project(project_id)
    version = str(form.get('version', '')).strip()
    if not version:
        raise ValueError('укажите версию платформы (поле version), например 8.3.27.2170')
    context, query = form.get('context'), form.get('query')
    if not (isinstance(context, UploadFile) and context.filename):
        raise ValueError('приложите shcntx_ru.hbk из каталога bin платформы (поле context)')
    query_data = query.file.read() if isinstance(query, UploadFile) and query.filename else None
    result = pm.project_help_store(project.id).build_from_bytes(
        version, context.file.read(), query_data, origin='загружено для проекта')
    # По умолчанию загруженная версия становится версией проекта: робот
    # отправляет справку той платформы, на которой работает база.
    if str(form.get('select', '1')).strip() != '0' and project.platform_version != version:
        pm.update_project(project.id, platform_version=version)
    pm.warm_platform_checks(project_id=project.id)
    return {'version': version, 'entries': result.get('entries', 0), 'project': project.id}


@router.post(_PROJECT_HELP, dependencies=[Depends(registry_writable)], openapi_extra={
    'requestBody': {'content': {'multipart/form-data': {'schema': {
        'type': 'object',
        'required': ['version', 'context'],
        'properties': {
            'version': {'type': 'string'},
            'select': {'type': 'string', 'default': '1'},
            'context': {'type': 'string', 'format': 'binary'},
            'query': {'type': 'string', 'format': 'binary'},
        },
    }}}},
})
async def upload_project_help(request: Request, project_id: str):
    """Загрузить справку платформы клиента (shcntx_ru.hbk, shquery_ru.hbk) для проекта."""
    try:
        get_pm().get_project(project_id)
    except KeyError:
        return _not_found(project_id)
    try:
        limit = 2 * ph.MAX_UPLOAD_BYTES + _MULTIPART_OVERHEAD
        if int(request.headers.get('content-length', '0') or 0) > limit:
            return JSONResponse({'detail': _REQUEST_SIZE_ERROR}, status_code=413)
        media_type = request.headers.get('content-type', '').partition(';')[0].strip().lower()
        if media_type != 'multipart/form-data':
            return JSONResponse({'detail': 'ожидается multipart/form-data'}, status_code=400)
        form = await _HelpMultipartParser(request, limit, files=frozenset({'context', 'query'}),
                                          fields=frozenset({'version', 'select'})).parse()
        try:
            result = await run_in_threadpool(_install_project_upload, project_id, form)
        finally:
            await form.close()
    except ClientDisconnect:
        raise HTTPException(status_code=400, detail='Загрузка справки прервана клиентом.') from None
    except KeyError:
        return _not_found(project_id)
    except (RegistryWriteBlocked, TimeoutError):
        return JSONResponse({'detail': REGISTRY_WRITE_BLOCKED_TEXT}, status_code=409)
    except (MultiPartException, ValueError, OSError, BadZipFile, sqlite3.DatabaseError) as e:
        return JSONResponse({'detail': str(e)}, status_code=400)
    logger.info('Проект %s: загружена своя справка платформы %s (%s записей)',
                result['project'], result['version'], result['entries'])
    return result


@router.post(_PROJECT_HELP + '/{version}/delete', dependencies=[Depends(registry_writable)])
def remove_project_help(project_id: str, version: str):
    """Удалить свою справку проекта указанной версии."""
    pm = get_pm()
    try:
        project = pm.get_project(project_id)
        removed = pm.project_help_store(project.id).remove(version)
    except KeyError:
        return _not_found(project_id)
    except (ValueError, OSError) as e:
        return JSONResponse({'detail': str(e)}, status_code=400)
    if not removed:
        return JSONResponse({'detail': f'справка {version} у проекта не загружена'}, status_code=404)
    pm.warm_platform_checks(project_id=project.id)
    return {'removed': version, 'project': project.id}
