"""Запуск bsl-analyzer (https://github.com/itrous/bsl-analyzer, MIT) на переданном тексте модуля.

Программа необязательная: в Docker-образ её кладёт docker-wheels/fetch.sh, путь можно задать
переменной BSL_ANALYZER_PATH. Без неё check_code проверяет код только по индексу и справке и говорит об этом.
Текст проверяется отдельно от конфигурации, поэтому замечания о неизвестных объектах, модулях и
полях отсюда не берутся — их даёт code_check по индексу.
"""

import json
import logging
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from threading import BoundedSemaphore

logger = logging.getLogger('ariadna')

TIMEOUT = 20
# Проверка доработок: сотни модулей за один запуск (400 модулей — 7 с).
TIMEOUT_MANY = 180
# Один запуск — около 1 с и 130 МБ памяти; больше двух сразу не нужно.
_SLOTS = BoundedSemaphore(2)

# Код не выполнится или сработает не так, как написан.
ERRORS = frozenset("""
    ParseError QueryParseError UnknownQueryFunction DuplicateAliasInQuery UnavailableAliasInQuery
    QueryParameterSourceWithoutInto MisplacedLoopControl ProcedureReturnsValue
    DuplicateMethodDeclaration LatinAndCyrillicSymbolInWord InvalidCharacterInFile UnknownTypeInNew
    ReadOnlyPropertyAssignment GlobalPropertyNotWritable StructureKeyIsNotIdentifier
    UnknownPreprocessorSymbol SeveralCompilerDirectives ReservedWordAsMethodName
""".split())
# Опасные приёмы. Стиль (длина строк, области, магические числа) намеренно не показывается.
WARNINGS = frozenset("""
    FunctionShouldHaveReturn AllFunctionPathMustHaveReturn IncorrectUseOfStrTemplate SelfAssign
    IdenticalExpressions IfElseDuplicatedCondition UnreachableCode UninitializedLocalVariable
    PairingBrokenTransaction BeginTransactionBeforeTryCatch CommitTransactionOutsideTryCatch
    WrongUseOfRollbackTransactionMethod CreateQueryInCycle LocalCallWithQueryInCycle
    MissingCodeTryCatchEx UsingCancelParameter TimeoutsInExternalResources DeletingCollectionItem
    SelfInsertion IteratorCollidesCollection ObjectModifiedInOnWrite InvalidVirtualTableParameters
    CalculationRegisterVirtualTableWithoutRecorder IncorrectUseLikeInQuery
    WrongUseFunctionProceedWithCall UsingHardcodeSecretInformation DisableSafeMode
    ExecuteExternalCode ExecuteExternalCodeInCommonModule UsingModalWindows MissingTemporaryFileDeletion
""".split())


def find() -> str | None:
    """Путь к программе или None."""
    configured = os.getenv('BSL_ANALYZER_PATH', '').strip()
    if configured:
        return configured if Path(configured).is_file() else None
    return shutil.which('bsl-analyzer')


def analyze(code: str, path: str) -> tuple[list[tuple[int, str, str]] | None, str]:
    """([(строка, уровень, текст)], '') или (None, причина, почему не проверено)."""
    output, reason = _run({'': code}, path, TIMEOUT)
    return _parse(output) if output is not None else (None, reason)


def analyze_many(texts: dict[str, str], path: str) -> tuple[dict[str, list[tuple[int, str, str]]] | None, str]:
    """{ключ: [(строка, код правила, текст)]} по всем правилам анализатора; ключ — имя каталога, латиница и цифры."""
    output, reason = _run(texts, path, TIMEOUT_MANY)
    if output is None:
        return None, reason
    found, finished = {}, False
    for event in _events(output):
        if event.get('type') == 'done':
            finished = not event.get('failed_files')
        if items := event.get('diagnostics'):
            key = Path(str(event.get('path', '')).replace('\\', '/')).parent.name
            found.setdefault(key, []).extend(
                (int(i.get('start_line', 0)) + 1, i.get('code', ''), i.get('message', '')) for i in items)
    return (found, '') if finished else (None, 'анализатор завершился с ошибкой')


def _run(texts: dict[str, str], path: str, timeout: int) -> tuple[str | None, str]:
    """Вывод анализатора по текстам модулей, каждый в своём каталоге; None — не запустился, и почему."""
    if not _SLOTS.acquire(timeout=TIMEOUT):
        return None, 'анализатор занят другими проверками, повторите позже'
    try:
        with tempfile.TemporaryDirectory(prefix='ariadna-check-', ignore_cleanup_errors=True) as tmp:
            source = Path(tmp) / 'src'
            for key, code in texts.items():
                (source / key).mkdir(parents=True, exist_ok=True)
                (source / key / 'Module.bsl').write_text(code, encoding='utf-8-sig')
            # Своё окружение: без токенов и настроек сервера, кэш — во временном каталоге.
            env = {k: v for k, v in os.environ.items() if k.upper() in ('PATH', 'SYSTEMROOT', 'LANG', 'LC_ALL')}
            env.update(HOME=tmp, USERPROFILE=tmp, LOCALAPPDATA=tmp, APPDATA=tmp, TMPDIR=tmp, TEMP=tmp, TMP=tmp)
            done = subprocess.run(
                [path, 'analyze', '-s', str(source), '--format', 'jsonl', '--workers', '1'],
                cwd=source, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
        return done.stdout.decode('utf-8', 'replace'), ''
    except subprocess.TimeoutExpired:
        return None, f'анализатор не уложился в {timeout} с'
    except OSError as e:
        logger.warning('bsl-analyzer не запустился: %s', e)
        return None, 'анализатор не запустился'
    finally:
        _SLOTS.release()


def _events(output: str):
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


def _parse(output: str) -> tuple[list[tuple[int, str, str]] | None, str]:
    found, finished = set(), False
    for event in _events(output):
        if event.get('type') == 'done':
            finished = not event.get('failed_files')
        for item in event.get('diagnostics') or []:
            code = item.get('code', '')
            level = 'error' if code in ERRORS else 'warning' if code in WARNINGS else ''
            if level:
                found.add((int(item.get('start_line', 0)) + 1, level, f"{item.get('message', '')} [{code}]"))
    if not finished:
        return None, 'анализатор завершился с ошибкой'
    return sorted(found), ''
