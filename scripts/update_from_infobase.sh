#!/usr/bin/env bash
# Выгрузить конфигурацию (и расширения) из информационной базы 1С в файлы и
# обновить индекс Ариадны — Linux-версия scripts/update_from_infobase.ps1
# (те же шаги и параметры). Для запуска по расписанию (cron, systemd timer).
#
#   1. Конфигуратор в пакетном режиме: /DumpConfigToFiles. Первый раз —
#      полная выгрузка, дальше -update -force (только изменения по
#      ConfigDumpInfo.xml), поэтому каталог выгрузки (--dump-dir) хранится
#      между запусками. Без графического экрана Конфигуратор запускается
#      через xvfb-run (пакет xvfb).
#   2. Передача в Ариадну: архивом tar.gz по сети (по умолчанию) или
#      rsync в папку источников проекта (--target-root). Макеты (Template.*)
#      не передаются, кроме схем компоновки данных: из них Ариадна берёт
#      запросы отчётов.
#   3. POST /api/projects/<проект>/sources/<источник>/refresh — Ариадна
#      переиндексирует источник, скрипт ждёт окончания.
#   4. Справка платформы (shcntx_ru.hbk, shquery_ru.hbk из каталога
#      платформы) — своя копия проекта для platform_help и проверки вызовов
#      платформы: один раз на версию, POST /api/projects/<проект>/platform-help.
#      Сбой не влияет на код возврата; --skip-platform-help — не отправлять.
#   Расширения: без --extensions выгружаются все расширения базы
#   (-AllExtensions), кроме --exclude-extensions (по умолчанию TeseyShell —
#   расширение помощника); источник-расширение в проекте робот создаёт сам
#   (POST …/sources/<имя>/extension). --no-extensions — без расширений.
#
# Подробно — docs/update.md. Коды возврата: 0 — обновлено; 1 — ошибка
# выгрузки; 2 — ошибка передачи или индексации; 3 — ошибка параметров.
#
# Пример:
#   ARIADNA_TOKEN=ar_... ONEC_PASSWORD=... ./update_from_infobase.sh \
#     --ariadna-url http://ariadna.lan:19878 --project myconf \
#     --server 'srv1c:1541\myconf' --user Робот --dump-dir /var/lib/ariadna-dump/myconf \
#     --extensions 'Расширение1,Расширение2'

set -uo pipefail

usage() {
    sed -n '2,25p' "$0" | sed 's/^# \{0,1\}//'
    cat <<'EOF'

Параметры:
  --ariadna-url URL        адрес Web UI Ариадны (обязательно)
  --project ID             проект Ариадны (обязательно)
  --source ID              источник основной конфигурации (по умолчанию main)
  --file КАТАЛОГ           файловая база                  } одно из двух
  --server 'сервер\база'   серверная база                 }
  --user ИМЯ               пользователь базы; пароль — ONEC_PASSWORD
  --extensions 'А,Б'       расширения через запятую (без ключа — все расширения базы)
  --exclude-extensions 'А,Б'  какие расширения не выгружать (по умолчанию TeseyShell)
  --no-extensions          не выгружать расширения
  --extension-sources 'А=src1,Б=src2'   источники Ариадны для расширений
                           (по умолчанию — имя расширения)
  --dump-dir КАТАЛОГ       постоянный каталог выгрузки (обязательно)
  --target-root КАТАЛОГ    передача rsync в папку sources проекта вместо архива
  --full                   принудительно передать полную выгрузку архивом
  --server-dump            многопоточная выгрузка на сервере 1С (-Server)
  --platform ПУТЬ          путь к 1cv8 (по умолчанию — самая новая в /opt/1cv8)
  --timeout-minutes N      сколько ждать индексацию (по умолчанию 120)
  --skip-dump              не выгружать — передать то, что уже в --dump-dir
  --skip-platform-help     не отправлять справку платформы (shcntx_ru.hbk)
Токен Ариадны — переменная ARIADNA_TOKEN (роль user достаточно).
EOF
}

