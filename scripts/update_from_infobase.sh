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
  --plain                  простой построчный вывод и в терминале (без терминала — всегда так)
Токен Ариадны — переменная ARIADNA_TOKEN (роль user достаточно).
EOF
}

ARIADNA_URL='' PROJECT='' SOURCE='main' IB_FILE='' IB_SERVER='' USER_1C=''
EXTENSIONS='' EXT_SOURCES='' DUMP_DIR='' TARGET_ROOT='' SERVER_DUMP=0
PLATFORM='' TIMEOUT_MIN=120 SKIP_DUMP=0 FULL_TRANSFER=0 SKIP_HELP=0
EXCLUDE_EXT='TeseyShell' NO_EXT=0 PLAIN=0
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
        --plain) PLAIN=1; shift ;;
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
# Журналы и манифесты прошлых запусков старше 30 дней — удалить; чужие файлы в каталоге не трогаем.
find "$LOG_DIR" -maxdepth 1 -type f \( -name 'update_[0-9]*_[0-9]*.log' -o -name 'manifest_[0-9]*.json' -o -name 'target_[0-9]*.json' \) \
    -mtime +30 -delete 2>/dev/null || true

c_acc='' c_green='' c_red='' c_yellow='' c_dim='' c_white='' c_blink='' c_bold='' c_off=''
log() {
    # Журнал — всегда; на экран — только в простом режиме (в режиме помощника экран рисуют шаги).
    if [ "${UI:-0}" = 1 ]; then printf '%s  %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*" >> "$RUN_LOG"
    else printf '%s  %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*" | tee -a "$RUN_LOG"; fi
}
fail() {
    # В журнал — техническая причина и одна понятная фраза «[ошибка] что случилось. Что делать.»;
    # на экран помощника — только понятная фраза и путь к журналу.
    log "ОШИБКА: $2"
    local what hint="${3:-}" step
    case "$1" in
        1) what='Не удалось выгрузить конфигурацию из базы 1С.'
           [ -n "$hint" ] || hint='Проверьте пользователя и пароль 1С, право на Конфигуратор и что база доступна.' ;;
        2) what='Не удалось передать изменения в Ариадну.'
           [ -n "$hint" ] || hint='Ночью робот повторит попытку сам; если ошибка повторяется — напишите в поддержку и приложите журнал.' ;;
        *) what="${2^}"
           [ -n "$hint" ] || hint='Проверьте параметры запуска робота.' ;;
    esac
    log "[ошибка] $what $hint"
    if [ "$UI" = 1 ]; then
        step="$UI_TEXT"
        ui_stop
        [ -n "$step" ] && printf '  %s%s %s%s\n' "$c_red" "$UI_BAD" "$(ui_fit "$step" $((UI_WIDTH - 6)))" "$c_off" >&3
        printf '\n' >&3
        ui_box "$c_red" '' "$what" "$hint"
        printf '  %sЖурнал: %s%s\n\n' "$c_dim" "$RUN_LOG" "$c_off" >&3
    fi
    exit "$1"
}

# ---------------------------------------------------------------- экран
# Два режима вывода. Терминал, в котором сидит человек, — «помощник»: логотип, шаги
# с индикатором ожидания и итог в рамке; технические подробности (пути, ответы сервера,
# вывод Конфигуратора, сообщения curl) — только в журнал. Иначе (cron, systemd,
# перенаправленный вывод, --plain) — простые строки журнала, как раньше: без анимации.
# Строки журнала «[шаг] …», «[ход] …» (что делается внутри шага), «[готово] …», «[внимание] …», «[ошибка] …» — понятные
# пользователю шаги: по ним рисует экран и установщик кабинета.

niti_logo() {
    # Логотип НИТИ: «niti» строчными; над первой i — квадрат (база 1С), над второй — кружок
    # (ИИ), между ними стежок из точек; «_» — курсор. Меняется здесь и только здесь.
    # Без UTF-8 — [] и o.
    local mark='[] . . . o'
    [ "${UI_RICH:-0}" = 1 ] && mark='□ · · · ○'
    printf '%s\n' "  $mark" '  niti_'
}

