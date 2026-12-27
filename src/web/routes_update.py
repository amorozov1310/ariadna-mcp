"""Routes: обновление источника для робота выгрузки (docs/update.md,
scripts/update_from_infobase.ps1) — одним запросом: при необходимости
заменить выгрузку архивом, переиндексировать и дождаться результата.

Выгрузку можно не передавать: робот сам положил обновлённые файлы в папку
источника (общая папка, robocopy) — тогда это «переиндексировать и дождаться».
Роль user достаточно: заменяются файлы существующего источника; проекты и
основная конфигурация не создаются и не удаляются, источник-расширение робот
создаёт сам (…/sources/<id>/extension).
"""

import asyncio
import hashlib
import json
import logging
import os
import time

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from ..core.archives import read_root_file
from ..core.xml_metadata import extension_identity
from ..core.project_manager import (ReindexInProgressError, RegistryWriteBlocked,
                                     REGISTRY_WRITE_BLOCKED_TEXT)
from ..core.source_delta import (SOURCE_BUSY_TEXT, DeltaBusy, DeltaConflict,
                                 DeltaError, parse_manifest_json)
from .app import get_pm, project_read_lease, registry_writable

router = APIRouter()
logger = logging.getLogger(__name__)

_POLL_SEC = 2.0
_MAX_MANIFEST_TEXT = int(os.environ.get('ARIADNA_DELTA_MAX_MANIFEST', str(16 * 1024**2)))


def _status(pm, project_id: str) -> str:
    try:
        return pm.get_project(project_id).status
    except KeyError:
        raise HTTPException(404, f"Проект «{project_id}» не найден")


async def _wait_idle(pm, project_id: str, deadline: float) -> bool:
    """Дождаться, пока проект не индексируется; False — истёк срок."""
    while _status(pm, project_id) == 'indexing':
        if time.monotonic() > deadline:
            return False
        await asyncio.sleep(_POLL_SEC)
    return True


async def _reindex_source(pm, project_id: str, source_id: str, wait: str,
                          timeout: int, started: float, deadline: float):
    """Запускает штатную переиндексацию источника."""
    no_wait = wait in ('0', 'false', 'no', '')
    while True:
        if not no_wait and not await _wait_idle(pm, project_id, deadline):
            return JSONResponse({'status': 'busy', 'project_id': project_id, 'source_id': source_id,
                                 'detail': 'Проект всё ещё индексируется'}, status_code=409)
        ensure = getattr(pm, 'ensure_source_xml_path', None)
        if ensure is not None:
            try:
                ensure(project_id, source_id)
            except (RegistryWriteBlocked, TimeoutError) as e:
                raise HTTPException(409, REGISTRY_WRITE_BLOCKED_TEXT) from e
            except DeltaBusy:
                # Занятый источник — единый отказ 409 (R6), тот же текст.
                raise HTTPException(409, SOURCE_BUSY_TEXT) from None
            except DeltaError as e:
                raise HTTPException(409, f'Выгрузка недоступна для переиндексации: {e}') from e
        result = pm.reindex_async(project_id, source_id=source_id)
        if result['status'] != 'already_running':
            break
        if time.monotonic() >= deadline:
            return JSONResponse({'status': 'busy', 'project_id': project_id, 'source_id': source_id,
                                 'detail': 'Переиндексация уже выполняется'}, status_code=409)
        await asyncio.sleep(min(_POLL_SEC, max(0, deadline - time.monotonic())))
    if result['status'] == 'error':
        if result.get('error') == REGISTRY_WRITE_BLOCKED_TEXT:
            raise HTTPException(409, REGISTRY_WRITE_BLOCKED_TEXT)
        if result.get('error') == SOURCE_BUSY_TEXT:
            # Занятый источник — не ошибка сервера, тот же отказ 409 (R6).
            raise HTTPException(409, SOURCE_BUSY_TEXT)
        raise HTTPException(500, f"Не удалось начать переиндексацию: {result.get('error', '')}")
    body = {'project_id': project_id, 'source_id': source_id}
    if no_wait:
        return JSONResponse({**body, 'status': 'started'}, status_code=202)
    if not await _wait_idle(pm, project_id, deadline):
        return JSONResponse({**body, 'status': 'running',
                             'detail': f'Индексация ещё идёт после {timeout} с; проверьте состояние: '
                                       f'GET /api/projects/{project_id}/status'}, status_code=202)
    project = pm.get_project(project_id)
    body.update(status=project.status, duration_sec=round(time.monotonic() - started, 1))
    stats = project.index_stats
    if stats is not None:
        body['index'] = {k: getattr(stats, k, 0) for k in
                         ('total_objects', 'total_modules', 'total_procedures', 'total_calls')}
    if project.status != 'ready':
        body['detail'] = 'Переиндексация завершилась с ошибкой; подробности доступны в статусе проекта'
        return JSONResponse(body, status_code=500)
    return JSONResponse(body)