ARIADNA_URL='' PROJECT='' SOURCE='main' IB_FILE='' IB_SERVER='' USER_1C=''
EXTENSIONS='' EXT_SOURCES='' DUMP_DIR='' TARGET_ROOT='' SERVER_DUMP=0
PLATFORM='' TIMEOUT_MIN=120 SKIP_DUMP=0 FULL_TRANSFER=0 SKIP_HELP=0
EXCLUDE_EXT='TeseyShell' NO_EXT=0
while [ $# -gt 0 ]; do
    case "$1" in
        --ariadna-url) ARIADNA_URL="$2"; shift 2 ;;
        --project) PROJECT="$2"; shift 2 ;;
        --source) SOURCE="$2"; shift 2 ;;
        --file) IB_FILE="$2"; shift 2 ;;
        --server) IB_SERVER="$2"; shift 2 ;;
        --user) USER_1C="$2"; shift 2 ;;
        --extensions) EXTENSIONS="$2"; shift 2 ;;
        --extension-sources) EXT_SOURCES="$2"; shift 2 ;;
        --exclude-extensions) EXCLUDE_EXT="$2"; shift 2 ;;
        --no-extensions) NO_EXT=1; shift ;;
        --dump-dir) DUMP_DIR="$2"; shift 2 ;;
        --target-root) TARGET_ROOT="$2"; shift 2 ;;
        --server-dump) SERVER_DUMP=1; shift ;;
        --platform) PLATFORM="$2"; shift 2 ;;
        --timeout-minutes) TIMEOUT_MIN="$2"; shift 2 ;;
        --skip-dump) SKIP_DUMP=1; shift ;;
        --skip-platform-help) SKIP_HELP=1; shift ;;
        --full) FULL_TRANSFER=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Неизвестный параметр: $1 (--help — справка)" >&2; exit 3 ;;
    esac
done

if [ -z "$ARIADNA_URL" ] || [ -z "$PROJECT" ] || [ -z "$DUMP_DIR" ]; then
    echo 'Нужны --ariadna-url, --project и --dump-dir (--help — справка)' >&2; exit 3
fi
ARIADNA_URL="${ARIADNA_URL%/}"
LOG_DIR="$DUMP_DIR/logs"
mkdir -p "$LOG_DIR" || exit 3
RUN_LOG="$LOG_DIR/update_$(date +%Y%m%d_%H%M%S).log"

log() { printf '%s  %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*" | tee -a "$RUN_LOG"; }
fail() { log "ОШИБКА: $2"; exit "$1"; }

for tool in curl tar; do
    command -v "$tool" >/dev/null || fail 3 "нужна утилита $tool"
done
[ -n "$TARGET_ROOT" ] && { command -v rsync >/dev/null || fail 3 'для --target-root нужна утилита rsync'; }

if [ "$SKIP_DUMP" = 0 ]; then
    if { [ -n "$IB_FILE" ] && [ -n "$IB_SERVER" ]; } || { [ -z "$IB_FILE" ] && [ -z "$IB_SERVER" ]; }; then
        fail 3 'укажите базу: --file (файловая) или --server (серверная), что-то одно'
    fi
    [ "$SERVER_DUMP" = 1 ] && [ -z "$IB_SERVER" ] && fail 3 '--server-dump — только для серверной базы'
    if [ -z "$PLATFORM" ]; then
        PLATFORM=$(ls -d /opt/1cv8/x86_64/8.*/1cv8 /opt/1cv8/aarch64/8.*/1cv8 2>/dev/null | sort -V | tail -1)
    fi
    [ -x "$PLATFORM" ] || fail 3 'не найден 1cv8 — укажите --platform'
fi

# Что выгружаем: «имя расширения|каталог|источник|найдено само»; основная конфигурация — без имени.
ITEMS=("|$DUMP_DIR/config|$SOURCE|0")
source_id_for() {
    # Источник Ариадны для расширения: само имя, если влезает в 64 байта UTF-8 (≈30 русских
    # букв); иначе начало имени + «_» + 6 знаков SHA-256 полного имени — тот же при каждом
    # запуске. Правило то же, что в update_from_infobase.ps1.
    python3 - "$1" <<'PY' 2>/dev/null || printf '%s' "$1"
import hashlib, sys
name = sys.argv[1]
raw = name.encode('utf-8')
if len(raw) <= 64:
    print(name, end='')
else:
    prefix = ''
    for c in name:
        if len((prefix + c).encode('utf-8')) > 57:
            break
        prefix += c
    print(prefix + '_' + hashlib.sha256(raw).hexdigest()[:6], end='')
PY
}

ext_source() {
    # Источник Ариадны для расширения $1: из --extension-sources или по имени (source_id_for).
    local sid pair name value
    sid="$(source_id_for "$1")"
    IFS=',' read -r -a PAIRS <<< "$EXT_SOURCES"
    for pair in "${PAIRS[@]}"; do
        [ -z "$(echo "$pair" | xargs)" ] && continue
        case "$pair" in *=*) ;; *) fail 3 "--extension-sources: ожидается «Имя=источник», получено «$pair»" ;; esac
        name="$(echo "${pair%%=*}" | xargs)"; value="$(echo "${pair#*=}" | xargs)"
        [ "$name" = "$1" ] && sid="$value"
    done
    printf '%s' "$sid"
}
IFS=',' read -r -a EXT_LIST <<< "$EXTENSIONS"
EXPLICIT_EXT=0
for ext in "${EXT_LIST[@]}"; do
    ext="$(echo "$ext" | xargs)"; [ -z "$ext" ] && continue
    EXPLICIT_EXT=1
    ITEMS+=("$ext|$DUMP_DIR/ext/$ext|$(ext_source "$ext")|0")