UI=0
if [ "$PLAIN" = 0 ] && [ -z "${NITI_PLAIN:-}" ] && [ -t 1 ] && [ "${TERM:-dumb}" != dumb ]; then UI=1; fi
UI_TEXT='' UI_PID='' UI_START=0 UI_WIDTH=78 UI_RICH=0
if [ "$UI" = 1 ]; then
    cols="$(tput cols 2>/dev/null || echo 80)"
    [ "$((cols - 1))" -lt "$UI_WIDTH" ] && UI_WIDTH=$((cols - 1))
    case "${LC_ALL:-${LC_CTYPE:-${LANG:-}}}" in
        *UTF-8*|*utf-8*|*UTF8*|*utf8*)
            UI_FRAMES=(⠋ ⠙ ⠹ ⠸ ⠼ ⠴ ⠦ ⠧ ⠇ ⠏) UI_OK='✓' UI_BAD='✗' UI_DOT='•' UI_BOX=(╭ ╮ ╰ ╯ ─ │) UI_RICH=1 ;;
        *)  UI_FRAMES=('|' '/' '-' '\') UI_OK='+' UI_BAD='x' UI_DOT='*' UI_BOX=('+' '+' '+' '+' '-' '|') ;;
    esac
    # Стиль «Графит»: акцент — янтарь (33), успех — зелёный, ошибка — красный.
    c_acc=$'\033[33m' c_green=$'\033[32m' c_red=$'\033[31m' c_yellow=$'\033[93m' c_dim=$'\033[90m'
    c_white=$'\033[97m' c_blink=$'\033[5m' c_bold=$'\033[1m' c_off=$'\033[0m'
    # Терминал — дескриптор 3; обычный вывод и ошибки всех команд — в журнал.
    exec 3>&1
    exec >>"$RUN_LOG" 2>&1
fi

ui_fit() {  # ui_fit ТЕКСТ ШИРИНА — обрезать до ширины (в символах)
    local text="$1" room="$2"
    if [ "${#text}" -le "$room" ]; then printf '%s' "$text"; else printf '%s…' "${text:0:$((room - 1))}"; fi
}

ui_wrap() {  # ui_wrap ТЕКСТ ШИРИНА — перенос по словам, по строке на выходе
    local text="$1" room="$2" line='' word
    if [ "${#text}" -le "$room" ]; then printf '%s\n' "$text"; return; fi
    for word in $text; do
        while [ "${#word}" -gt "$room" ]; do
            [ -n "$line" ] && { printf '%s\n' "$line"; line=''; }
            printf '%s\n' "${word:0:$room}"; word="${word:$room}"
        done
        if [ -z "$line" ]; then line="$word"
        elif [ $(( ${#line} + 1 + ${#word} )) -le "$room" ]; then line="$line $word"
        else printf '%s\n' "$line"; line="$word"; fi
    done
    printf '%s\n' "$line"
}

ui_box() {  # ui_box ЦВЕТ_РАМКИ ЦВЕТ_ТЕКСТА СТРОКА… — рамка по ширине экрана
    local border="$1" color="$2" inner=$((UI_WIDTH - 6)) rule='' line text i
    shift 2
    for ((i = 0; i < inner + 2; i++)); do rule="$rule${UI_BOX[4]}"; done
    printf '  %s%s%s%s%s\n' "$border" "${UI_BOX[0]}" "$rule" "${UI_BOX[1]}" "$c_off" >&3
    for line in "$@"; do
        while IFS= read -r text; do
            printf '  %s%s%s %s%s%s%*s %s%s%s\n' "$border" "${UI_BOX[5]}" "$c_off" "$color" "$text" "$c_off" \
                $((inner - ${#text})) '' "$border" "${UI_BOX[5]}" "$c_off" >&3
        done < <(ui_wrap "$line" "$inner")
    done
    printf '  %s%s%s%s%s\n' "$border" "${UI_BOX[2]}" "$rule" "${UI_BOX[3]}" "$c_off" >&3
}

ui_header() {
    [ "$UI" = 1 ] || return 0
    # Рамка — графит, знаки логотипа и курсор — янтарь, точки стежка — тусклые, слово — белое;
    # курсор «_» мигает (если терминал умеет).
    local -a lines=()
    local inner=$((UI_WIDTH - 6)) rule='' line out ch i
    mapfile -t lines < <(niti_logo)
    for ((i = 0; i < inner + 2; i++)); do rule="$rule${UI_BOX[4]}"; done
    printf '\n  %s%s%s%s%s\n' "$c_dim" "${UI_BOX[0]}" "$rule" "${UI_BOX[1]}" "$c_off" >&3
    for line in "${lines[@]}" '' "    $1"; do
        line="$(ui_fit "$line" "$inner")" out=''
        if [[ "$line" == *niti* ]]; then
            for ((i = 0; i < ${#line}; i++)); do
                ch="${line:i:1}"
                case "$ch" in
                    _) out="$out$c_acc$c_blink$ch$c_off" ;;
                    ' ') out="$out " ;;
                    *) out="$out$c_white$c_bold$ch$c_off" ;;
                esac
            done
        elif [ "$line" = "${lines[0]}" ]; then
            for ((i = 0; i < ${#line}; i++)); do
                ch="${line:i:1}"
                case "$ch" in
                    '·'|.) out="$out$c_dim$ch$c_off" ;;
                    ' ') out="$out " ;;
                    *) out="$out$c_acc$c_bold$ch$c_off" ;;
                esac
            done
        else
            out="$c_white$line$c_off"
        fi
        printf '  %s%s%s %s%*s %s%s%s\n' "$c_dim" "${UI_BOX[5]}" "$c_off" "$out" $((inner - ${#line})) '' \
            "$c_dim" "${UI_BOX[5]}" "$c_off" >&3
    done
    printf '  %s%s%s%s%s\n\n' "$c_dim" "${UI_BOX[2]}" "$rule" "${UI_BOX[3]}" "$c_off" >&3
}

ui_spin() {
    local i=0 el clock
    while :; do
        el=$((SECONDS - UI_START)) clock=''
        [ "$el" -ge 3 ] && clock="$(printf ' %d:%02d' $((el / 60)) $((el % 60)))"
        printf '\r  %s%s%s %s%s%s%s  ' "$c_acc" "${UI_FRAMES[$((i % ${#UI_FRAMES[@]}))]}" "$c_off" \
            "$(ui_fit "$UI_TEXT" $((UI_WIDTH - 10 - ${#clock})))" "$c_dim" "$clock" "$c_off" >&3
        i=$((i + 1))
        sleep 0.12
    done
}

ui_stop() {
    [ -n "$UI_PID" ] || return 0
    kill "$UI_PID" 2>/dev/null; wait "$UI_PID" 2>/dev/null
    UI_PID=''
    printf '\r\033[K' >&3
    tput cnorm >&3 2>/dev/null
}

ui_line() {  # ui_line ЗНАК ЦВЕТ_ЗНАКА ЦВЕТ_ТЕКСТА ТЕКСТ — строка результата (длинная — с переносом)
    local running="$UI_PID" first=1 part
    ui_stop
    while IFS= read -r part; do
        if [ "$first" = 1 ]; then printf '  %s%s%s %s%s%s\n' "$2" "$1" "$c_off" "$3" "$part" "$c_off" >&3
        else printf '    %s%s%s\n' "$3" "$part" "$c_off" >&3; fi
        first=0
    done < <(ui_wrap "$4" $((UI_WIDTH - 6)))
    [ -n "$running" ] && [ -n "$UI_TEXT" ] && ui_spin_start
    return 0
}

ui_spin_start() {
    tput civis >&3 2>/dev/null
    ui_spin &
    UI_PID=$!
}

ui_step() {  # новый шаг: в журнал — «[шаг]», на экран — индикатор ожидания с секундомером
    log "[шаг] $1"
    [ "$UI" = 1 ] || return 0
    ui_stop
    UI_TEXT="$1" UI_START=$SECONDS
    ui_spin_start
}

ui_retext() {  # следующий этап того же шага: новый текст, секундомер идёт дальше
    log "[ход] $1"
    [ "$UI" = 1 ] && [ -n "$UI_PID" ] || return 0
    ui_stop; UI_TEXT="$1"; ui_spin_start
}

ui_done() {  # шаг закончен: «✓ текст»
    log "[готово] $1"
    [ "$UI" = 1 ] || return 0
    ui_stop; UI_TEXT=''
    ui_line "$UI_OK" "$c_green" '' "$1"
}

ui_done_warn() {  # шаг закончен с предупреждением: «! текст»
    log "[внимание] $1"
    [ "$UI" = 1 ] || return 0
    ui_stop; UI_TEXT=''
    ui_line '!' "$c_yellow" "$c_yellow" "$1"
}

ui_warn() {  # предупреждение посреди шага: шаг продолжается
    log "[внимание] $1"
    [ "$UI" = 1 ] && ui_line '!' "$c_yellow" "$c_yellow" "$1"
    return 0
}

ui_note() {
    log "[сведения] $1"
    [ "$UI" = 1 ] && ui_line "$UI_DOT" "$c_dim" "$c_dim" "$1"
    return 0
}

[ "$UI" = 1 ] && trap 'ui_stop' EXIT
ui_header 'Ариадна · обновление индекса конфигурации 1С'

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
    local title='Выгрузка конфигурации из базы 1С'
    [ -n "$name" ] && title="Выгрузка расширения «$name» из базы 1С"
    [ "$name" = '*' ] && title='Выгрузка расширений из базы 1С'
    [ "$mode" = 'полная' ] && [ "$name" != '*' ] && title="$title (первая — полная, это дольше)"
    ui_step "$title"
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
            ui_done_warn 'Расширения не выгрузились — обновляется только основная конфигурация'
            return 0
        fi
        fail 1 "выгрузка не удалась: $what, код $code, результат «$res». Журнал Конфигуратора: $out"
    fi
    case "$name" in
        '') ui_done 'Конфигурация выгружена' ;;
        '*') ui_done 'Расширения выгружены' ;;
        *) ui_done "Расширение «$name» выгружено" ;;
    esac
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
        # Имя внутри выгрузки: расширение Тесея могли загрузить в чужое расширение базы.
        inner="$(awk '/<ChildObjects>/ { sub(/<ChildObjects>.*/, ""); print; exit } { print }' "$dir/Configuration.xml" \
            | grep -o '<Name>[^<]*</Name>' | head -n 1 | sed 's/<[^>]*>//g')"
        if [ -n "$inner" ] && excluded "$inner"; then log "Расширение «$ext» пропущено: в нём «$inner»"; continue; fi
        ITEMS+=("$ext|$dir|$(ext_source "$ext")|1")
        found="${found:+$found, }$ext"
    done
    log "Расширения базы: ${found:-нет}"
    ui_note "Расширения базы: ${found:-нет}"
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
    { (cd "$dir" && find . -type f ! -name 'Template.*' ! -path './logs/*' ! -ipath './Ext/ParentConfigurations/*'); dcs_templates "$dir"; } > "$list" \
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
    if [ -n "$archive" ]; then
        curl_args+=(-F "xml_archive=@$archive;type=application/gzip")
        ui_retext "$(item_label): передача $(format_size "$(stat -c %s "$archive")") и индексация на сервере"
    fi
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
                    ui_done "$(item_label): передано и проиндексировано"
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
    ui_done "$(item_label): передано и проиндексировано"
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
    ui_retext "$(item_label): сравнение файлов с Ариадной"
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
        ui_done "$(item_label): без изменений"
        rm -f "$archive"
        return 0
    fi
    local changed
    changed="$(printf '%s' "$built" | python3 -c 'import json,sys;print(json.loads(sys.stdin.read().splitlines()[-1])["changed"])' 2>/dev/null || echo '?')"
    log "Источник $sid: передаётся разница — файлов $changed, $(( $(stat -c %s "$archive") / 1048576 )) МБ"
    UI_DELTA="изменённых файлов $changed, $(format_size "$(stat -c %s "$archive")")"
    ui_retext "$(item_label): передаются изменения ($UI_DELTA)"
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
            ui_done "$(item_label): изменения переданы ($UI_DELTA)"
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
        ui_done "$(item_label): изменения переданы ($UI_DELTA)"
    else
        # Ариадна без reindex=0 (старая версия) индексирует сразу.
        log "Источник $sid: $(python3 -c 'import json,sys; d=json.load(open(sys.argv[1],encoding="utf-8")); print("{}, {} с; модулей {}, процедур {}".format(d.get("status"),d.get("duration_sec"),(d.get("index") or {}).get("total_modules"),(d.get("index") or {}).get("total_procedures")))' "$resp")"
        ui_done "$(item_label): изменения переданы и проиндексированы"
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
    ui_step 'Обновление индекса Ариадны'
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
    # Время в очереди Ариадны (progress_phase=queued) в таймаут не входит: он считает только
    # саму индексацию. Старая Ариадна полей очереди не шлёт — тогда всё как раньше.
    local poll="${ARIADNA_POLL_SEC:-5}" queue_cap="${ARIADNA_QUEUE_CAP_SEC:-21600}"
    local queued=0 tick=$SECONDS now qinfo phase pos pct last_pos='' active stage last_stage=''
    [ -n "${ARIADNA_TIMEOUT_SEC:-}" ] && limit="$ARIADNA_TIMEOUT_SEC"
    while :; do
        sleep "$poll"
        now=$SECONDS
        status="$(project_state status)"
        [ -n "$status" ] && [ "$status" != indexing ] && break
        phase='' pos='' pct=''
        if [ -n "$status" ]; then
            qinfo="$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1],encoding="utf-8")); p=d.get("queue_position"); t=int(d.get("progress_total") or 0); print(d.get("progress_phase") or "-", p if isinstance(p,int) and not isinstance(p,bool) else "-", min(100, 10*int(d.get("progress_current") or 0)//t*10) if t>0 else "-")' "$LOG_DIR/project_status.json" 2>/dev/null)" || qinfo=''
            read -r phase pos pct <<< "$qinfo"
        fi
        if [ "$phase" = queued ]; then
            queued=$((queued + now - tick))
            if [ "$pos" != - ] && [ "$pos" != "$last_pos" ]; then
                last_pos="$pos"
                ui_note "Ариадна: в очереди на переиндексацию, позиция $pos"
            fi
            [ "$queued" -ge "$queue_cap" ] && fail 2 "Переиндексация стоит в очереди Ариадны дольше $((queue_cap / 3600)) ч; останавливаюсь. Запустите робота позже"
        fi
        stage=''
        case "$phase" in
            scanning) stage='просмотр файлов' ;;
            metadata) stage='метаданные' ;;
            bsl|bsl_full|factory_functions) stage='модули'
                [[ "$phase" == bsl* ]] && [ "${pct:--}" != - ] && stage="$stage $pct %" ;;
            resolving) stage='связи вызовов' ;;
            cards) stage='поиск по описанию' ;;
            platform_check) stage='проверка вызовов платформы' ;;
            base) stage='сравнение с типовой' ;;
        esac
        if [ -n "$stage" ] && [ "$stage" != "$last_stage" ]; then
            last_stage="$stage"
            ui_retext "Обновление индекса Ариадны: $stage"
        fi
        tick=$now
        active=$((now - start - queued))
        [ "$active" -ge "$limit" ] && fail 2 "Переиндексация не закончилась за $TIMEOUT_MIN мин"
        if [ $((active / 60)) -gt "$minute" ]; then minute=$((active / 60)); [ "$UI" = 1 ] || echo "  … идёт переиндексация $minute мин"; fi
    done
    [ "$status" = ready ] || fail 2 "Переиндексация проекта завершилась ошибкой: $(project_state error)"
    log "Проект переиндексирован за $((SECONDS - start)) с"
    ui_done "Индекс Ариадны обновлён за $(format_duration $((SECONDS - start)))"
}