def _canonical_source_id(project, source_id: str, project_id: str, strict: bool = True) -> str:
    """ID источника так, как он записан в проекте. Создание источника сравнивает имена без учёта
    регистра (casefold), значит и обновление — так же: иначе «доработки_отдела», добавленное вручную,
    робот с «Доработки_Отдела» не обновит (404), а новый источник с тем же именем не создать."""
    found = next((s for s in project.sources if s.id == source_id), None) \
        or next((s for s in project.sources if s.id.casefold() == source_id.casefold()), None)
    if found is None:
        if not strict:
            return source_id        # решает ядро (свой KeyError → 404)
        raise HTTPException(404, f"Источник «{source_id}» не найден в проекте «{project_id}»")
    return found.id


@router.post("/api/projects/{project_id}/sources/{source_id}/refresh",
             dependencies=[Depends(registry_writable)])
async def refresh_source(
    project_id: str,
    source_id: str,
    xml_archive: UploadFile | None = File(None),
    wait: str = Form('1'),
    timeout: int = Form(3600),
):
    """Обновить выгрузку при необходимости и запустить штатную переиндексацию."""
    pm = get_pm()
    try:
        project = pm.get_project(project_id)
    except KeyError:
        raise HTTPException(404, f"Проект «{project_id}» не найден")
    source_id = _canonical_source_id(project, source_id, project_id)
    started = time.monotonic()
    deadline = started + max(1, timeout)
    if xml_archive is not None and xml_archive.filename:
        if not await _wait_idle(pm, project_id, deadline):
            return JSONResponse({'status': 'busy', 'project_id': project_id, 'source_id': source_id,
                                 'detail': 'Проект всё ещё индексируется — выгрузка не заменена'}, status_code=409)
        try:
            await run_in_threadpool(pm.update_source, project_id, source_id,
                                    xml_archive=xml_archive.file,
                                    xml_archive_filename=xml_archive.filename)
        except (RegistryWriteBlocked, TimeoutError) as e:
            raise HTTPException(409, REGISTRY_WRITE_BLOCKED_TEXT) from e
        except DeltaBusy:
            # Единый отказ «источник занят» (R6): тот же текст, без префикса.
            raise HTTPException(409, SOURCE_BUSY_TEXT) from None
        except ReindexInProgressError as e:
            raise HTTPException(409, f'Выгрузка не заменена: {e}') from e
        except (ValueError, KeyError) as e:
            raise HTTPException(400, f'Выгрузка не заменена: {e}') from e
    elif wait in ('0', 'false', 'no', '') and not await _wait_idle(pm, project_id, deadline):
        return JSONResponse({'status': 'busy', 'project_id': project_id, 'source_id': source_id,
                             'detail': 'Проект всё ещё индексируется'}, status_code=409)
    return await _reindex_source(pm, project_id, source_id, wait, timeout, started, deadline)


@router.get('/api/projects/{project_id}/sources/{source_id}/manifest',
            dependencies=[Depends(project_read_lease)])
async def source_manifest(project_id: str, source_id: str):
    """Версия и хеши файлов выгрузки; вычисление не запускает переиндексацию."""
    pm = get_pm()
    try:
        source_id = _canonical_source_id(pm.get_project(project_id), source_id, project_id, strict=False)
    except KeyError:
        raise HTTPException(404, f"Проект «{project_id}» не найден") from None
    try:
        return await run_in_threadpool(pm.source_file_manifest, project_id, source_id)
    except KeyError as e:
        raise HTTPException(404, str(e)) from e
    except ReindexInProgressError as e:
        raise HTTPException(409, f"Манифест временно недоступен: {e}") from e
    except DeltaError as e:
        raise HTTPException(409, str(e)) from e