done
# Все расширения базы — в отдельный каталог: он выгружается заново каждый раз,
# чтобы удалённое из базы расширение не передавалось дальше.
AUTO_EXT=0
[ "$NO_EXT" = 0 ] && [ "$EXPLICIT_EXT" = 0 ] && AUTO_EXT=1
ALL_EXT_DIR="$DUMP_DIR/ext-all"
excluded() {
    local item
    IFS=',' read -r -a EXCL <<< "$EXCLUDE_EXT"
    for item in "${EXCL[@]}"; do [ "$(echo "$item" | xargs)" = "$1" ] && return 0; done
    return 1
}

# ---------------------------------------------------------------- выгрузка
dump() {
    # $1 — имя расширения (пусто — конфигурация, * — все расширения), $2 — каталог.
    local name="$1" dir="$2" what='конфигурацию' mode='полная'
    [ -n "$name" ] && what="расширение «$name»"
    [ "$name" = '*' ] && what='все расширения базы'
    mkdir -p "$dir"
    local out="$LOG_DIR/designer.log" result="$LOG_DIR/designer_result.txt"
    rm -f "$result"
    local args=(DESIGNER)
    if [ -n "$IB_FILE" ]; then args+=(/F "$IB_FILE"); else args+=(/S "$IB_SERVER"); fi
    [ -n "$USER_1C" ] && args+=(/N "$USER_1C")
    [ -n "${ONEC_PASSWORD:-}" ] && args+=(/P "$ONEC_PASSWORD")
    args+=(/DisableStartupDialogs /DisableStartupMessages /DumpConfigToFiles "$dir")
    if [ "$name" = '*' ]; then
        args+=(-AllExtensions)
    elif [ -n "$name" ]; then
        args+=(-Extension "$name")
    fi
    # -update требует ConfigDumpInfo.xml прошлой выгрузки: без него — полная.
    if [ "$name" != '*' ] && [ -f "$dir/ConfigDumpInfo.xml" ]; then args+=(-update -force); mode='только изменения'; fi
    [ "$SERVER_DUMP" = 1 ] && args+=(-Server)
    args+=(/Out "$out" /DumpResult "$result")
    log "Выгрузка: $what ($mode)"
    local runner=()
    # Конфигуратору нужен экран даже в пакетном режиме: на сервере без X — xvfb-run.
    if [ -z "${DISPLAY:-}" ] && [ -z "${WAYLAND_DISPLAY:-}" ]; then
        command -v xvfb-run >/dev/null || fail 3 'нет графического экрана: установите xvfb (xvfb-run)'
        runner=(xvfb-run -a)
    fi
    "${runner[@]}" "$PLATFORM" "${args[@]}"
    local code=$? res=''
    [ -f "$result" ] && res="$(tr -d '[:space:]\357\273\277' < "$result")"
    if [ "$code" != 0 ] || [ "$res" != 0 ]; then
        [ -f "$out" ] && tail -n 30 "$out" | while IFS= read -r line; do log "  1С: $line"; done
        if [ "$name" = '*' ]; then
            # Сбой выгрузки расширений не останавливает обновление основной конфигурации.
            log "ПРЕДУПРЕЖДЕНИЕ: расширения не выгружены (код $code, результат «$res»); обновляется только основная конфигурация"
            rm -rf "$dir"
            return 0
        fi
        fail 1 "выгрузка не удалась: $what, код $code, результат «$res». Журнал Конфигуратора: $out"
    fi
}