format_size() {  # байты → «12 КБ» / «3,4 МБ»
    if [ "$1" -lt 1048576 ]; then printf '%d КБ' $(( ($1 + 1023) / 1024 ))
    else printf '%d,%d МБ' $(( $1 / 1048576 )) $(( ($1 % 1048576) * 10 / 1048576 )); fi
}

format_duration() {  # секунды → «42 с» / «3 мин 5 с»
    if [ "$1" -lt 60 ]; then printf '%d с' "$1"; else printf '%d мин %d с' $(( $1 / 60 )) $(( $1 % 60 )); fi
}

item_label() {  # как текущий источник называется на экране
    if [ -n "${name:-}" ]; then printf 'Расширение «%s»' "$name"; else printf 'Основная конфигурация'; fi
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
    if [ "$auto" = 1 ]; then
        local why
        why=$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1],encoding="utf-8")).get("detail"); print(d if isinstance(d,str) else "")' "$resp" 2>/dev/null)
        ui_warn "Расширение «$name» не передано в Ариадну: ${why:-ответ Ариадны HTTP $code}"
    fi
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
    ui_step "$(item_label): отправка изменений в Ариадну"
    [ -f "$dir/Configuration.xml" ] || fail 2 "в $dir нет выгрузки (Configuration.xml)"
    if [ -n "$TARGET_ROOT" ]; then
        target="$TARGET_ROOT/$sid/xml"
        log "Копирование в $target"
        mkdir -p "$target" || fail 2 "не создать $target"
        # --delete — зеркало: удалённые в базе файлы удаляются и в Ариадне.
        # Схемы компоновки включаются до общего исключения макетов (порядок фильтров rsync).
        dcs_templates "$dir" | sed 's|^\.||; s|^|+ |' > "$LOG_DIR/rsync_dcs.lst"
        rsync -a --delete --filter="merge $LOG_DIR/rsync_dcs.lst" --exclude='Template.*' --exclude='logs/' --exclude='/Ext/ParentConfigurations/' \
            "$dir/" "$target/" || fail 2 "rsync завершился с ошибкой"
        rm -f "$LOG_DIR/rsync_dcs.lst"
        refresh "$sid" ''
    elif [ "$FULL_TRANSFER" = 0 ]; then
        if delta_refresh "$sid" "$dir" "$n"; then continue; fi
        archive="$DUMP_DIR/upload_$n.tar.gz"
        log "Полная передача: манифест недоступен или нет Python"
        ui_retext "$(item_label): упаковка файлов"
        slim_tar "$archive" "$dir"
        refresh "$sid" "$archive"
        rm -f "$archive"
    else
        archive="$DUMP_DIR/upload_$n.tar.gz"
        log "Архив для передачи: $archive"
        ui_retext "$(item_label): упаковка файлов"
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
    ui_step "Загрузка справки платформы $version"
    form=(-F "version=$version" -F "context=@$bin/shcntx_ru.hbk")
    [ -f "$bin/shquery_ru.hbk" ] && form+=(-F "query=@$bin/shquery_ru.hbk")
    code=$(curl -sS -o "$LOG_DIR/platform_help_response.json" -w '%{http_code}' -X POST \
        --max-time 1800 "${auth[@]}" "${form[@]}" "$url")
    if [ "$code" = 200 ]; then
        log "Справка платформы $version загружена"
        ui_done "Справка платформы $version загружена"
    else
        log "ПРЕДУПРЕЖДЕНИЕ: справка платформы не загружена (HTTP $code): $(cat "$LOG_DIR/platform_help_response.json" 2>/dev/null)"
        ui_done_warn 'Справка платформы не загрузилась — попробуем в следующий раз'
    fi
}