@router.post('/api/projects/{project_id}/sources/{source_id}/delta',
             dependencies=[Depends(registry_writable)])
async def refresh_source_delta(request: Request, project_id: str, source_id: str):
    """Принимает ограниченный multipart и передаёт разницу штатному refresh."""
    max_body = int(os.environ.get('ARIADNA_DELTA_MAX_BODY', str(34 * 1024**3)))
    try:
        length = int(request.headers.get('content-length', ''))
    except ValueError:
        raise HTTPException(411, 'Для архива разницы нужен Content-Length') from None
    if length > max_body:
        raise HTTPException(413, 'Размер запроса превышает лимит')
    try:
        # Starlette применяет max_part_size к обычным текстовым multipart-
        # частям; файловый ZIP продолжает ограничиваться max_body и ниже.
        form = await request.form(max_files=1, max_fields=6, max_part_size=_MAX_MANIFEST_TEXT)
    except Exception as e:
        detail = getattr(e, 'detail', '')
        if 'maximum size' in (str(e) + str(detail)).lower() or 'max_part_size' in str(e).lower():
            raise HTTPException(413, 'Целевой манифест превышает лимит размера') from e
        raise HTTPException(400, f'Некорректная форма разницы: {e}') from e
    archive = form.get('delta_archive')
    if archive is None or not hasattr(archive, 'file') or not hasattr(archive, 'filename'):
        raise HTTPException(400, 'Не передан delta_archive')
    manifest_text = form.get('target_manifest', '')
    if not isinstance(manifest_text, str) or len(manifest_text.encode('utf-8')) > _MAX_MANIFEST_TEXT:
        raise HTTPException(413, 'Целевой манифест превышает лимит размера')
    try:
        timeout = int(form.get('timeout', 3600))
    except (ValueError, TypeError):
        raise HTTPException(400, 'Некорректный timeout') from None
    pm = get_pm()
    try:
        project = pm.get_project(project_id)
    except KeyError:
        raise HTTPException(404, f"Проект «{project_id}» не найден") from None
    source_id = _canonical_source_id(project, source_id, project_id)
    started = time.monotonic()
    deadline = started + max(1, timeout)
    if str(form.get('wait', '1')) not in ('0', 'false', 'no', '') and not await _wait_idle(pm, project_id, deadline):
        return JSONResponse({'status': 'busy', 'project_id': project_id, 'source_id': source_id,
                             'detail': 'Проект всё ещё индексируется — разница не применена'}, status_code=409)
    try:
        target = parse_manifest_json(str(manifest_text))
        archive.file.seek(0, 2)
        if archive.file.tell() > max_body:
            raise DeltaError('Размер архива превышает лимит')
        archive.file.seek(0)
        await run_in_threadpool(pm.apply_source_delta, project_id, source_id, archive.file,
                                str(form.get('base_version', '')), target)
    except DeltaConflict as e:
        raise HTTPException(409, str(e)) from e
    except DeltaBusy:
        # Единый отказ «источник занят» (R6): тот же текст, без префикса.
        raise HTTPException(409, SOURCE_BUSY_TEXT) from None
    except ReindexInProgressError as e:
        raise HTTPException(409, f'Разница не применена: {e}') from e
    except (RegistryWriteBlocked, TimeoutError) as e:
        raise HTTPException(409, REGISTRY_WRITE_BLOCKED_TEXT) from e
    except (DeltaError, ValueError, KeyError, json.JSONDecodeError) as e:
        raise HTTPException(400, f'Разница не применена: {e}') from e
    if str(form.get('reindex', '1')) in ('0', 'false', 'no'):
        # Только применить: робот передаёт все источники и в конце запускает одну
        # переиндексацию проекта (POST /api/projects/<id>/reindex) — вместо
        # переиндексации после каждого источника.
        await run_in_threadpool(pm.mark_pending_reindex, project_id)
        return JSONResponse({'project_id': project_id, 'source_id': source_id, 'status': 'applied',
                             'duration_sec': round(time.monotonic() - started, 1)})
    return await _reindex_source(pm, project_id, source_id, str(form.get('wait', '1')),
                                 timeout, started, deadline)