if [ "$SKIP_DUMP" = 0 ]; then
    log "Платформа: $PLATFORM"
    for item in "${ITEMS[@]}"; do IFS='|' read -r name dir sid auto <<< "$item"; dump "$name" "$dir"; done
    if [ "$AUTO_EXT" = 1 ]; then rm -rf "$ALL_EXT_DIR"; dump '*' "$ALL_EXT_DIR"; fi
fi
if [ "$AUTO_EXT" = 1 ] && [ -d "$ALL_EXT_DIR" ]; then
    found=''
    for dir in "$ALL_EXT_DIR"/*/; do
        dir="${dir%/}"; ext="$(basename "$dir")"
        [ -f "$dir/Configuration.xml" ] || continue
        if excluded "$ext"; then log "Расширение «$ext» пропущено"; continue; fi
        ITEMS+=("$ext|$dir|$(ext_source "$ext")|1")
        found="${found:+$found, }$ext"
    done
    log "Расширения базы: ${found:-нет}"
fi

# ---------------------------------------------------------------- передача и индексация
urlencode() {
    # Имена источников и проектов в адресе (у расширений бывают русские).
    python3 -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1], safe=""))' "$1" 2>/dev/null         || printf '%s' "$1"
}

dcs_templates() {
    # Схемы компоновки в каталоге $1: ./<объект>/Templates/<Имя>/Ext/Template.xml,
    # если в описании ./<объект>/Templates/<Имя>.xml вид DataCompositionSchema.
    # Правило то же, что у сервера и build_delta.py.
    (cd "$1" && find . -path '*/Templates/*/Ext/Template.xml' -type f | while IFS= read -r f; do
        meta="${f%/Ext/Template.xml}.xml"
        [ -f "$meta" ] && grep -qF '<TemplateType>DataCompositionSchema</TemplateType>' "$meta" \
            && printf '%s\n' "$f"
    done)
}

slim_tar() {
    # tar.gz выгрузки $2 без макетов (кроме схем компоновки) и журналов.
    local archive="$1" dir="$2" list="$LOG_DIR/tar_files.lst"
    { (cd "$dir" && find . -type f ! -name 'Template.*' ! -path './logs/*'); dcs_templates "$dir"; } > "$list" \
        || fail 2 'не удалось составить список файлов'
    tar -czf "$archive" -C "$dir" --no-recursion -T "$list" || fail 2 'не удалось собрать архив'
    rm -f "$list"
}

lost_response() {
    # Ответ не дошёл: обрыв (000), промежуточный 1xx («100 Continue» без итогового ответа —
    # прокси закрыл молчащее соединение, пока сервер применял выгрузку и индексировал), 502/504.
    [[ "$1" =~ ^(000|1[0-9][0-9]|502|504)$ ]]
}

manifest_version() {
    # Версия манифеста источника $1; пусто — манифест недоступен (индексация — 409, старый сервер — 404).
    local check="$LOG_DIR/manifest_check.json" code
    code="$(curl -sS --max-time 60 -o "$check" -w '%{http_code}' "${auth[@]}" "$1/manifest")" || code=000
    [ "$code" = 200 ] || return 0
    sed -n 's/.*"version" *: *"\([^"]*\)".*/\1/p' "$check" | head -n 1
}

delta_applied() {
    # Ответ на передачу потерян: ждём, пока сервер отдаст манифест (во время
    # индексации — 409), и сверяем его версию с целевой; затем статус проекта.
    local base="$1" target_version="$2" deadline="$3" check="$LOG_DIR/manifest_check.json" code
    while [ "$SECONDS" -lt "$deadline" ]; do
        code="$(curl -sS --max-time 60 -o "$check" -w '%{http_code}' "${auth[@]}" "$base/manifest")" || code=000
        if [ "$code" = 200 ]; then
            [ "$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1],encoding="utf-8"))["version"])' "$check")" \
                = "$target_version" ] || return 1
            curl -sS --max-time 60 "${auth[@]}" "${base%/sources/*}/status" \
                | python3 -c 'import json,sys; sys.exit(0 if json.load(sys.stdin).get("status") == "ready" else 1)'
            return $?
        fi
        sleep 15
    done
    return 1
}