# Расширения, которых больше нет в базе, — убрать из Ариадны. Только когда выгружены все расширения
# базы (активные и нет) и выгрузка удалась: иначе список неполон.
if [ "$AUTO_EXT" = 1 ] && [ -d "$ALL_EXT_DIR" ]; then
    keep=''
    for item in "${ITEMS[@]}"; do
        IFS='|' read -r name dir sid auto <<< "$item"
        [ "$auto" = 1 ] && keep="${keep:+$keep,}$sid"
    done
    printf '%s' "$keep" > "$LOG_DIR/prune_keep.txt"
    auth=()
    [ -n "${ARIADNA_TOKEN:-}" ] && auth=(-H "Authorization: Bearer $ARIADNA_TOKEN")
    code=$(curl -sS -o "$LOG_DIR/prune_response.json" -w '%{http_code}' -X POST --max-time 300 "${auth[@]}" \
        -F "keep=<$LOG_DIR/prune_keep.txt" "$ARIADNA_URL/api/projects/$(urlencode "$PROJECT")/extensions/prune")
    if [ "$code" = 200 ]; then
        # Ответ — JSON с \uXXXX вместо кириллицы: имена разбирает python3 (без него — grep, как раньше).
        gone=$(python3 -c 'import json,sys
def labels(x):
    if isinstance(x, dict):
        if isinstance(x.get("label"), str): yield x["label"]
        for v in x.values(): yield from labels(v)
    elif isinstance(x, list):
        for v in x: yield from labels(v)
print(", ".join(labels(json.load(open(sys.argv[1], encoding="utf-8")))))' "$LOG_DIR/prune_response.json" 2>/dev/null) \
            || gone=$(grep -o '"label": *"[^"]*"' "$LOG_DIR/prune_response.json" | sed 's/^"label": *"//; s/"$//' | paste -sd, - | sed 's/,/, /g')
        if [ -n "$gone" ]; then
            log "Удалены из Ариадны расширения, которых больше нет в базе: $gone"
            ui_note "Убраны из Ариадны (в базе их больше нет): $gone"
        fi
    elif [ "$code" != 404 ]; then
        # 404 — Ариадна старой версии, без удаления расширений.
        log "ПРЕДУПРЕЖДЕНИЕ: удалённые из базы расширения не убраны из Ариадны (HTTP $code): $(cat "$LOG_DIR/prune_response.json" 2>/dev/null)"
    fi
fi

project_reindex
send_platform_help
log 'Готово: индекс Ариадны обновлён'
if [ "$UI" = 1 ]; then
    printf '\n' >&3
    ui_box "$c_green" "$c_green" 'Готово: индекс Ариадны обновлён'
    printf '  %sЖурнал: %s%s\n\n' "$c_dim" "$RUN_LOG" "$c_off" >&3
fi
exit 0