# Источники-расширения создаёт сам робот выгрузки (токен проекта, роль user):
# расширения базы он находит при выгрузке (-AllExtensions). Основная
# конфигурация и проекты по-прежнему создаются только администратором.
_MAX_EXTENSION_SOURCES = int(os.environ.get('ARIADNA_MAX_EXTENSION_SOURCES', '200'))
_MAX_LABEL = 200


def extension_source_id(name: str) -> str:
    """Источник для расширения по его имени — то же правило, что у робота (Get-SourceId в
    scripts/update_from_infobase.ps1): само имя, если влезает в 64 байта UTF-8; иначе начало имени
    до 57 байт + «_» + 6 знаков SHA-256 полного имени."""
    if len(name.encode('utf-8')) <= 64:
        return name
    prefix = ''
    for c in name:
        if len((prefix + c).encode('utf-8')) > 57:
            break
        prefix += c
    return f"{prefix}_{hashlib.sha256(name.encode('utf-8')).hexdigest()[:6]}"


async def _ensure_extension(pm, project, source_id: str, label: str) -> tuple[str, bool]:
    """(id источника как записан в проекте, создан ли сейчас). Имя сравнивается без учёта регистра.
    Источник с тем же именем, но основная конфигурация — 409."""
    def existing(p):
        found = next((s for s in p.sources if s.id.casefold() == source_id.casefold()), None)
        if found is not None and (found.source_type or 'main') != 'extension':
            raise HTTPException(409, f"Источник «{found.id}» есть, но это не расширение")
        return found

    found = existing(project)
    if found is not None:
        return found.id, False
    if sum(1 for s in project.sources if s.source_type == 'extension') >= _MAX_EXTENSION_SOURCES:
        raise HTTPException(409, f'В проекте уже {_MAX_EXTENSION_SOURCES} расширений — предел')
    text = ' '.join((label or '').split())[:_MAX_LABEL] or source_id
    try:
        source = await run_in_threadpool(pm.add_source, project.id, source_id, text, source_type='extension')
    except (RegistryWriteBlocked, TimeoutError) as e:
        raise HTTPException(409, REGISTRY_WRITE_BLOCKED_TEXT) from e
    except (ValueError, KeyError) as e:
        # Параллельный запуск успел создать тот же источник — это не ошибка.
        found = existing(pm.get_project(project.id))
        if found is not None:
            return found.id, False
        raise HTTPException(400, str(e)) from e
    return source.id, True


@router.post('/api/projects/{project_id}/sources/{source_id}/extension',
             dependencies=[Depends(registry_writable)])
async def ensure_extension_source(project_id: str, source_id: str, label: str = Form('')):
    """Создать источник-расширение, если его нет. 201 — создан, 200 — уже был.

    Источник с тем же именем, но другого типа (основная конфигурация) — 409:
    робот не должен подменять основную конфигурацию расширением."""
    pm = get_pm()
    try:
        project = pm.get_project(project_id)
    except KeyError:
        raise HTTPException(404, f"Проект «{project_id}» не найден") from None
    sid, created = await _ensure_extension(pm, project, source_id, label)
    return JSONResponse({'project_id': project.id, 'source_id': sid, 'created': created},
                        status_code=201 if created else 200)