refresh() {
    local sid="$1" archive="$2"
    local base="$ARIADNA_URL/api/projects/$(urlencode "$PROJECT")/sources/$(urlencode "$sid")"
    local url="$base/refresh"
    local resp="$LOG_DIR/ariadna_response.json"
    local auth=()
    [ -n "${ARIADNA_TOKEN:-}" ] && auth=(-H "Authorization: Bearer $ARIADNA_TOKEN")
    # Версия до передачи: по её смене видно, что архив применён, если ответ потеряется.
    local before=''
    [ -n "$archive" ] && before="$(manifest_version "$base")"
    local curl_args=(-sS -o "$resp" -w '%{http_code}' -X POST -F wait=1 -F "timeout=$((TIMEOUT_MIN * 60))"
                     --max-time $((TIMEOUT_MIN * 60 + 600)))
    [ -n "${ARIADNA_TOKEN:-}" ] && curl_args+=(-H "Authorization: Bearer $ARIADNA_TOKEN")
    [ -n "$archive" ] && curl_args+=(-F "xml_archive=@$archive;type=application/gzip")
    local status
    status="$(curl "${curl_args[@]}" "$url")" || status="${status:-000}"
    if lost_response "$status" && [ -n "$before" ]; then
        log "Ответ на передачу не получен (HTTP $status); проверяю, применилась ли выгрузка"
        local deadline=$((SECONDS + TIMEOUT_MIN * 60)) same=0 version
        while [ "$SECONDS" -lt "$deadline" ]; do
            version="$(manifest_version "$base")"
            if [ -n "$version" ] && [ "$version" != "$before" ]; then
                if curl -sS --max-time 60 "${auth[@]}" "${base%/sources/*}/status" | grep -q '"status" *: *"ready"'; then
                    log "Источник «$sid»: выгрузка применена, индексация завершена (ответ на передачу был потерян)"
                    return 0
                fi
                break
            fi
            # Та же версия дольше двух минут — архив не применён.
            if [ -n "$version" ]; then same=$((same + 1)); [ "$same" -ge 8 ] && break; fi
            sleep 15
        done
    fi
    [ "$status" = 000 ] && fail 2 "нет связи с Ариадной ($url)"
    [ "$status" = 200 ] || fail 2 "Ариадна ответила $status на обновление источника «$sid»: $(cat "$resp" 2>/dev/null)"
    local summary
    summary="$(python3 - "$resp" 2>/dev/null <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding='utf-8'))
i = d.get('index') or {}
print('{}, {} с; модулей {}, процедур {}'.format(
    d.get('status'), d.get('duration_sec'), i.get('total_modules'), i.get('total_procedures')))
PY
)" || summary="$(cat "$resp")"
    log "Источник «$sid»: $summary"
}

