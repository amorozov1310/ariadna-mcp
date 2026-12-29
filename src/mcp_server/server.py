"""
MCP server (mcp SDK 2.x, Этап 6 IMPROVEMENT_PLAN.md): registers one typed
wrapper function per tool with MCPServer (formerly FastMCP in SDK 1.x —
the low-level Server's list_tools()/call_tool() decorators are gone in
2.x, see https://py.sdk.modelcontextprotocol.io/v2/migration/).

Each wrapper just assembles an args dict and delegates to
tools.execute_tool() — the actual dispatch/formatting logic, kept
transport-agnostic there so it's unit-testable without the SDK.
"""

import logging
from typing import Annotated, Literal

logger = logging.getLogger('ariadna')

try:
    from mcp.server.mcpserver import Context, MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.types import CallToolResult, TextContent, ToolAnnotations
    from pydantic import BaseModel, Field
    HAS_MCP = True
except ImportError:
    HAS_MCP = False
    logger.warning("MCP SDK not installed. MCP server will not be available.")

from .. import __version__
from ..core.project_manager import PROJECT_GONE, PROJECT_GONE_MESSAGE, ProjectManager
from . import semantic_search
from .tools import execute_tool, is_error_text, semantic_search_payload

_PID = "ID проекта (необязательно, если в реестре только один проект)"
_SID = "ID источника (пусто = все источники)"
_LIMIT = "Макс. результатов на страницу (не больше 500; дальше — через offset)"
_LIB = ("Встроенная библиотека: имя (СтандартныеПодсистемы), краткое имя (суффикс модуля ОбновлениеИнформационнойБазы…) или корневая подсистема — "
        "только её объекты; none — без кода библиотек (модули *Переопределяемый остаются). "
        "Список библиотек и версии — get_index_status")
_OFFSET = "Пропустить первые N результатов (пагинация, см. offset= в подсказке 'use offset=N for more')"

_READ_ONLY = ToolAnnotations(readOnlyHint=True)
_MODULE = ("Имя модуля: полное (ОбщийМодуль.ОбщегоНазначения.Модуль, "
           "Документ.РеализацияТоваровУслуг.МодульОбъекта), короткое имя общего модуля "
           "(ОбщегоНазначения) или часть имени; регистр не важен. Точное совпадение "
           "выигрывает у частичного — полное имя берите из вывода search_procedures")

INSTRUCTIONS = """\
Ариадна — индекс конфигураций 1С:Предприятие (метаданные + код BSL) с графом вызовов.
Типичный вызов — доли секунды, и он экономит контекст: не читайте файлы выгрузки напрямую, пока
вопрос решается инструментами.

Проект. Все инструменты, кроме list_projects и platform_help, работают в рамках проекта. Если проектов
несколько, project_id обязателен — узнайте его через list_projects. Проект = основная
конфигурация + расширения (источники, list_sources); source_id сужает выдачу до одного.

Типовой порядок:
- синтаксис методов, функций и типов платформы: platform_help (project_id выбирает версию проекта);
- как пользователю что-то сделать или настроить в программе: config_help (встроенная справка);
- объект конфигурации: search_metadata → get_object_details(full_name из выдачи);
- «где используется справочник/документ как тип реквизита»: find_references;
- процедура: search_procedures → get_procedure_context (объявление, описание, кто вызывает
  и что вызывает — одним вызовом) → get_procedure_code (module_name, procedure_name из выдачи);
  структура модуля без чтения кода — get_module_outline;
- какой метод вызвать из своего кода: search_procedures(api_only=true) — без служебных
  и устаревших методов;
- «кто вызывает / что вызывает»: get_call_tree (direction=up/down); передавайте
  module_name, если имя процедуры встречается в нескольких модулях;
- текст внутри кода (запросы, присваивания, строки, комментарии): search_code;
- процедура по описанию своими словами («где считается себестоимость»):
  semantic_search_code → get_procedure_code;
- где лежат данные («сколько должны пайщикам»): search_metadata словами, которыми
  такие объекты называют в 1С, без «сколько/где»: «взаиморасчеты аренда земельных
  долей», «приплод животных», «текущая позиция основного средства»; показатель
  («расход горючего», «себестоимость») — search_attributes, это реквизит или ресурс.
  Пусто или мимо — переформулируйте синонимами и повторите; когда нашли, а пользователь
  называл объект иначе, — add_glossary_term (слова пользователя → объект), и в следующий
  раз поиск найдёт его сразу; дальше get_object_details:
  у регистра там вид, периодичность и готовое обращение для запроса (.Остатки(&Период),
  .СрезПоследних, поля «РесурсОстаток»), у документа — регистры его движений;
- «что доработано относительно типовой», «правлена ли эта процедура»: diff_from_base
  (сводка → object_name → module_name + procedure_name), если у проекта задана база.
- «что сломано», «проверь код перед выкладкой»: find_broken_calls — вызовы методов, которых
  нет в модуле или которые не экспортные (упадут «Метод объекта не обнаружен»).
- написали или исправили код — проверьте его до выдачи: check_code(code, module_name).
- ошибки и опасные приёмы в своих доработках и расширениях, без типового кода: check_changes.
- Вызовы платформы, режим совместимости и клиентский контекст проверяет check_platform_calls.
- обновление на новый релиз: update_conflicts(release_project=проект с новой типовой) —
  где доработки пересекаются с изменениями релиза, и обе правки процедуры.

Имена — как в конфигураторе, RU или EN (Справочник == Catalog), регистр не важен.
Выдача постраничная: строка «use offset=N for more» означает, что есть продолжение.
reindex не блокирует — прогресс в get_index_status. remove_source необратим и без
confirm=true только показывает, что будет удалено."""