@router.post('/api/projects/{project_id}/extensions', dependencies=[Depends(registry_writable)])
async def add_extension_from_archive(
    project_id: str,
    xml_archive: UploadFile = File(...),
    wait: str = Form('0'),
    timeout: int = Form(3600),
):
    """Расширение одним архивом выгрузки: имя берётся из Configuration.xml архива, источник —
    по правилу робота (extension_source_id); нет такого — создаётся, есть — выгрузка заменяется.
    Дальше — как refresh. Ответ дополнен полями name и created."""
    pm = get_pm()
    try:
        project = pm.get_project(project_id)
    except KeyError:
        raise HTTPException(404, f"Проект «{project_id}» не найден") from None
    try:
        raw = await run_in_threadpool(read_root_file, xml_archive.file, xml_archive.filename or '',
                                      'Configuration.xml')
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    if raw is None:
        raise HTTPException(400, 'В корне архива нет Configuration.xml: выгрузите расширение в файлы '
                                 'и упакуйте содержимое папки выгрузки, а не саму папку')
    try:
        name, synonym, is_extension = extension_identity(raw)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    if not is_extension:
        raise HTTPException(400, f'«{name}» — основная конфигурация, а не расширение')
    sid, created = await _ensure_extension(pm, project, extension_source_id(name), synonym or name)
    try:
        response = await refresh_source(project.id, sid, xml_archive, wait, timeout)
    except HTTPException:
        if created:     # архив не принят — пустой источник, созданный этим вызовом, не оставлять
            try:
                await run_in_threadpool(pm.remove_source, project.id, sid)
            except Exception:
                logger.exception('Не удалось убрать источник %s после неудачной загрузки', sid)
        raise
    try:
        body = json.loads(response.body)
    except ValueError:
        return response
    body.update({'source_id': sid, 'name': name, 'created': created})
    return JSONResponse(body, status_code=response.status_code)


@router.post('/api/projects/{project_id}/extensions/prune', dependencies=[Depends(registry_writable)])
async def prune_extensions(project_id: str, keep: str = Form('')):
    """Убрать расширения, которых больше нет в базе. keep — идентификаторы источников-расширений
    через запятую: все расширения базы из выгрузки «все расширения» (активные и нет). Остальные
    источники-расширения проекта удаляются; основная конфигурация не трогается никогда.
    Пустой список при имеющихся расширениях — 409: так выглядит сбой выгрузки, а не удаление всех."""
    pm = get_pm()
    try:
        project = pm.get_project(project_id)
    except KeyError:
        raise HTTPException(404, f"Проект «{project_id}» не найден") from None
    wanted = {part.strip() for part in keep.split(',') if part.strip()}
    extensions = [s for s in project.sources if (s.source_type or 'main') == 'extension']
    gone = [s for s in extensions if s.id not in wanted]
    if extensions and not wanted:
        raise HTTPException(409, 'Список расширений базы пуст — удаление пропущено: похоже на сбой выгрузки')
    removed = []
    for source in gone:
        try:
            await run_in_threadpool(pm.remove_source, project.id, source.id)
        except ReindexInProgressError as e:
            raise HTTPException(409, str(e)) from e
        except KeyError:
            continue
        removed.append({'id': source.id, 'label': source.label})
        logger.info('Проект %s: удалено расширение %s — его больше нет в базе', project.id, source.id)
    return JSONResponse({'project_id': project.id, 'removed': removed})


@router.get('/api/projects/{project_id}/sources', dependencies=[Depends(project_read_lease)])
async def project_sources(project_id: str):
    """Части проекта (основная конфигурация, расширения): тип, когда индексировалась,
    сколько объектов и модулей в индексе — для кабинета клиента и робота."""
    pm = get_pm()
    try:
        project = pm.get_project(project_id)
    except KeyError:
        raise HTTPException(404, f"Проект «{project_id}» не найден") from None

    def counts() -> dict:
        result: dict = {}
        try:
            with pm.read_lease(project.id) as db:
                conn = db.read_conn()
                for table, key in (('metadata_objects', 'objects'), ('modules', 'modules')):
                    for row in conn.execute(f'SELECT source_id, COUNT(*) FROM {table} GROUP BY source_id'):
                        result.setdefault(row[0], {})[key] = row[1]
                for row in conn.execute('SELECT id, indexed_at FROM sources'):
                    result.setdefault(row[0], {})['indexed_at'] = row[1] or ''
        except Exception:
            return {}
        return result

    stats = await run_in_threadpool(counts)
    sources = []
    for s in project.sources:
        own = stats.get(s.id, {})
        sources.append({'id': s.id, 'label': s.label, 'source_type': s.source_type or 'main',
                        'indexed_at': own.get('indexed_at') or s.indexed_at or '',
                        'has_dump': bool(s.xml_path), 'objects': own.get('objects', 0),
                        'modules': own.get('modules', 0)})
    return JSONResponse({'project_id': project.id, 'status': project.status, 'sources': sources})