delta_refresh() {
    local sid="$1" dir="$2" n="$3" attempt="${4:-1}"
    local deadline="${5:-$((SECONDS + TIMEOUT_MIN * 60))}"
    local base="$ARIADNA_URL/api/projects/$(urlencode "$PROJECT")/sources/$(urlencode "$sid")"
    local manifest="$LOG_DIR/manifest_$n.json" target="$LOG_DIR/target_$n.json"
    local archive="$DUMP_DIR/delta_$n.zip" resp="$LOG_DIR/ariadna_response.json"
    local get_status='' post_status='' auth=()
    [ -n "${ARIADNA_TOKEN:-}" ] && auth+=(-H "Authorization: Bearer $ARIADNA_TOKEN")
    while :; do
        # Таймаут GET — из оставшегося срока, иначе после истечения общего
        # срока ожидание манифеста ничего не ограничивает.
        local get_timeout=$((deadline - SECONDS))
        [ "$get_timeout" -gt 60 ] && get_timeout=60
        [ "$get_timeout" -lt 1 ] && get_timeout=1
        get_status="$(curl -sS --max-time "$get_timeout" -o "$manifest" -w '%{http_code}' \
            "${auth[@]}" "$base/manifest")" \
            || fail 2 "Не удалось связаться с Ариадной ($base/manifest)"
        [ "$get_status" = 409 ] && [ "$SECONDS" -lt "$deadline" ] || break
        sleep 5
    done
    if [ "$get_status" = 404 ] || ! command -v python3 >/dev/null; then
        return 1
    fi
    [ "$get_status" = 200 ] || fail 2 "Ошибка получения манифеста: HTTP $get_status: $(cat "$manifest")"
    local built
    built="$(python3 "$(dirname "$0")/build_delta.py" "$dir" "$manifest" "$archive" "$target")" \
        || fail 2 'Не удалось собрать разницу'
    local base_version target_version
    base_version="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1],encoding="utf-8"))["version"])' "$manifest")" \
        || fail 2 'Не удалось прочитать версию манифеста'
    target_version="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1],encoding="utf-8"))["version"])' "$target")" \
        || fail 2 'Не удалось прочитать версию целевого манифеста'
    if [ -n "$base_version" ] && [ "$base_version" = "$target_version" ]; then
        # Файлы в Ариадне те же, что в выгрузке: передавать и переиндексировать нечего.
        log "Источник $sid: без изменений"
        rm -f "$archive"
        return 0
    fi
    log "Источник $sid: передаётся разница — файлов $(printf '%s' "$built" | python3 -c 'import json,sys;print(json.loads(sys.stdin.read().splitlines()[-1])["changed"])' 2>/dev/null || echo '?'), $(( $(stat -c %s "$archive") / 1048576 )) МБ"
    while [ "$SECONDS" -lt "$deadline" ]; do
        local remaining=$((deadline - SECONDS))
        # reindex=0: Ариадна только применяет разницу; проект переиндексируется один раз в конце.
        local curl_args=(-sS -o "$resp" -w '%{http_code}' -X POST -F reindex=0 -F wait=1 -F "timeout=$remaining"
                         -F "base_version=$base_version" -F "target_manifest=<$target"
                         -F "delta_archive=@$archive;type=application/zip"
                         --max-time $((remaining + 60)))
        [ -n "${ARIADNA_TOKEN:-}" ] && curl_args+=(-H "Authorization: Bearer $ARIADNA_TOKEN")
        # Обрыв соединения (curl ≠ 0) — не сразу ошибка: проверяется ниже по манифесту.
        post_status="$(curl "${curl_args[@]}" "$base/delta")" || post_status=000
        if [ "$post_status" = 409 ] && grep -q 'изменил' "$resp" && [ "$attempt" -eq 1 ]; then
            log "Манифест изменился во время передачи; пересобираю разницу"
            delta_refresh "$sid" "$dir" "$n" 2 "$deadline"
            return $?
        fi
        [ "$post_status" = 409 ] && [ "$SECONDS" -lt "$deadline" ] || break
        log "Источник занят; повтор через 5 секунд"
        sleep 5
    done
    if lost_response "$post_status"; then
        log "Ответ на передачу не получен (HTTP $post_status); проверяю, применилась ли разница"
        if delta_applied "$base" "$target_version" "$deadline"; then
            NEED_REINDEX=1
            log "Источник $sid: разница применена (ответ на передачу был потерян)"
            rm -f "$archive"
            return 0
        fi
    fi
    # Успешен только ответ самого POST: если срок истёк после сборки разницы,
    # POST не выполнялся, и код 200 от GET манифеста обновлением не считается.
    [ "$post_status" = 200 ] || fail 2 "Ошибка обновления источника $sid: HTTP ${post_status:-нет ответа}: $(cat "$resp" 2>/dev/null)"
    if grep -q '"status": *"applied"' "$resp"; then
        NEED_REINDEX=1
        log "Источник $sid: разница принята за $(python3 -c 'import json,sys; print(json.load(open(sys.argv[1],encoding="utf-8")).get("duration_sec"))' "$resp") с, индексация — после всех источников"
    else
        # Ариадна без reindex=0 (старая версия) индексирует сразу.
        log "Источник $sid: $(python3 -c 'import json,sys; d=json.load(open(sys.argv[1],encoding="utf-8")); print("{}, {} с; модулей {}, процедур {}".format(d.get("status"),d.get("duration_sec"),(d.get("index") or {}).get("total_modules"),(d.get("index") or {}).get("total_procedures")))' "$resp")"
    fi
    rm -f "$archive"
    return 0
}