if HAS_MCP:
    class SemanticItem(BaseModel):
        """Процедура в выдаче semantic_search_code."""
        rank: int = Field(description='Место в выдаче с 1 (с учётом offset)')
        entity_id: str = Field(description='Устойчивый идентификатор процедуры (не меняется при переиндексации)')
        source_id: str
        kind: str = Field(description='procedure | function')
        module_name: str
        procedure_name: str
        is_export: bool
        relative_path: str = Field(description='Файл модуля относительно корня выгрузки источника')
        start_line: int = Field(description='Первая строка процедуры')
        end_line: int = Field(description='Последняя строка процедуры')
        match_start_line: int = Field(description='Начало найденного фрагмента')
        match_end_line: int = Field(description='Конец найденного фрагмента')
        content_hash: str = Field(description='Отпечаток карточки процедуры (sha256)')
        match_methods: list[str] = Field(description='Как найдено: exact_name — имя равно запросу, fts — по тексту карточки, glossary — по словарю проекта')
        evidence_kind: str = Field(description='source_excerpt — фрагмент кода из индекса, card_header — заголовок карточки')
        snippet: str = Field(description='Строка кода рядом с совпадением')
        snippet_line: int
        library: str = Field(default='', description='Встроенная библиотека объекта модуля (СтандартныеПодсистемы и т. п., краткое имя), пусто — не библиотечный код')
        library_role: str = Field(default='', description='override — модуль *Переопределяемый библиотеки (точка переопределения)')
        api_level: str = Field(default='', description='Назначение экспортного метода по областям модуля: api — программный интерфейс, subsystem — для других подсистем, deprecated — устаревший, internal — служебный; пусто — не размечено')

    class Freshness(BaseModel):
        index_state: str = Field(description='ready | indexing | error | empty')
        indexed_at: str
        card_format: int = Field(description='Версия формата карточек процедур')

    class SemanticSearchResult(BaseModel):
        """Ответ semantic_search_code (docs/adr/0002-semantic-search-code.md)."""
        schema_version: str
        project_id: str
        query: str
        search_mode: str = Field(description='lexical | hybrid | vector — фактический режим поиска')
        mode_reason: str
        freshness: Freshness
        items: list[SemanticItem]
        offset: int
        limit: int
        has_more: bool
        next_offset: int | None
        warnings: list[str]