project_state() {
    # Поле $1 из GET /status проекта; пусто — нет ответа или старая Ариадна.
    local out="$LOG_DIR/project_status.json" auth=()
    [ -n "${ARIADNA_TOKEN:-}" ] && auth=(-H "Authorization: Bearer $ARIADNA_TOKEN")
    [ "$(curl -sS -o "$out" -w '%{http_code}' --max-time 60 "${auth[@]}" \
        "$ARIADNA_URL/api/projects/$(urlencode "$PROJECT")/status" 2>/dev/null)" = 200 ] || return 0
    python3 -c 'import json,sys; v=json.load(open(sys.argv[1],encoding="utf-8")).get(sys.argv[2]); print("" if v is None else str(v).lower())' "$out" "$1" 2>/dev/null
}

project_reindex() {
    # Одна переиндексация проекта после всех источников — если разница принята без
    # индексации сейчас или в прерванном прошлом запуске (pending_reindex), либо
    # прошлая индексация закончилась ошибкой.
    local status pending url resp="$LOG_DIR/reindex_response.json" code auth=() minute=0 start=$SECONDS
    local limit=$((TIMEOUT_MIN * 60))
    status="$(project_state status)"
    [ -z "$status" ] && return 0
    pending="$(project_state pending_reindex)"
    [ "${NEED_REINDEX:-0}" = 1 ] || [ "$pending" = true ] || [ "$status" = error ] || return 0
    [ -n "${ARIADNA_TOKEN:-}" ] && auth=(-H "Authorization: Bearer $ARIADNA_TOKEN")
    url="$ARIADNA_URL/api/projects/$(urlencode "$PROJECT")/reindex"
    log 'Переиндексация проекта'
    while :; do
        code=$(curl -sS -o "$resp" -w '%{http_code}' -X POST --max-time 120 -H 'Accept: application/json' \
            "${auth[@]}" "$url") || code=000
        if [ "$code" = 200 ] && ! grep -q already_running "$resp"; then break; fi
        if { [ "$code" != 200 ] && [ "$code" != 409 ]; } || [ $((SECONDS - start)) -ge "$limit" ]; then
            fail 2 "Не удалось запустить переиндексацию проекта: HTTP $code: $(cat "$resp" 2>/dev/null)"
        fi
        # Идёт другая индексация — дождаться и запустить свою: уже идущая могла
        # начаться до того, как приняты наши разницы.
        sleep 10
    done
    while :; do
        sleep 5
        status="$(project_state status)"
        [ -n "$status" ] && [ "$status" != indexing ] && break
        [ $((SECONDS - start)) -ge "$limit" ] && fail 2 "Переиндексация не закончилась за $TIMEOUT_MIN мин"
        if [ $(((SECONDS - start) / 60)) -gt "$minute" ]; then minute=$(((SECONDS - start) / 60)); echo "  … идёт переиндексация $minute мин"; fi
    done
    [ "$status" = ready ] || fail 2 "Переиндексация проекта завершилась ошибкой: $(project_state error)"
    log "Проект переиндексирован за $((SECONDS - start)) с"
}

extension_label() {
    # Синоним расширения (ru) из Configuration.xml — до списка объектов; пусто, если нет.
    python3 - "$1/Configuration.xml" <<'PY' 2>/dev/null || true
import html, re, sys
text = open(sys.argv[1], encoding='utf-8-sig').read().split('<ChildObjects>', 1)[0]
m = re.search(r'<Synonym>\s*<v8:item>\s*<v8:lang>ru</v8:lang>\s*<v8:content>([^<]*)</v8:content>', text)
print(html.unescape(m.group(1)).strip() if m else '')
PY
}

confirm_extension_source() {
    # Источник-расширение в проекте: создаётся, если его нет. Код 1 — передавать нельзя.
    local name="$1" dir="$2" sid="$3" auto="$4" code auth=() resp="$LOG_DIR/extension_response.json"
    local label_file="$LOG_DIR/extension_label.txt"
    extension_label "$dir" > "$label_file"
    # Без синонима — полное имя расширения: идентификатор источника бывает укорочен.
    [ -s "$label_file" ] && [ -n "$(tr -d '[:space:]' < "$label_file")" ] || printf '%s' "$name" > "$label_file"
    [ -n "${ARIADNA_TOKEN:-}" ] && auth=(-H "Authorization: Bearer $ARIADNA_TOKEN")
    code=$(curl -sS -o "$resp" -w '%{http_code}' -X POST --max-time 120 "${auth[@]}" -F "label=<$label_file" \
        "$ARIADNA_URL/api/projects/$(urlencode "$PROJECT")/sources/$(urlencode "$sid")/extension")
    [ "$code" = 201 ] && log "Источник-расширение «$sid» создан в проекте"
    { [ "$code" = 200 ] || [ "$code" = 201 ]; } && return 0
    log "ПРЕДУПРЕЖДЕНИЕ: источник для расширения «$name» недоступен (HTTP $code): $(cat "$resp" 2>/dev/null)"
    # Явно перечисленные расширения (--extensions) передаются как раньше: источник мог создать администратор.
    [ "$auto" = 1 ] && return 1
    return 0
}

NEED_REINDEX=0
n=0
for item in "${ITEMS[@]}"; do
    IFS='|' read -r name dir sid auto <<< "$item"
    n=$((n + 1))
    if [ -n "$name" ] && ! confirm_extension_source "$name" "$dir" "$sid" "$auto"; then continue; fi
    [ -f "$dir/Configuration.xml" ] || fail 2 "в $dir нет выгрузки (Configuration.xml)"
    if [ -n "$TARGET_ROOT" ]; then
        target="$TARGET_ROOT/$sid/xml"
        log "Копирование в $target"
        mkdir -p "$target" || fail 2 "не создать $target"
        # --delete — зеркало: удалённые в базе файлы удаляются и в Ариадне.
        # Схемы компоновки включаются до общего исключения макетов (порядок фильтров rsync).
        dcs_templates "$dir" | sed 's|^\.||; s|^|+ |' > "$LOG_DIR/rsync_dcs.lst"
        rsync -a --delete --filter="merge $LOG_DIR/rsync_dcs.lst" --exclude='Template.*' --exclude='logs/' \
            "$dir/" "$target/" || fail 2 "rsync завершился с ошибкой"
        rm -f "$LOG_DIR/rsync_dcs.lst"
        refresh "$sid" ''
    elif [ "$FULL_TRANSFER" = 0 ]; then
        if delta_refresh "$sid" "$dir" "$n"; then continue; fi
        archive="$DUMP_DIR/upload_$n.tar.gz"
        log "Полная передача: манифест недоступен или нет Python"
        slim_tar "$archive" "$dir"
        refresh "$sid" "$archive"
        rm -f "$archive"
    else
        archive="$DUMP_DIR/upload_$n.tar.gz"
        log "Архив для передачи: $archive"
        slim_tar "$archive" "$dir"
        log "Передача $(( $(stat -c %s "$archive") / 1048576 )) МБ в Ариадну"
        refresh "$sid" "$archive"
        rm -f "$archive"
    fi
done
# Своя копия справки клиента: книги платформы, которой выгружается база.
# Отправляется один раз на версию; сбой не мешает обновлению индекса.
send_platform_help() {
    [ "$SKIP_HELP" = 1 ] || [ -z "$PLATFORM" ] && return 0
    local bin version url code auth=() form=()
    bin="$(dirname "$PLATFORM")"
    version="$(basename "$bin")"
    if ! [[ "$version" =~ ^[0-9]+(\.[0-9]+){3}$ ]] || [ ! -f "$bin/shcntx_ru.hbk" ]; then
        log "Справка платформы не отправлена: нет shcntx_ru.hbk в $bin"
        return 0
    fi
    [ -n "${ARIADNA_TOKEN:-}" ] && auth=(-H "Authorization: Bearer $ARIADNA_TOKEN")
    url="$ARIADNA_URL/api/projects/$(urlencode "$PROJECT")/platform-help"
    code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 60 "${auth[@]}" "$url/$version")
    [ "$code" = 200 ] && return 0
    log "Отправка справки платформы $version в Ариадну"
    form=(-F "version=$version" -F "context=@$bin/shcntx_ru.hbk")
    [ -f "$bin/shquery_ru.hbk" ] && form+=(-F "query=@$bin/shquery_ru.hbk")
    code=$(curl -sS -o "$LOG_DIR/platform_help_response.json" -w '%{http_code}' -X POST \
        --max-time 1800 "${auth[@]}" "${form[@]}" "$url")
    if [ "$code" = 200 ]; then
        log "Справка платформы $version загружена"
    else
        log "ПРЕДУПРЕЖДЕНИЕ: справка платформы не загружена (HTTP $code): $(cat "$LOG_DIR/platform_help_response.json" 2>/dev/null)"
    fi
}

project_reindex
send_platform_help
log 'Готово: индекс Ариадны обновлён'
exit 0