def create_mcp_server(pm: ProjectManager) -> 'MCPServer | None':
    """Create and configure the MCP server with all tools."""
    if not HAS_MCP:
        return None

    mcp = MCPServer("ariadna", title="Ариадна", instructions=INSTRUCTIONS,
                    version=__version__)
    from ..auth import TokenStore
    tokens = getattr(pm, 'token_store', None) or TokenStore(pm.data_dir)

    def _require_admin(ctx, action: str) -> None:
        """Командный сервер (есть токены): действие — только для роли admin.
        Пользователь — из scope, его кладёт MCPAuthMiddleware после проверки
        токена (заголовкам клиента как таковым не доверяем)."""
        if not tokens.enabled():
            return
        request = getattr(ctx.request_context, 'request', None)
        user = (getattr(request, 'scope', None) or {}).get('ariadna_user')
        if user is None or user.role != 'admin':
            raise ToolError(f'{action} — только для администратора (роль admin)')

    def _scope(ctx) -> frozenset[str] | None:
        """Проекты, доступные токену этого запроса (None — все). Пользователя
        кладёт в scope MCPAuthMiddleware; без авторизации — без ограничений."""
        request = getattr(ctx.request_context, 'request', None)
        user = (getattr(request, 'scope', None) or {}).get('ariadna_user')
        return user.allowed_projects() if user is not None else None

    def _count(ctx) -> None:
        """Учесть вызов инструмента за токеном запроса (src/token_usage.py)."""
        scope = getattr(getattr(ctx.request_context, 'request', None), 'scope', None) or {}
        user, usage = scope.get('ariadna_user'), scope.get('ariadna_usage')
        if user is not None and usage is not None:
            usage.record(user.id, scope)

    def run(ctx, name: str, **kwargs) -> str:
        # Ошибка инструмента уходит клиенту с isError=true — как и ошибки
        # валидации аргументов из SDK, а не обычным текстом. execute_tool
        # по-прежнему возвращает строку «Error: …» (её так и проверяют тесты);
        # превращение в ToolError — только здесь. SDK сам начинает текст с
        # «Error executing tool <имя>: », поэтому наш префикс «Error:» снимается.
        _count(ctx)
        try:
            text = execute_tool(pm, name, kwargs, allowed_projects=_scope(ctx))
        except PROJECT_GONE:
            # Проект удалили, пока шёл запрос (delete_project под нагрузкой) —
            # штатно: одна строка в лог без трассировки и без пути индекса.
            logger.info("Инструмент %s: проект удалён во время запроса", name)
            raise ToolError(PROJECT_GONE_MESSAGE) from None
        except Exception as e:
            logger.exception("Инструмент %s упал", name)
            raise ToolError(str(e)) from e
        if is_error_text(text):
            # Ожидаемая ошибка (проект не найден и т.п.) — без трассировки.
            raise ToolError(text.removeprefix('Error:').strip())
        return text

    @mcp.tool(description="Синтаксис и описание типов, методов, конструкторов и функций платформы "
                          "1С и языка запросов. Приоритет версии: version, настройка проекта, "
                          "новейшая загруженная справка.", annotations=_READ_ONLY)
    def platform_help(
        ctx: Context,
        query: Annotated[str, Field(description="Имя, Тип.Метод, Новый Тип или слова для поиска")],
        kind: Annotated[str | None, Field(description="type, method, property, event, ctor, function, "
                                                      "global_property или query")] = None,
        version: Annotated[str | None, Field(description="Полная версия платформы, например 8.3.27.2170")] = None,
        project_id: Annotated[str | None, Field(description="Проект для выбора версии справки и режима совместимости")] = None,
        limit: Annotated[int, Field(description=_LIMIT)] = 10,
        offset: Annotated[int, Field(description=_OFFSET)] = 0,
    ) -> str:
        return run(ctx, 'platform_help', query=query, kind=kind, version=version, project_id=project_id,
                   limit=limit, offset=offset)

    # ── Project / index ──

    @mcp.tool(
        description="Список всех проектов 1С с id, названием, статусом и статистикой. "
                     "Не требует project_id — вызывай первым, если id проекта неизвестен.",
        annotations=_READ_ONLY,
    )
    def list_projects(ctx: Context) -> str:
        return run(ctx, 'list_projects')

    @mcp.tool(
        description="Список источников данных проекта (основная конфигурация + расширения) "
                     "с версией конфигурации и временем последней индексации; под источником — "
                     "встроенные библиотеки с версиями (СтандартныеПодсистемы и др.).",
        annotations=_READ_ONLY,
    )
    def list_sources(
        ctx: Context,
        project_id: Annotated[str | None, Field(description=_PID)] = None,
    ) -> str:
        return run(ctx, 'list_sources', project_id=project_id)

    @mcp.tool(
        description="Статистика индекса проекта: количество объектов, реквизитов, модулей, "
                     "процедур; статус (включая прогресс фоновой переиндексации); встроенные библиотеки "
                     "с версиями — по ним видно, например, версию стандартных подсистем в базе.",
        annotations=_READ_ONLY,
    )
    def get_index_status(
        ctx: Context,
        project_id: Annotated[str | None, Field(description=_PID)] = None,
    ) -> str:
        return run(ctx, 'get_index_status', project_id=project_id)

    @mcp.tool(
        description="Запустить переиндексацию проекта (всех источников или одного). "
                     "Возвращается немедленно — индексация идёт в фоне; прогресс и "
                     "завершение отслеживай через get_index_status.",
    )
    def reindex(
        ctx: Context,
        project_id: Annotated[str | None, Field(description=_PID)] = None,
        source_id: Annotated[str | None, Field(description="ID источника (пусто = все)")] = None,
    ) -> str:
        return run(ctx, 'reindex', project_id=project_id, source_id=source_id)

    @mcp.tool(
        description="Записать в словарь проекта, какими словами пользователи называют объект, "
                     "реквизит или процедуру: «пайщики, долги пайщикам» → "
                     "РегистрНакопления.ВзаиморасчетыПоАренде. Дальше search_metadata, "
                     "search_attributes и semantic_search_code находят цель по этим словам "
                     "первой, с пометкой «словарь». Записывай, когда выяснил, что пользователь "
                     "называет объект не так, как он назван в конфигурации. Цель — полное имя "
                     "из выдачи поиска (проверяется по индексу); термины добавляются к "
                     "прежним; словарь хранится вне индекса и переживает переиндексацию.",
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True),
    )
    def add_glossary_term(
        ctx: Context,
        target: Annotated[str, Field(description="Полное имя: Справочник.X, РегистрНакопления.X.Сумма (реквизит), ОбщийМодуль.X.Модуль.Процедура")],
        terms: Annotated[str, Field(description="Слова пользователей через запятую: «пайщики, долги пайщикам»")],
        project_id: Annotated[str | None, Field(description=_PID)] = None,
        note: Annotated[str, Field(description="Пояснение: что это и когда так говорят (необязательно)")] = '',
    ) -> str:
        return run(ctx, 'add_glossary_term', project_id=project_id, target=target, terms=terms, note=note)

    @mcp.tool(
        description="Записи словаря проекта: слова пользователей → объекты, реквизиты, процедуры "
                     "(id, цель, термины, примечание, кто и когда записал). query — только "
                     "записи, чьи термины есть в запросе.",
        annotations=_READ_ONLY,
    )
    def list_glossary(
        ctx: Context,
        project_id: Annotated[str | None, Field(description=_PID)] = None,
        query: Annotated[str | None, Field(description="Слова для отбора записей (необязательно)")] = None,
        limit: Annotated[int, Field(description=_LIMIT)] = 50,
        offset: Annotated[int, Field(description=_OFFSET)] = 0,
    ) -> str:
        return run(ctx, 'list_glossary', project_id=project_id, query=query, limit=limit, offset=offset)

    @mcp.tool(
        description="Удалить запись из словаря проекта по id (id — в list_glossary). Для "
                     "ошибочной записи; чтобы добавить термины, удалять не нужно — "
                     "add_glossary_term дописывает.",
        annotations=ToolAnnotations(destructiveHint=True),
    )
    def remove_glossary_term(
        ctx: Context,
        entry_id: Annotated[str, Field(description="id записи из list_glossary")],
        project_id: Annotated[str | None, Field(description=_PID)] = None,
    ) -> str:
        return run(ctx, 'remove_glossary_term', project_id=project_id, entry_id=entry_id)

    @mcp.tool(
        description="Удалить источник из проекта — файлы на диске И данные в индексе. "
                     "Деструктивно и необратимо: без confirm=true ничего не удаляет, а "
                     "возвращает сводку того, что было бы удалено (кол-во объектов, "
                     "процедур и т.д.) — повтори вызов с confirm=true, чтобы выполнить.",
        annotations=ToolAnnotations(destructiveHint=True),
    )
    def remove_source(
        source_id: Annotated[str, Field(description="ID источника для удаления")],
        ctx: Context,
        project_id: Annotated[str | None, Field(description=_PID)] = None,
        confirm: Annotated[bool, Field(description="Подтверждение удаления — без true ничего не удаляется")] = False,
    ) -> str:
        if confirm:
            _require_admin(ctx, 'Удаление источника')
        return run(ctx, 'remove_source', project_id=project_id, source_id=source_id, confirm=confirm)

    # ── Metadata search ──

    @mcp.tool(
        description="Первый шаг при любом вопросе про объект конфигурации (справочник, "
                     "документ, регистр...) и про то, где лежат данные: по имени или своими "
                     "словами («сколько товаров на складах», «долг по аренде») — объект с "
                     "таким именем первым, дальше по синониму и реквизитам, формы слов "
                     "совпадают. Фильтр по типу: kind (RU или EN: Справочник == Catalog).",
        annotations=_READ_ONLY,
    )
    def search_metadata(
        ctx: Context,
        query: Annotated[str, Field(description="Поисковый запрос")],
        project_id: Annotated[str | None, Field(description=_PID)] = None,
        kind: Annotated[str | None, Field(description="Фильтр: Справочник, Документ, РегистрСведений... (RU или EN)")] = None,
        source_id: Annotated[str | None, Field(description=_SID)] = None,
        limit: Annotated[int, Field(description=_LIMIT)] = 20,
        offset: Annotated[int, Field(description=_OFFSET)] = 0,
        library: Annotated[str | None, Field(description=_LIB)] = None,
    ) -> str:
        return run(ctx, 'search_metadata', project_id=project_id, query=query, kind=kind,
                    source_id=source_id, limit=limit, offset=offset, library=library)

    @mcp.tool(
        description="Полная карточка объекта: реквизиты с типами, табличные части, формы, "
                     "флаги общего модуля; у регистра — вид, периодичность и как обратиться к "
                     "нему в запросе (виртуальные таблицы, поля «РесурсОстаток»), какие документы "
                     "делают по нему движения; у документа — по каким регистрам. "
                     "detail=\"brief\" (по умолчанию) — счётчики + первые "
                     "30 реквизитов + список табличных частей без состава (экономит токены); "
                     "detail=\"full\" — всё целиком. При наличии в нескольких источниках "
                     "возвращает первое совпадение и список остальных.",
        annotations=_READ_ONLY,
    )
    def get_object_details(
        ctx: Context,
        full_name: Annotated[str, Field(description="Полное имя: Справочник.Номенклатура")],
        project_id: Annotated[str | None, Field(description=_PID)] = None,
        source_id: Annotated[str | None, Field(description="ID источника (опционально — если объект есть в нескольких источниках)")] = None,
        detail: Annotated[str, Field(description='"brief" (по умолчанию) или "full"')] = 'brief',
    ) -> str:
        return run(ctx, 'get_object_details', project_id=project_id, full_name=full_name,
                    source_id=source_id, detail=detail)

    @mcp.tool(
        description="Поиск реквизитов по имени, синониму или типу, в том числе своими словами "
                     "(«расход горючего по норме»). Находит, где используется "
                     "определённый тип данных (например, все реквизиты типа СправочникСсылка.Контрагенты). "
                     "После реквизитов объектов — реквизиты форм (РеквизитФормы, с заголовком и типом): "
                     "«где на форме показывается X» — Справочник.Поля.Форма.ФормаЭлемента.X.",
        annotations=_READ_ONLY,
    )
    def search_attributes(
        ctx: Context,
        query: Annotated[str, Field(description="Имя реквизита, слова синонима (заголовка) или часть типа")],
        project_id: Annotated[str | None, Field(description=_PID)] = None,
        type_filter: Annotated[str | None, Field(description="Фильтр по типу: СправочникСсылка.Контрагенты")] = None,
        source_id: Annotated[str | None, Field(description=_SID)] = None,
        limit: Annotated[int, Field(description=_LIMIT)] = 30,
        offset: Annotated[int, Field(description=_OFFSET)] = 0,
    ) -> str:
        return run(ctx, 'search_attributes', project_id=project_id, query=query,
                    type_filter=type_filter, source_id=source_id, limit=limit, offset=offset)

    @mcp.tool(
        description="Где объект используется в типах реквизитов ДРУГИХ объектов (обратные "
                     "ссылки на справочник/документ). Для «кто вызывает эту процедуру в коде» "
                     "используй get_call_tree с direction=up.",
        annotations=_READ_ONLY,
    )
    def find_references(
        ctx: Context,
        object_name: Annotated[str, Field(description="Имя объекта без вида: Номенклатура, Контрагенты. Совпадение по подстроке типа — реквизиты ровно этого типа идут первыми")],
        project_id: Annotated[str | None, Field(description=_PID)] = None,
        source_id: Annotated[str | None, Field(description=_SID)] = None,
        limit: Annotated[int, Field(description=_LIMIT)] = 50,
        offset: Annotated[int, Field(description=_OFFSET)] = 0,
        library: Annotated[str | None, Field(description=_LIB)] = None,
    ) -> str:
        return run(ctx, 'find_references', project_id=project_id, object_name=object_name,
                    source_id=source_id, limit=limit, offset=offset, library=library)

    @mcp.tool(
        description="Встроенная справка конфигурации — тексты разработчиков для пользователя: как "
                     "заполнить документ, где включить настройку, что значит поле или кнопка. Ищет "
                     "вопросом по справке объектов и форм; имя страницы из выдачи в query — страница целиком. "
                     "О методах платформы — platform_help.",
        annotations=_READ_ONLY,
    )
    def config_help(
        ctx: Context,
        query: Annotated[str, Field(description="Вопрос своими словами или имя: Документ.АвансовыйОтчет, "
                                                "Справочник.Склады.Форма.ФормаЭлемента")],
        project_id: Annotated[str | None, Field(description=_PID)] = None,
        source_id: Annotated[str | None, Field(description=_SID)] = None,
        limit: Annotated[int, Field(description=_LIMIT)] = 5,
        offset: Annotated[int, Field(description=_OFFSET)] = 0,
    ) -> str:
        return run(ctx, 'config_help', project_id=project_id, query=query, source_id=source_id,
                    limit=limit, offset=offset)

    @mcp.tool(
        description="Сырьё для знаний о базе. kind=Отчет (по умолчанию) — отчёты, у которых есть "
                     "запросы схем компоновки данных: синоним, справка, источники (регистры и документы "
                     "из запросов), отпечаток; include_query=true с full_name — тексты запросов отчёта "
                     "(готовый ответ разработчиков на бизнес-вопрос: регистры, поля, отборы). "
                     "kind=РегистрНакопления / РегистрСведений / РегистрБухгалтерии — регистры и отчёты, "
                     "которые ими пользуются. Отпечаток меняется вместе с объектом — по нему видно, "
                     "что пересобрать после переиндексации.",
        annotations=_READ_ONLY,
    )
    def knowledge_sources(
        ctx: Context,
        project_id: Annotated[str | None, Field(description=_PID)] = None,
        kind: Annotated[str | None, Field(description="Отчет (по умолчанию) или вид регистра (RU или EN)")] = None,
        full_name: Annotated[str | None, Field(description="Один объект: Отчет.ВыручкаПоКлиентам")] = None,
        include_query: Annotated[bool, Field(description="Тексты запросов схем (только вместе с full_name — они большие)")] = False,
        source_id: Annotated[str | None, Field(description=_SID)] = None,
        limit: Annotated[int, Field(description=_LIMIT)] = 50,
        offset: Annotated[int, Field(description=_OFFSET)] = 0,
    ) -> str:
        return run(ctx, 'knowledge_sources', project_id=project_id, kind=kind, full_name=full_name,
                    include_query=include_query and bool(full_name), source_id=source_id,
                    limit=limit, offset=offset)

    @mcp.tool(
        description="Список всех объектов конфигурации, с опциональным фильтром по типу и "
                     "источнику. Для поиска по имени/тексту используй search_metadata — оно точнее.",
        annotations=_READ_ONLY,
    )
    def list_objects(
        ctx: Context,
        project_id: Annotated[str | None, Field(description=_PID)] = None,
        kind: Annotated[str | None, Field(description="Тип: Справочник, Документ, РегистрСведений... (RU или EN)")] = None,
        source_id: Annotated[str | None, Field(description=_SID)] = None,
        limit: Annotated[int, Field(description=_LIMIT)] = 100,
        offset: Annotated[int, Field(description=_OFFSET)] = 0,
    ) -> str:
        return run(ctx, 'list_objects', project_id=project_id, kind=kind,
                    source_id=source_id, limit=limit, offset=offset)

    # ── BSL code analysis ──

    @mcp.tool(
        description="Поиск процедур и функций BSL по части имени (регистр не важен), с фильтром "
                     "по модулю и экспортности. Точные совпадения имени идут первыми. Каждая строка "
                     "выдачи — полное имя модуля и процедуры: передавайте их в get_procedure_code / "
                     "get_call_tree. Для текста ВНУТРИ кода (присваивания, запросы) — search_code. "
                     "Экспортные методы помечены: [программный интерфейс] — можно вызывать из своего кода, "
                     "[служебный], [для других подсистем], [устаревший] — не стоит.",
        annotations=_READ_ONLY,
    )
    def search_procedures(
        ctx: Context,
        query: Annotated[str, Field(description="Имя или часть имени процедуры")],
        project_id: Annotated[str | None, Field(description=_PID)] = None,
        module_filter: Annotated[str | None, Field(description="Часть имени модуля: ОбщегоНазначения, РеализацияТоваровУслуг")] = None,
        export_only: Annotated[bool, Field(description="Только экспортные")] = False,
        source_id: Annotated[str | None, Field(description=_SID)] = None,
        limit: Annotated[int, Field(description=_LIMIT)] = 30,
        offset: Annotated[int, Field(description=_OFFSET)] = 0,
        library: Annotated[str | None, Field(description=_LIB)] = None,
        api_only: Annotated[bool, Field(description="Только программный интерфейс: методы, предназначенные для вызова из другого кода (без служебных и устаревших)")] = False,
    ) -> str:
        return run(ctx, 'search_procedures', project_id=project_id, query=query,
                    module_filter=module_filter, export_only=export_only,
                    source_id=source_id, limit=limit, offset=offset, library=library, api_only=api_only)

    @mcp.tool(
        description="Исходный код одной процедуры/функции с номерами строк. Модуль и имя "
                     "процедуры удобнее всего взять из вывода search_procedures.",
        annotations=_READ_ONLY,
    )
    def get_procedure_code(
        ctx: Context,
        module_name: Annotated[str, Field(description=_MODULE)],
        procedure_name: Annotated[str, Field(description="Имя процедуры или функции (регистр не важен)")],
        project_id: Annotated[str | None, Field(description=_PID)] = None,
        source_id: Annotated[str | None, Field(description="ID источника — если модуль с таким именем есть и в конфигурации, и в расширении")] = None,
    ) -> str:
        return run(ctx, 'get_procedure_code', project_id=project_id,
                    module_name=module_name, procedure_name=procedure_name, source_id=source_id)

    @mcp.tool(
        description="Всё о процедуре одним вызовом, без кода: объявление (параметры, экспорт, "
                     "директива), строки и файл, объект и его синоним, область, комментарий над "
                     "объявлением, кто вызывает (с числом мест вызова) и что вызывает — один "
                     "уровень вверх и вниз. Чтобы понять процедуру и её связи, прежде чем "
                     "читать код; код — get_procedure_code, глубже по цепочке — get_call_tree.",
        annotations=_READ_ONLY,
    )
    def get_procedure_context(
        ctx: Context,
        module_name: Annotated[str, Field(description=_MODULE)],
        procedure_name: Annotated[str, Field(description="Имя процедуры или функции (регистр не важен)")],
        project_id: Annotated[str | None, Field(description=_PID)] = None,
        source_id: Annotated[str | None, Field(description="ID источника — если модуль с таким именем есть и в конфигурации, и в расширении")] = None,
    ) -> str:
        return run(ctx, 'get_procedure_context', project_id=project_id,
                    module_name=module_name, procedure_name=procedure_name, source_id=source_id)

    @mcp.tool(
        description="Что доработано относительно типовой: отличия проекта от его базы — проекта "
                     "с типовой ТОГО ЖЕ релиза (задаётся в Web UI, «Отличия»; в первой строке "
                     "ответа — с чем и какие версии сравниваются). Без "
                     "параметров — сводка и доработанные типовые объекты (больше изменений — "
                     "выше): новые и удалённые реквизиты, формы, изменённые/добавленные "
                     "процедуры по модулям; section=added — новые объекты, removed — удалённые. "
                     "object_name — всё по одному объекту; module_name + procedure_name — diff "
                     "текста процедуры (база → проект). Для обновления на новый релиз и ревью "
                     "доработок: какие типовые процедуры правлены.",
        annotations=_READ_ONLY,
    )
    def diff_from_base(
        ctx: Context,
        project_id: Annotated[str | None, Field(description=_PID)] = None,
        object_name: Annotated[str | None, Field(description="Полное имя объекта (Документ.ЗаказКлиента) или модуля — изменения только по нему")] = None,
        module_name: Annotated[str | None, Field(description="Модуль процедуры (вместе с procedure_name — diff её текста)")] = None,
        procedure_name: Annotated[str | None, Field(description="Процедура: diff текста базы и проекта")] = None,
        section: Annotated[Literal['changed', 'added', 'removed'], Field(description="changed — доработанные типовые объекты, added — новые, removed — удалённые")] = 'changed',
        source_id: Annotated[str | None, Field(description="ID источника (по умолчанию main — основная конфигурация)")] = None,
        limit: Annotated[int, Field(description=_LIMIT)] = 30,
        offset: Annotated[int, Field(description=_OFFSET)] = 0,
    ) -> str:
        return run(ctx, 'diff_from_base', project_id=project_id, object_name=object_name,
                   module_name=module_name, procedure_name=procedure_name, section=section,
                   source_id=source_id, limit=limit, offset=offset)

    @mcp.tool(
        description="Подготовка к обновлению на новый релиз типовой: где доработки проекта "
                     "пересекаются с изменениями релиза — процедуры, которые правили и вы, и "
                     "релиз; правленное вами, но удалённое в релизе; перехваченное в расширениях "
                     "(&Вместо/&После/&Перед), что релиз изменил или удалил; добавленное вами, что "
                     "появилось в релизе с тем же именем; реквизиты объектов, которые меняли оба. "
                     "Три проекта: этот (ваша конфигурация), его база (типовая текущего релиза) и "
                     "новый релиз (типовая, на которую обновляетесь) — он задаётся в Web UI, "
                     "«Отличия», или параметром release_project. module_name + procedure_name — обе "
                     "правки процедуры (ваша и релиза) как diff от базы.",
        annotations=_READ_ONLY,
    )
    def update_conflicts(
        ctx: Context,
        release_project: Annotated[str, Field(description="ID проекта с новым релизом типовой (list_projects); пустая строка — новый релиз из настроек проекта")],
        project_id: Annotated[str | None, Field(description=_PID)] = None,
        object_name: Annotated[str | None, Field(description="Полное имя объекта — пересечения только по нему")] = None,
        module_name: Annotated[str | None, Field(description="Модуль процедуры (вместе с procedure_name — обе правки)")] = None,
        procedure_name: Annotated[str | None, Field(description="Процедура: ваша правка и правка релиза")] = None,
        source_id: Annotated[str | None, Field(description="ID источника (по умолчанию main — основная конфигурация)")] = None,
        limit: Annotated[int, Field(description=_LIMIT)] = 50,
        offset: Annotated[int, Field(description=_OFFSET)] = 0,
    ) -> str:
        return run(ctx, 'update_conflicts', project_id=project_id, release_project=release_project,
                   object_name=object_name, module_name=module_name, procedure_name=procedure_name,
                   source_id=source_id, limit=limit, offset=offset)

    @mcp.tool(
        description="Кто вызывает / что вызывает процедура — дерево вверх (direction=up) или "
                     "вниз (direction=down) по цепочке. Для «где используется реквизит» "
                     "(а не вызов процедуры) используй find_references.",
        annotations=_READ_ONLY,
    )
    def get_call_tree(
        ctx: Context,
        procedure_name: Annotated[str, Field(description="Имя процедуры (регистр не важен)")],
        project_id: Annotated[str | None, Field(description=_PID)] = None,
        module_name: Annotated[str | None, Field(description=_MODULE + ". Без него строятся деревья для всех одноимённых процедур")] = None,
        direction: Annotated[Literal['down', 'up'], Field(description="down (кого вызывает) | up (кто вызывает)")] = 'down',
        depth: Annotated[int, Field(description="Глубина дерева")] = 3,
        source_id: Annotated[str | None, Field(description="ID источника (для фильтрации корня дерева)")] = None,
        max_nodes: Annotated[int, Field(description="Жёсткий лимит узлов на всё дерево — при превышении вывод помечается как усечённый")] = 200,
    ) -> str:
        return run(ctx, 'get_call_tree', project_id=project_id, procedure_name=procedure_name,
                    module_name=module_name, direction=direction, depth=depth,
                    source_id=source_id, max_nodes=max_nodes)

    @mcp.tool(
        description="Поиск строки в исходном тексте BSL-модулей — присваивания, тексты запросов "
                     "(ВЫБРАТЬ...), строковые литералы, комментарии. Ищется подстрока без учёта регистра "
                     "(не регулярное выражение); каждое найденное вхождение — модуль:строка и ±1 строка "
                     "контекста. Просматривается ограниченное число модулей и вхождений на модуль — если "
                     "предел сработал, последняя строка выдачи говорит «выдача ограничена»: тогда сужайте "
                     "поиск через file_pattern или source_id. "
                     "Для поиска процедуры по имени используй search_procedures — точнее и быстрее.",
        annotations=_READ_ONLY,
    )
    def search_code(
        ctx: Context,
        query: Annotated[str, Field(description="Текст для поиска")],
        project_id: Annotated[str | None, Field(description=_PID)] = None,
        file_pattern: Annotated[str | None, Field(description="Часть пути к файлу в выгрузке: CommonModules/, Documents/РеализацияТоваровУслуг")] = None,
        source_id: Annotated[str | None, Field(description=_SID)] = None,
        limit: Annotated[int, Field(description=_LIMIT)] = 30,
        offset: Annotated[int, Field(description=_OFFSET)] = 0,
        library: Annotated[str | None, Field(description=_LIB)] = None,
    ) -> str:
        return run(ctx, 'search_code', project_id=project_id, query=query,
                    file_pattern=file_pattern, source_id=source_id, limit=limit, offset=offset,
                    library=library)

    @mcp.tool(
        description="Поиск процедур по смыслу — вопрос своими словами: «где рассчитывается "
                     "себестоимость», «отправить письмо по почте», «курс валюты на дату». Ищет по "
                     "имени, объекту и его синониму, области, комментарию и коду процедуры; разные "
                     "формы слов совпадают, точное имя процедуры находится первым. Режим поиска — в "
                     "ответе (search_mode; сейчас lexical — ранжирование по тексту, без векторов). "
                     "Дальше — get_procedure_code(module_name, procedure_name) из строки результата. "
                     "Для известного имени быстрее search_procedures, для точной строки в коде — search_code.",
        annotations=_READ_ONLY,
    )
    def semantic_search_code(
        ctx: Context,
        query: Annotated[str, Field(description="Что ищем, своими словами или именем процедуры")],
        project_id: Annotated[str | None, Field(description=_PID)] = None,
        source_id: Annotated[str | None, Field(description=_SID)] = None,
        limit: Annotated[int, Field(description="Макс. результатов на страницу (не больше 50; дальше — через offset)")] = 10,
        offset: Annotated[int, Field(description=_OFFSET)] = 0,
        library: Annotated[str | None, Field(description=_LIB)] = None,
    ) -> Annotated[CallToolResult, SemanticSearchResult]:
        args = dict(project_id=project_id, query=query, source_id=source_id, limit=limit, offset=offset,
                    library=library)
        _count(ctx)
        try:
            data = semantic_search_payload(pm, args, allowed_projects=_scope(ctx))
        except PROJECT_GONE:
            logger.info("Инструмент semantic_search_code: проект удалён во время запроса")
            raise ToolError(PROJECT_GONE_MESSAGE) from None
        except Exception as e:
            logger.exception("Инструмент semantic_search_code упал")
            raise ToolError(str(e)) from e
        if isinstance(data, str):
            raise ToolError(data.removeprefix('Error:').strip())
        # Текст и structuredContent — один и тот же результат: текст для модели,
        # структура (схема SemanticSearchResult) — для программных клиентов.
        return CallToolResult(content=[TextContent(type='text', text=semantic_search.format_text(data))],
                              structured_content=data)

    @mcp.tool(
        description="Структура модуля: список процедур/функций с директивами, экспортностью, "
                     "номерами строк — обзор модуля без чтения всего файла.",
        annotations=_READ_ONLY,
    )
    def get_module_outline(
        ctx: Context,
        module_name: Annotated[str, Field(description=_MODULE)],
        project_id: Annotated[str | None, Field(description=_PID)] = None,
        source_id: Annotated[str | None, Field(description="ID источника (если одинаковое имя модуля в разных источниках)")] = None,
    ) -> str:
        return run(ctx, 'get_module_outline', project_id=project_id,
                    module_name=module_name, source_id=source_id)

    @mcp.tool(
        description="Проверка кода без запуска: вызовы `Модуль.Метод()` и `Справочники.Х.Метод()`, "
                     "которые упадут с «Метод объекта не обнаружен» — метода в модуле нет (с "
                     "подсказкой, где процедура с таким именем есть) или он без «Экспорт», а "
                     "вызывается из другого модуля. Отдельно — модули, которых нет в выгрузке "
                     "(внешние библиотеки, опечатки). Вызовы через ОбщийМодуль(\"…\") не "
                     "проверяются — как и платформой.",
        annotations=_READ_ONLY,
    )
    def find_broken_calls(
        ctx: Context,
        project_id: Annotated[str | None, Field(description=_PID)] = None,
        source_id: Annotated[str | None, Field(description="Только вызовы из этого источника (пусто — все)")] = None,
        module_name: Annotated[str | None, Field(description="Только вызовы из модуля или в модуль, чьё имя содержит эту строку")] = None,
        limit: Annotated[int, Field(description="Макс. результатов на страницу (не больше 500; дальше — через offset)")] = 50,
        offset: Annotated[int, Field(description=_OFFSET)] = 0,
    ) -> str:
        return run(ctx, 'find_broken_calls', project_id=project_id, source_id=source_id,
                   module_name=module_name, limit=limit, offset=offset)

    @mcp.tool(description="Сверить вызовы в модулях BSL со справкой платформы проекта. Показывает "
                          "счётчики всего отчёта и замечания с файлом, строкой и причиной. "
                          "Неизвестный тип помечается «Не проверено». Для поиска ошибок передайте level=error.",
              annotations=_READ_ONLY)
    def check_platform_calls(
        ctx: Context,
        project_id: Annotated[str | None, Field(description=_PID)] = None,
        source_id: Annotated[str | None, Field(description="Проверить только модули этого источника")] = None,
        limit: Annotated[int, Field(description=_LIMIT)] = 50,
        offset: Annotated[int, Field(description=_OFFSET)] = 0,
        level: Annotated[
            Literal['error', 'warning', 'unchecked'] | list[Literal['error', 'warning', 'unchecked']] | None,
            Field(description="Уровень или список уровней. Фильтр применяется до offset и limit."),
        ] = None,
    ) -> str:
        return run(ctx, 'check_platform_calls', project_id=project_id, source_id=source_id,
                   limit=limit, offset=offset, level=level)

    @mcp.tool(
        description="Проверить написанный код BSL до вставки в конфигурацию: передайте текст процедуры или "
                     "модуля целиком. Ищет синтаксические ошибки, несуществующие методы платформы и общих "
                     "модулей, вызовы без «Экспорт», объекты, таблицы, поля запросов и значения перечислений, "
                     "которых нет в этой конфигурации, запрос в цикле, незакрытую транзакцию, проглоченную "
                     "ошибку. Код не выполняется. Отчёт говорит, что проверено, а что нет: "
                     "«замечаний нет» не доказывает, что код решает задачу.",
        annotations=_READ_ONLY,
    )
    def check_code(
        ctx: Context,
        code: Annotated[str, Field(description="Текст BSL: одна или несколько процедур либо весь модуль")],
        project_id: Annotated[str | None, Field(description=_PID)] = None,
        module_name: Annotated[str | None, Field(description="Модуль, куда вставят код (имя из search_procedures): "
                                                 "тогда учитываются его процедуры и реквизиты")] = None,
    ) -> str:
        return run(ctx, 'check_code', project_id=project_id, code=code, module_name=module_name)

    @mcp.tool(
        description="Найти ошибки и опасные приёмы в доработках, не показывая типовой код: расширения целиком, а в "
                     "основной конфигурации — только процедуры, которые отличаются от базы проекта (типовой). "
                     "Ищет обращения к объектам, полям запросов и значениям перечислений, которых нет в конфигурации, "
                     "транзакции без обработки ошибок, запрос в цикле, пустое «Исключение», недостижимый код, пароль в "
                     "тексте, соединение без таймаута. Первый вызов на крупном проекте — до минуты. Вызовы "
                     "несуществующих методов — find_broken_calls, свой новый код — check_code.",
        annotations=_READ_ONLY,
    )
    def check_changes(
        ctx: Context,
        project_id: Annotated[str | None, Field(description=_PID)] = None,
        source_id: Annotated[str | None, Field(description="Только этот источник (пусто — основная конфигурация и все расширения, "
                                               "кроме исправлений поставщика EF_…)")] = None,
        module_name: Annotated[str | None, Field(description="Только модули, чьё имя содержит эту строку")] = None,
        all_code: Annotated[bool, Field(description="Проверить весь код, а не только доработки: для конфигурации, "
                                        "написанной с нуля")] = False,
        limit: Annotated[int, Field(description=_LIMIT)] = 50,
        offset: Annotated[int, Field(description=_OFFSET)] = 0,
    ) -> str:
        return run(ctx, 'check_changes', project_id=project_id, source_id=source_id, module_name=module_name,
                   all_code=all_code, limit=limit, offset=offset)

    @mcp.tool(
        description="Диагностика индекса: сверяет объявления в сохранённом тексте BSL с результатом "
                     "разбора и проверяет качество графа вызовов (доли разрешённых вызовов, худшие "
                     "модули, частые нерезолвленные имена). Читает весь текст из индекса — на крупной "
                     "конфигурации занимает время. Не для обычного поиска.",
        annotations=_READ_ONLY,
    )
    def diagnose_index(
        ctx: Context,
        project_id: Annotated[str | None, Field(description=_PID)] = None,
    ) -> str:
        return run(ctx, 'diagnose_index', project_id=project_id)

    return mcp
