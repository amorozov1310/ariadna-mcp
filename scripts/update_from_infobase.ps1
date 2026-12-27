<#
.SYNOPSIS
    Выгрузить конфигурацию (и расширения) из информационной базы 1С в файлы и
    обновить индекс Ариадны. Для запуска по расписанию (Планировщик заданий).

.DESCRIPTION
    1. Выгрузка Конфигуратором в пакетном режиме: /DumpConfigToFiles. Первый
       раз — полная; дальше — с -update -force: платформа переписывает только
       изменённые файлы (по ConfigDumpInfo.xml в каталоге выгрузки), поэтому
       каталог выгрузки (-DumpDir) нужно сохранять между запусками.
    2. По умолчанию скрипт получает манифест источника и отправляет только
       новые и изменённые файлы; удаления отражаются целевым манифестом.
       -FullTransfer принудительно включает полный ZIP. Если /manifest отвечает
       404 или Python нет, используется полный ZIP автоматически. Робот, поставленный
       кабинетом, при отсутствии Python скачивает из кабинета переносной — в свою папку.
       -TargetRoot сохраняет режим общей папки с robocopy.
       Макеты (Template.*) не передаются — это больше половины объёма
       выгрузки типовой, — кроме схем компоновки данных: из них Ариадна
       берёт запросы отчётов.
    3. Ариадна переиндексирует источник и ждёт окончания:
       POST /api/projects/<проект>/sources/<источник>/delta.
    4. Справка платформы (shcntx_ru.hbk, shquery_ru.hbk из каталога bin
       платформы) — своя копия проекта для platform_help и проверки вызовов
       платформы: один раз на версию, POST /api/projects/<проект>/platform-help.
       Сбой не влияет на код возврата; -SkipPlatformHelp — не отправлять.

    Расширения: без -Extensions робот выгружает все расширения базы
    (/DumpConfigToFiles -AllExtensions), кроме -ExcludeExtensions (по умолчанию
    TeseyShell — расширение помощника), и сам создаёт для каждого источник-
    расширение в проекте (POST …/sources/<имя>/extension). Расширение, удалённое
    из базы, больше не обновляется; его источник удаляет администратор.
    -NoExtensions — только основная конфигурация.

    Проект и источник основной конфигурации заранее создаёт администратор
    Ариадны. Подробно — docs/update.md.

    Коды возврата: 0 — всё обновлено; 1 — ошибка выгрузки; 2 — ошибка
    передачи или индексации; 3 — ошибка параметров.

.EXAMPLE
    # Файловая база, обновление архивом по сети, токен в переменной ARIADNA_TOKEN
    .\update_from_infobase.ps1 -InfoBaseFile "D:\Bases\MyConf" -User "Робот" -DumpDir "D:\Dumps\myconf" `
        -AriadnaUrl "http://ariadna.lan:19878" -Project myconf

.EXAMPLE
    # Серверная база с расширениями, выгрузка в общую папку сервера Ариадны
    .\update_from_infobase.ps1 -InfoBaseServer "srv1c\myconf" -User "Робот" -DumpDir "D:\Dumps\myconf" `
        -Extensions "Расширение1,Расширение2" -TargetRoot "\\ariadna\data\projects\myconf\sources" `
        -AriadnaUrl "http://ariadna.lan:19878" -Project myconf
#>
[CmdletBinding()]
param(
    # Адрес Web UI Ариадны, например http://ariadna.lan:19878
    [Parameter(Mandatory = $true)][string]$AriadnaUrl,
    # Проект Ариадны (id)
    [Parameter(Mandatory = $true)][string]$Project,
    # Источник Ариадны для основной конфигурации
    [string]$Source = 'main',

    # База: файловая (каталог с 1Cv8.1CD) или серверная ("сервер\база")
    [string]$InfoBaseFile,
    [string]$InfoBaseServer,
    [string]$User,
    # Пароль; если не задан — из переменной окружения ONEC_PASSWORD
    [string]$Password = $env:ONEC_PASSWORD,
    # Многопоточная выгрузка на сервере 1С (только для серверной базы)
    [switch]$ServerDump,

    # Расширения: имена в конфигурации, через запятую ("Расш1,Расш2"). Источник
    # Ариадны по умолчанию — то же имя; иначе -ExtensionSources "Расш1=ext1,Расш2=ext2".
    # Строками, а не массивом и таблицей: так параметры передаются и через
    # powershell -File (Планировщик заданий), где массивы не разбираются.
    [string[]]$Extensions = @(),
    [string[]]$ExtensionSources = @(),
    # Без -Extensions выгружаются все расширения базы; эти — пропускаются.
    [string[]]$ExcludeExtensions = @('TeseyShell'),
    # Не выгружать расширения вовсе (только основная конфигурация)
    [switch]$NoExtensions,

    # Каталог выгрузки — сохраняется между запусками (для выгрузки только изменений)
    [Parameter(Mandatory = $true)][string]$DumpDir,
    # Передача в папку: каталог sources проекта Ариадны (в нём <источник>\xml);
    # не задан — передача архивом по сети
    [string]$TargetRoot,
    # Передавать полную выгрузку вместо архива разницы
    [switch]$FullTransfer,

    # Путь к 1cv8.exe; по умолчанию — самая новая установленная платформа
    [string]$Platform,
    # Личный токен Ариадны (роль user достаточно); по умолчанию — ARIADNA_TOKEN
    [string]$Token = $env:ARIADNA_TOKEN,
    [int]$TimeoutMinutes = 120,
    # Не выгружать — взять то, что уже лежит в DumpDir (выгрузку сделали иначе)
    [switch]$SkipDump,
    # Не отправлять справку платформы (синтакс-помощник) из каталога bin платформы
    [switch]$SkipPlatformHelp,
    # Простой построчный вывод (как в журнале) и в окне консоли; без окна — всегда так
    [switch]$Plain
)

$ErrorActionPreference = 'Stop'
$LogDir = Join-Path $DumpDir 'logs'
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$RunLog = Join-Path $LogDir ("update_{0:yyyyMMdd_HHmmss}.log" -f (Get-Date))
# Журналы и манифесты прошлых запусков старше 30 дней — удалить; чужие файлы в каталоге не трогаем.
Get-ChildItem -LiteralPath $LogDir -File -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -match '^(update_\d{8}_\d{6}\.log|(manifest|target)_\d+\.json)$' -and $_.LastWriteTime -lt (Get-Date).AddDays(-30) } |
    Remove-Item -Force -ErrorAction SilentlyContinue

function Write-Log([string]$Message) {
    # Журнал — всегда; на экран — только в простом режиме (в режиме помощника экран рисуют шаги).
    $line = "{0:yyyy-MM-dd HH:mm:ss}  {1}" -f (Get-Date), $Message
    if (-not $script:Ui) { Write-Host $line }
    Add-Content -Path $RunLog -Value $line -Encoding UTF8
}

function Fail([int]$Code, [string]$Message, [string]$Hint) {
    # В журнал — техническая причина и одна понятная фраза «[ошибка] что случилось. Что делать.»;
    # на экран помощника — только понятная фраза и путь к журналу.
    Write-Log "ОШИБКА: $Message"
    $what = switch ($Code) {
        1 { 'Не удалось выгрузить конфигурацию из базы 1С.' }
        2 { 'Не удалось передать изменения в Ариадну.' }
        default { $Message.Substring(0, 1).ToUpper() + $Message.Substring(1) }
    }
    if (-not $Hint) {
        $Hint = switch ($Code) {
            1 { 'Проверьте пользователя и пароль 1С, право на Конфигуратор и что база доступна.' }
            2 { 'Ночью робот повторит попытку сам; если ошибка повторяется — напишите в поддержку и приложите журнал.' }
            default { 'Проверьте параметры запуска робота.' }
        }
    }
    Write-Log "[ошибка] $what $Hint"
    if ($script:Ui) {
        $step = $script:Ui.Text
        Stop-UiSpinner
        if ($step) { Write-UiLine $script:Ui.Bad Red $step Red }
        Write-Host ''
        Write-UiBox @($what, $Hint) Red @([ConsoleColor]::White, [ConsoleColor]::Gray)
        Write-Host "  Журнал: $RunLog" -ForegroundColor DarkGray
        Write-Host ''
        Close-Ui
    }
    exit $Code
}

# ---------------------------------------------------------------- экран
# Два режима вывода. Окно консоли, в котором сидит человек, — «помощник»: логотип, шаги
# с индикатором ожидания и итог в рамке; технические подробности (пути, ответы сервера,
# вывод Конфигуратора) — только в журнал. Иначе (Планировщик, cron, перенаправленный
# вывод, -Plain) — простые строки журнала, как раньше: без анимации, ввод не ждётся.
# Строки журнала «[шаг] …», «[ход] …» (что делается внутри шага), «[готово] …», «[внимание] …», «[ошибка] …» — понятные
# пользователю шаги: по ним рисует экран и установщик кабинета, читая журнал робота.

function Get-NitiLogo([bool]$Rich) {
    # Логотип НИТИ: «niti» строчными; над первой i — квадрат (база 1С), над второй — кружок
    # (ИИ), между ними стежок из точек; «_» — курсор. Меняется здесь и только здесь.
    # Старое окно консоли (шрифт Lucida Console) не рисует □, поэтому там [] и o.
    if ($Rich) { $mark = '□ · · · ○' } else { $mark = '[] · · · o' }
    return @(
        "  $mark"
        '  niti_'
    )
}

function Test-FancyConsole {
    if ($Plain -or $env:NITI_PLAIN) { return $false }
    if ($Host.Name -ne 'ConsoleHost' -or -not [Environment]::UserInteractive) { return $false }
    try { return (-not [Console]::IsOutputRedirected) -and [Console]::WindowWidth -gt 20 } catch { return $false }
}

$script:Ui = $null
if (Test-FancyConsole) {
    # Windows Terminal и VS Code рисуют ✓ ✗ и скруглённые рамки; старое окно консоли (conhost,
    # шрифты Consolas и Lucida Console) — только √ × и прямые углы.
    $rich = [bool]$env:WT_SESSION -or $env:TERM_PROGRAM -eq 'vscode'
    $script:Ui = [hashtable]::Synchronized(@{
        Lock = New-Object object; Stop = $true; Text = ''; Watch = $null
        Frames = $(if ($rich) { @('⠋', '⠙', '⠹', '⠸', '⠼', '⠴', '⠦', '⠧', '⠇', '⠏') } else { @('•∙∙', '∙•∙', '∙∙•', '∙•∙') })
        Ok = $(if ($rich) { '✓' } else { '√' }); Bad = $(if ($rich) { '✗' } else { '×' })
        Box = $(if ($rich) { '╭╮╰╯─│' } else { '┌┐└┘─│' }); Rich = $rich
        Width = [Math]::Min([Console]::WindowWidth - 1, 78)
        Fg = [Console]::ForegroundColor; Encoding = [Console]::OutputEncoding
        Shell = $null; Handle = $null; Runspace = $null
    })
    [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false
    # Индикатор крутится в отдельном потоке; пустой runspace открывается один раз и быстро
    # (полный в PowerShell 5.1 открывается секундами).
    $session = [Management.Automation.Runspaces.InitialSessionState]::Create()
    $session.LanguageMode = 'FullLanguage'      # у пустого состояния по умолчанию NoLanguage: скрипт индикатора не запустился бы
    $script:Ui.Runspace = [runspacefactory]::CreateRunspace($session)
    $script:Ui.Runspace.Open()
    # Щелчок мышью в окне включает режим выделения, и Windows останавливает вывод скрипта до Esc —
    # кажется, что всё зависло. На время работы выделение выключаем, в Close-Ui возвращаем.
    try {
        if (-not ('NitiConsoleMode' -as [type])) {
            Add-Type -Namespace '' -Name NitiConsoleMode -MemberDefinition @'
[DllImport("kernel32.dll")] public static extern IntPtr GetStdHandle(int h);
[DllImport("kernel32.dll")] public static extern bool GetConsoleMode(IntPtr h, out uint m);
[DllImport("kernel32.dll")] public static extern bool SetConsoleMode(IntPtr h, uint m);
'@
        }
        $handle = [NitiConsoleMode]::GetStdHandle(-10)
        $mode = [uint32]0
        if ([NitiConsoleMode]::GetConsoleMode($handle, [ref]$mode)) {
            $script:Ui.InputMode = $mode
            [void][NitiConsoleMode]::SetConsoleMode($handle, ($mode -band (-bnot [uint32]0x40)) -bor [uint32]0x80)
        }
    } catch { }
}

function Format-UiText([string]$Text, [int]$Room) {
    if ($Text.Length -le $Room) { return $Text }
    return $Text.Substring(0, [Math]::Max(1, $Room - 1)) + '…'
}

function Split-UiText([string]$Text, [int]$Room) {
    # Перенос по словам; слово длиннее строки — режется. Короткая строка — как есть (с отступом).
    if ($Text.Length -le $Room) { return @($Text) }
    $out = @()
    $line = ''
    foreach ($word in ($Text -split ' ')) {
        while ($word.Length -gt $Room) {
            if ($line) { $out += $line; $line = '' }
            $out += $word.Substring(0, $Room)
            $word = $word.Substring($Room)
        }
        if (-not $line) { $line = $word }
        elseif ($line.Length + 1 + $word.Length -le $Room) { $line += ' ' + $word }
        else { $out += $line; $line = $word }
    }
    return @($out + $line)
}

function Write-UiBox([string[]]$Lines, [ConsoleColor]$Border, [ConsoleColor[]]$Colors) {
    $b = $script:Ui.Box
    $inner = $script:Ui.Width - 6
    Write-Host ('  ' + $b[0] + ([string]$b[4] * ($inner + 2)) + $b[1]) -ForegroundColor $Border
    for ($i = 0; $i -lt $Lines.Count; $i++) {
        $color = if ($Colors -and $i -lt $Colors.Count) { $Colors[$i] } else { $script:Ui.Fg }
        foreach ($text in (Split-UiText $Lines[$i] $inner)) {
            Write-Host ('  ' + $b[5] + ' ') -ForegroundColor $Border -NoNewline
            Write-Host $text.PadRight($inner) -ForegroundColor $color -NoNewline
            Write-Host (' ' + $b[5]) -ForegroundColor $Border
        }
    }
    Write-Host ('  ' + $b[2] + ([string]$b[4] * ($inner + 2)) + $b[3]) -ForegroundColor $Border
}

function Show-UiHeader([string]$Subtitle) {
    if (-not $script:Ui) { return }
    Write-Host ''
    # Рамка — графит (DarkGray), знаки логотипа и курсор — янтарь (DarkYellow), точки стежка —
    # DarkGray, слово — White. Курсор «_» несколько раз мигает и остаётся.
    $ui = $script:Ui
    $b = $ui.Box
    $inner = $ui.Width - 6
    $logo = @(Get-NitiLogo $ui.Rich)
    $rows = $logo + @('', $Subtitle)
    $cursor = $null
    Write-Host ('  ' + $b[0] + ([string]$b[4] * ($inner + 2)) + $b[1]) -ForegroundColor DarkGray
    for ($r = 0; $r -lt $rows.Count; $r++) {
        $text = Format-UiText $rows[$r] $inner
        Write-Host ('  ' + $b[5] + ' ') -ForegroundColor DarkGray -NoNewline
        if ($r -lt $logo.Count) {
            $marks = $text.Contains([string][char]0xB7)
            foreach ($ch in $text.ToCharArray()) {
                if ($ch -eq '_') { $cursor = @([Console]::CursorLeft, [Console]::CursorTop) }
                $color = if ($ch -eq [char]0xB7) { 'DarkGray' } elseif ($marks -or $ch -eq '_') { 'DarkYellow' } else { 'White' }
                Write-Host $ch -ForegroundColor $color -NoNewline
            }
        } else {
            Write-Host $text -ForegroundColor $(if ($r -eq $rows.Count - 1) { 'White' } else { 'Gray' }) -NoNewline
        }
        Write-Host ((' ' * ($inner - $text.Length)) + ' ' + $b[5]) -ForegroundColor DarkGray
    }
    Write-Host ('  ' + $b[2] + ([string]$b[4] * ($inner + 2)) + $b[3]) -ForegroundColor DarkGray
    Write-Host ''
    if ($cursor) {
        try {
            $back = @([Console]::CursorLeft, [Console]::CursorTop)
            [Console]::CursorVisible = $false
            for ($k = 0; $k -lt 6; $k++) {
                [Threading.Thread]::Sleep(170)
                [Console]::SetCursorPosition($cursor[0], $cursor[1])
                [Console]::ForegroundColor = 'DarkYellow'
                [Console]::Write($(if ($k % 2) { '_' } else { ' ' }))
                [Console]::SetCursorPosition($back[0], $back[1])
            }
        } catch { }
        [Console]::ForegroundColor = $ui.Fg
        try { [Console]::CursorVisible = $true } catch { }
    }
}

function Stop-UiSpinner {
    $ui = $script:Ui
    if (-not $ui -or -not $ui.Shell) { return }
    $ui.Stop = $true
    try { [void]$ui.Shell.EndInvoke($ui.Handle) } catch { }
    $ui.Shell.Dispose()
    $ui.Shell = $null
    [Console]::Write("`r" + (' ' * $ui.Width) + "`r")
    try { [Console]::CursorVisible = $true } catch { }
}

function Write-UiLine([string]$Mark, [ConsoleColor]$MarkColor, [string]$Text, [ConsoleColor]$TextColor) {
    # Строка результата (длинная — с переносом); если идёт шаг — над его индикатором.
    $ui = $script:Ui
    [Threading.Monitor]::Enter($ui.Lock)
    try {
        [Console]::Write("`r" + (' ' * $ui.Width) + "`r")
        $first = $true
        foreach ($part in (Split-UiText $Text ($ui.Width - 6))) {
            if ($first) { Write-Host "  $Mark " -ForegroundColor $MarkColor -NoNewline } else { Write-Host '    ' -NoNewline }
            Write-Host $part -ForegroundColor $TextColor
            $first = $false
        }
    } finally { [Threading.Monitor]::Exit($ui.Lock) }
}

function Start-UiStep([string]$Text) {
    # Новый шаг: в журнал — «[шаг]», на экран — индикатор ожидания с секундомером.
    Write-Log "[шаг] $Text"
    $ui = $script:Ui
    if (-not $ui) { return }
    Stop-UiSpinner
    $ui.Text = $Text
    $ui.Stop = $false
    $ui.Watch = [Diagnostics.Stopwatch]::StartNew()
    try { [Console]::CursorVisible = $false } catch { }
    $ps = [PowerShell]::Create()
    $ps.Runspace = $ui.Runspace
    [void]$ps.AddScript({
        param($ui)
        $i = 0
        while (-not $ui.Stop) {
            [Threading.Monitor]::Enter($ui.Lock)
            try {
                if (-not $ui.Stop) {
                    $el = $ui.Watch.Elapsed
                    $clock = if ($el.TotalSeconds -ge 3) { ' {0}:{1:00}' -f [int][Math]::Floor($el.TotalMinutes), $el.Seconds } else { '' }
                    $frame = $ui.Frames[$i % $ui.Frames.Count]
                    # Окно могли сузить после запуска: длиннее окна строка переносится, и «\r»
                    # перерисовывает уже вторую её половину — кажется, что всё зависло.
                    $cols = try { [Console]::WindowWidth - 1 } catch { $ui.Width }
                    $room = [Math]::Min($ui.Width, $cols) - 6 - $frame.Length - $clock.Length
                    $text = if ($ui.Text.Length -le $room) { $ui.Text } else { $ui.Text.Substring(0, [Math]::Max(1, $room - 1)) + '…' }
                    [Console]::Write("`r  ")
                    [Console]::ForegroundColor = 'DarkYellow'; [Console]::Write($frame + ' ')
                    [Console]::ForegroundColor = $ui.Fg; [Console]::Write($text)
                    [Console]::ForegroundColor = 'DarkGray'; [Console]::Write($clock + '  ')
                    [Console]::ForegroundColor = $ui.Fg
                }
            } finally { [Threading.Monitor]::Exit($ui.Lock) }
            $i++
            [Threading.Thread]::Sleep(120)
        }
    }).AddArgument($ui)
    $ui.Shell = $ps
    $ui.Handle = $ps.BeginInvoke()
}

function Update-UiStep([string]$Text) {
    # Тот же шаг, следующий этап: новый текст, секундомер идёт дальше.
    Write-Log "[ход] $Text"
    if ($script:Ui) { $script:Ui.Text = $Text }
}

function Complete-UiStep([string]$Text, [switch]$Warning) {
    # Шаг закончен: «√ текст» (или «! текст» — закончен с предупреждением).
    if ($Warning) { Write-Log "[внимание] $Text" } else { Write-Log "[готово] $Text" }
    $ui = $script:Ui
    if (-not $ui) { return }
    Stop-UiSpinner
    if ($Warning) { Write-UiLine '!' Yellow $Text Yellow } else { Write-UiLine $ui.Ok Green $Text $ui.Fg }
}

function Write-UiWarning([string]$Text) {
    # Предупреждение посреди шага: шаг продолжается.
    Write-Log "[внимание] $Text"
    if ($script:Ui) { Write-UiLine '!' Yellow $Text Yellow }
}

function Write-UiNote([string]$Text) {
    Write-Log "[сведения] $Text"
    if ($script:Ui) { Write-UiLine '•' DarkGray $Text DarkGray }
}

function Close-Ui {
    if (-not $script:Ui) { return }
    Stop-UiSpinner
    [Console]::ForegroundColor = $script:Ui.Fg
    try { [Console]::OutputEncoding = $script:Ui.Encoding } catch { }
    if ($null -ne $script:Ui.InputMode) {
        try { [void][NitiConsoleMode]::SetConsoleMode([NitiConsoleMode]::GetStdHandle(-10), $script:Ui.InputMode) } catch { }
    }
}

trap {
    # Непредвиденная ошибка: подробности — в журнал, на экран — понятная фраза. Код, как и раньше, 1.
    Write-Log "Исключение: $($_ | Out-String)"
    Fail 1 "непредвиденная ошибка: $($_.Exception.Message)" 'Подробности — в журнале; если ошибка повторяется, напишите в поддержку и приложите журнал.'
}
Show-UiHeader '    Ариадна · обновление индекса конфигурации 1С'

# ---------------------------------------------------------------- параметры
if (-not $SkipDump) {
    if ([bool]$InfoBaseFile -eq [bool]$InfoBaseServer) {
        Fail 3 'Укажите базу: -InfoBaseFile (файловая) или -InfoBaseServer (серверная), что-то одно'
    }
    if ($ServerDump -and -not $InfoBaseServer) { Fail 3 '-ServerDump — только для серверной базы' }
    if (-not $Platform) {
        $Platform = Get-ChildItem -Path "$env:ProgramFiles\1cv8\*\bin\1cv8.exe", "${env:ProgramFiles(x86)}\1cv8\*\bin\1cv8.exe" -ErrorAction SilentlyContinue |
            Sort-Object { [version]($_.Directory.Parent.Name -replace '[^\d\.]', '') } -Descending |
            Select-Object -First 1 -ExpandProperty FullName
    }
    if (-not $Platform -or -not (Test-Path $Platform)) { Fail 3 'Не найден 1cv8.exe — укажите -Platform' }
}
if (-not (Get-Command curl.exe -ErrorAction SilentlyContinue)) { Fail 3 'Нужен curl.exe (есть в Windows 10 1803 и новее)' }
$AriadnaUrl = $AriadnaUrl.TrimEnd('/')
$CurlErrors = Join-Path $LogDir 'curl_errors.txt'

function Invoke-Curl([object[]]$CurlArgs) {
    # curl.exe; его сообщения об ошибках — в журнал, а не поверх экрана.
    Remove-Item -LiteralPath $CurlErrors -ErrorAction SilentlyContinue
    $output = & curl.exe --stderr $CurlErrors @CurlArgs
    if (Test-Path -LiteralPath $CurlErrors) {
        Get-Content -LiteralPath $CurlErrors -Encoding UTF8 | Where-Object { $_ } | ForEach-Object { Write-Log "  curl: $_" }
    }
    return $output
}

# Что выгружаем и куда: основная конфигурация и расширения — свой каталог и свой источник.
$Extensions = @($Extensions | ForEach-Object { $_ -split ',' } | ForEach-Object { $_.Trim() } | Where-Object { $_ })
$extMap = @{}
foreach ($pair in ($ExtensionSources | ForEach-Object { $_ -split ',' } | Where-Object { $_.Trim() })) {
    $kv = $pair -split '=', 2
    if ($kv.Count -ne 2 -or -not $kv[0].Trim() -or -not $kv[1].Trim()) {
        Fail 3 "-ExtensionSources: ожидается «Имя=источник», получено «$pair»"
    }
    $extMap[$kv[0].Trim()] = $kv[1].Trim()
}
function Get-SourceId([string]$Name) {
    # Источник Ариадны для расширения: само имя, если влезает в 64 байта UTF-8 (≈30 русских
    # букв); иначе начало имени + «_» + 6 знаков SHA-256 полного имени — тот же при каждом
    # запуске. Правило то же, что в update_from_infobase.sh.
    $utf8 = New-Object System.Text.UTF8Encoding $false
    if ($utf8.GetByteCount($Name) -le 64) { return $Name }
    $sha = [System.Security.Cryptography.SHA256]::Create()
    $hash = -join ($sha.ComputeHash($utf8.GetBytes($Name))[0..2] | ForEach-Object { $_.ToString('x2') })
    $prefix = ''
    foreach ($c in $Name.ToCharArray()) {
        if ($utf8.GetByteCount($prefix + $c) -gt 57) { break }
        $prefix += $c
    }
    return "${prefix}_$hash"
}

$Items = @([pscustomobject]@{ Name = ''; Dir = (Join-Path $DumpDir 'config'); Source = $Source })
foreach ($ext in $Extensions) {
    $sid = if ($extMap.ContainsKey($ext)) { $extMap[$ext] } else { Get-SourceId $ext }
    $Items += [pscustomobject]@{ Name = $ext; Dir = (Join-Path $DumpDir "ext\$ext"); Source = $sid; Auto = $false }
}
$ExcludeExtensions = @($ExcludeExtensions | ForEach-Object { $_ -split ',' } | ForEach-Object { $_.Trim() } | Where-Object { $_ })
# Все расширения базы — в отдельный каталог: он выгружается заново каждый раз,
# чтобы удалённое из базы расширение не передавалось дальше.
$AutoExtensions = (-not $NoExtensions) -and $Extensions.Count -eq 0
$AllExtDir = Join-Path $DumpDir 'ext-all'

# ---------------------------------------------------------------- выгрузка
function Invoke-Dump($Item) {
    New-Item -ItemType Directory -Force -Path $Item.Dir | Out-Null
    $what = if ($Item.Name) { "расширение «$($Item.Name)»" } else { 'конфигурацию' }
    $out = Join-Path $LogDir 'designer.log'
    $result = Join-Path $LogDir 'designer_result.txt'
    Remove-Item $result -ErrorAction SilentlyContinue
    $argv = @('DESIGNER')
    if ($InfoBaseFile) { $argv += @('/F', "`"$InfoBaseFile`"") } else { $argv += @('/S', "`"$InfoBaseServer`"") }
    if ($User) { $argv += @('/N', "`"$User`"") }
    if ($Password) { $argv += @('/P', "`"$Password`"") }
    $argv += @('/DisableStartupDialogs', '/DisableStartupMessages',
               '/DumpConfigToFiles', "`"$($Item.Dir)`"")
    if ($Item.Name) { $argv += @('-Extension', "`"$($Item.Name)`"") }
    # -update требует ConfigDumpInfo.xml прошлой выгрузки: без него — полная.
    $incremental = Test-Path (Join-Path $Item.Dir 'ConfigDumpInfo.xml')
    if ($incremental) { $argv += @('-update', '-force') }
    if ($ServerDump) { $argv += '-Server' }
    $argv += @('/Out', "`"$out`"", '/DumpResult', "`"$result`"")
    Write-Log ("Выгрузка: {0} ({1})" -f $what, $(if ($incremental) { 'только изменения' } else { 'полная' }))
    $title = if ($Item.Name) { "Выгрузка расширения «$($Item.Name)» из базы 1С" } else { 'Выгрузка конфигурации из базы 1С' }
    if (-not $incremental) { $title += ' (первая — полная, это дольше)' }
    Start-UiStep $title
    $p = Start-Process -FilePath $Platform -ArgumentList $argv -Wait -PassThru -WindowStyle Hidden
    $code = if (Test-Path $result) { (Get-Content $result -Raw).Trim() } else { '' }
    if ($p.ExitCode -ne 0 -or $code -ne '0') {
        if (Test-Path $out) { Get-Content $out -Encoding UTF8 -Tail 30 | ForEach-Object { Write-Log "  1С: $_" } }
        Fail 1 ("Выгрузка не удалась: {0}, код {1}, результат «{2}». Журнал Конфигуратора: {3}" -f $what, $p.ExitCode, $code, $out)
    }
    Complete-UiStep $(if ($Item.Name) { "Расширение «$($Item.Name)» выгружено" } else { 'Конфигурация выгружена' })
}

function Invoke-DumpAllExtensions {
    # Сбой здесь не останавливает обновление основной конфигурации: только предупреждение.
    if (Test-Path $AllExtDir) { Remove-Item -LiteralPath $AllExtDir -Recurse -Force }
    New-Item -ItemType Directory -Force -Path $AllExtDir | Out-Null
    $out = Join-Path $LogDir 'designer_ext.log'
    $result = Join-Path $LogDir 'designer_ext_result.txt'
    Remove-Item $result -ErrorAction SilentlyContinue
    $argv = @('DESIGNER')
    if ($InfoBaseFile) { $argv += @('/F', "`"$InfoBaseFile`"") } else { $argv += @('/S', "`"$InfoBaseServer`"") }
    if ($User) { $argv += @('/N', "`"$User`"") }
    if ($Password) { $argv += @('/P', "`"$Password`"") }
    $argv += @('/DisableStartupDialogs', '/DisableStartupMessages',
               '/DumpConfigToFiles', "`"$AllExtDir`"", '-AllExtensions')
    if ($ServerDump) { $argv += '-Server' }
    $argv += @('/Out', "`"$out`"", '/DumpResult', "`"$result`"")
    Write-Log 'Выгрузка: все расширения базы'
    Start-UiStep 'Выгрузка расширений из базы 1С'
    $p = Start-Process -FilePath $Platform -ArgumentList $argv -Wait -PassThru -WindowStyle Hidden
    $code = if (Test-Path $result) { (Get-Content $result -Raw).Trim() } else { '' }
    if ($p.ExitCode -ne 0 -or $code -ne '0') {
        if (Test-Path $out) { Get-Content $out -Encoding UTF8 -Tail 10 | ForEach-Object { Write-Log "  1С: $_" } }
        Write-Log ("ПРЕДУПРЕЖДЕНИЕ: расширения не выгружены (код {0}, результат «{1}»); обновляется только основная конфигурация" -f $p.ExitCode, $code)
        Remove-Item -LiteralPath $AllExtDir -Recurse -Force -ErrorAction SilentlyContinue
        Complete-UiStep 'Расширения не выгрузились — обновляется только основная конфигурация' -Warning
        return
    }
    Complete-UiStep 'Расширения выгружены'
}

if (-not $SkipDump) {
    Write-Log "Платформа: $Platform"
    foreach ($item in $Items) { Invoke-Dump $item }
    if ($AutoExtensions) { Invoke-DumpAllExtensions }
}
function Get-ExtensionName([string]$Dir) {
    # Имя конфигурации расширения из его Configuration.xml (до списка объектов) или пусто.
    $text = Get-Content -LiteralPath (Join-Path $Dir 'Configuration.xml') -Raw -Encoding UTF8
    $props = ($text -split '<ChildObjects>', 2)[0]
    if ($props -match '<Name>([^<]*)</Name>') { return $Matches[1].Trim() }
    return ''
}

if ($AutoExtensions -and (Test-Path $AllExtDir)) {
    foreach ($dir in (Get-ChildItem -LiteralPath $AllExtDir -Directory | Sort-Object Name)) {
        if (-not (Test-Path (Join-Path $dir.FullName 'Configuration.xml'))) { continue }
        if ($ExcludeExtensions -contains $dir.Name) { Write-Log "Расширение «$($dir.Name)» пропущено"; continue }
        # Имя внутри выгрузки: расширение Тесея могли загрузить в чужое расширение базы.
        $inner = Get-ExtensionName $dir.FullName
        if ($inner -and $ExcludeExtensions -contains $inner) { Write-Log "Расширение «$($dir.Name)» пропущено: в нём «$inner»"; continue }
        $sid = if ($extMap.ContainsKey($dir.Name)) { $extMap[$dir.Name] } else { Get-SourceId $dir.Name }
        $Items += [pscustomobject]@{ Name = $dir.Name; Dir = $dir.FullName; Source = $sid; Auto = $true }
    }
    $found = @($Items | Where-Object { $_.Auto } | ForEach-Object { $_.Name })
    Write-Log ("Расширения базы: {0}" -f $(if ($found) { $found -join ', ' } else { 'нет' }))
    Write-UiNote ("Расширения базы: {0}" -f $(if ($found) { $found -join ', ' } else { 'нет' }))
}

# ---------------------------------------------------------------- передача и индексация
function Get-DcsTemplates([string]$Dir) {
    # Схемы компоновки: <объект>\Templates\<Имя>\Ext\Template.xml, если в описании
    # макета <объект>\Templates\<Имя>.xml вид DataCompositionSchema. Правило то же,
    # что у сервера и build_delta.py. Результат — полные пути (без учёта регистра).
    $set = New-Object 'System.Collections.Generic.HashSet[string]' ([StringComparer]::OrdinalIgnoreCase)
    Get-ChildItem -Path $Dir -Recurse -File -Filter 'Template.xml' | ForEach-Object {
        $ext = $_.Directory
        $tpl = $ext.Parent
        if ($ext.Name -ne 'Ext' -or -not $tpl -or $tpl.Parent.Name -ne 'Templates') { return }
        $meta = Join-Path $tpl.Parent.FullName ($tpl.Name + '.xml')
        if ((Test-Path -LiteralPath $meta) -and
            (Select-String -LiteralPath $meta -SimpleMatch -Quiet '<TemplateType>DataCompositionSchema</TemplateType>')) {
            [void]$set.Add($_.FullName)
        }
    }
    return ,$set
}

function New-SlimZip([string]$Dir, [string]$ZipPath) {
    # ZIP без макетов (Template.*), кроме схем компоновки, и без поставки (Ext\ParentConfigurations):
    # .NET ZipArchive, архивы больше 2 ГБ тоже.
    Add-Type -AssemblyName System.IO.Compression, System.IO.Compression.FileSystem
    if (Test-Path $ZipPath) { Remove-Item $ZipPath }
    $root = (Resolve-Path $Dir).Path.TrimEnd('\') + '\'
    $dcs = Get-DcsTemplates $Dir
    $zip = [System.IO.Compression.ZipFile]::Open($ZipPath, 'Create')
    try {
        Get-ChildItem -Path $Dir -Recurse -File |
            Where-Object { $_.Name -notlike 'Template.*' -or $dcs.Contains($_.FullName) } | ForEach-Object {
            $rel = $_.FullName.Substring($root.Length).Replace('\', '/')
            # Поставка (файлы .cf поставщика, у крупных типовых больше гигабайта) Ариадне не нужна.
            if ($rel -like 'Ext/ParentConfigurations/*') { return }
            [System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile(
                $zip, $_.FullName, $rel, [System.IO.Compression.CompressionLevel]::Fastest) | Out-Null
        }
    } finally { $zip.Dispose() }
}

function Test-LostResponse([string]$Status) {
    # Ответ не дошёл: обрыв (000), промежуточный 1xx («100 Continue» без итогового ответа —
    # прокси закрыл молчащее соединение, пока сервер применял выгрузку и индексировал), 502/504.
    return ($Status -in @('000', '502', '504') -or $Status -match '^1\d\d$')
}

function Get-ManifestVersion([string]$Base) {
    # Версия манифеста источника; $null — манифест недоступен (идёт индексация — 409, старый сервер — 404).
    $check = Join-Path $LogDir 'manifest_check.json'
    $auth = if ($Token) { @('-H', "Authorization: Bearer $Token") } else { @() }
    $code = Invoke-Curl (@('-sS', '-o', $check, '-w', '%{http_code}', '--max-time', '60') + $auth + "$Base/manifest")
    if ($code -ne '200') { return $null }
    try { return (Get-Content $check -Raw -Encoding UTF8 | ConvertFrom-Json).version } catch { return $null }
}

function Invoke-Refresh($Item, [string]$ZipPath) {
    $base = "$AriadnaUrl/api/projects/$([uri]::EscapeDataString($Project))/sources/$([uri]::EscapeDataString($Item.Source))"
    $url = "$base/refresh"
    $resp = Join-Path $LogDir 'ariadna_response.json'
    # Версия до передачи: по её смене видно, что архив применён, если ответ потеряется.
    $before = if ($ZipPath) { Get-ManifestVersion $base } else { $null }
    $curl = @('-sS', '-o', $resp, '-w', '%{http_code}', '-X', 'POST',
              '-F', 'wait=1', '-F', "timeout=$($TimeoutMinutes * 60)",
              '--max-time', "$($TimeoutMinutes * 60 + 600)")
    if ($Token) { $curl += @('-H', "Authorization: Bearer $Token") }
    if ($ZipPath) {
        $curl += @('-F', "xml_archive=@$ZipPath;type=application/zip")
        Update-UiStep "$(Get-ItemLabel $Item): передача $(Format-Size (Get-Item $ZipPath).Length) и индексация на сервере"
    }
    $status = Invoke-Curl ($curl + $url)
    $body = if (Test-Path $resp) { Get-Content $resp -Raw -Encoding UTF8 } else { '' }
    if ((Test-LostResponse $status) -and $before) {
        Write-Log "Ответ на передачу не получен (HTTP $status); проверяю, применилась ли выгрузка"
        $stopwatch = [System.Diagnostics.Stopwatch]::StartNew()
        $same = 0
        while ($stopwatch.Elapsed.TotalMinutes -lt $TimeoutMinutes) {
            $version = Get-ManifestVersion $base
            if ($version -and $version -ne $before) {
                $projectUrl = $base -replace '/sources/[^/]+$', ''
                $auth = if ($Token) { @('-H', "Authorization: Bearer $Token") } else { @() }
                $state = Invoke-Curl (@('-sS', '--max-time', '60') + $auth + "$projectUrl/status") | ConvertFrom-Json
                if ($state.status -eq 'ready') {
                    Write-Log "Источник «$($Item.Source)»: выгрузка применена, индексация завершена (ответ на передачу был потерян)"
                    Complete-UiStep "$(Get-ItemLabel $Item): передано и проиндексировано"
                    return
                }
                break
            }
            # Та же версия дольше двух минут — архив не применён.
            if ($version) { $same++; if ($same -ge 8) { break } }
            Start-Sleep -Seconds 15
        }
    }
    if ($status -ne '200') { Fail 2 "Ариадна ответила $status на обновление источника «$($Item.Source)»: $body" }
    $json = $body | ConvertFrom-Json
    Write-Log ("Источник «{0}»: {1}, {2} с; модулей {3}, процедур {4}" -f $Item.Source, $json.status,
               $json.duration_sec, $json.index.total_modules, $json.index.total_procedures)
    Complete-UiStep "$(Get-ItemLabel $Item): передано и проиндексировано"
}

function Test-DeltaApplied([string]$Base, [string]$TargetVersion, [long]$Deadline) {
    # Манифест отдаётся, когда проект не индексируется (иначе 409); версия совпала
    # с целевой — разница применена. Затем статус проекта: ready — индекс готов.
    $check = Join-Path $LogDir 'manifest_check.json'
    $auth = if ($Token) { @('-H', "Authorization: Bearer $Token") } else { @() }
    while ($script:DeltaStopwatch.ElapsedMilliseconds -lt $Deadline) {
        $code = Invoke-Curl (@('-sS', '-o', $check, '-w', '%{http_code}', '--max-time', '60') + $auth + "$Base/manifest")
        if ($code -eq '200') {
            $version = (Get-Content $check -Raw -Encoding UTF8 | ConvertFrom-Json).version
            if ($version -ne $TargetVersion) { return $false }
            $projectUrl = $Base -replace '/sources/[^/]+$', ''
            $state = Invoke-Curl (@('-sS', '--max-time', '60') + $auth + "$projectUrl/status") | ConvertFrom-Json
            return ($state.status -eq 'ready')
        }
        Start-Sleep -Seconds 15
    }
    return $false
}

function Test-Python([string]$Exe) {
    # Запускается ли: антивирус и правила компании могут запретить, а в WindowsApps лежит заглушка Магазина.
    # Предупреждения Python в stderr — не отказ (при Stop PowerShell 5.1 счёл бы их ошибкой).
    $ErrorActionPreference = 'Continue'
    try { & $Exe -c 'import sys, json, hashlib, zipfile; sys.exit(sys.version_info < (3, 8))' 2>$null | Out-Null } catch { return $false }
    return ($LASTEXITCODE -eq 0)
}

function Get-Sha256([string]$Path) {
    # Не Get-FileHash: запущенный из PowerShell 7, Windows PowerShell находит чужой модуль и команду не загружает.
    $sha = [Security.Cryptography.SHA256]::Create()
    $stream = [IO.File]::OpenRead($Path)
    try { return [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-', '').ToLower() }
    finally { $stream.Dispose(); $sha.Dispose() }
}

function Get-Python {
    # Python собирает разницу (build_delta.py): из PATH, иначе переносной в папке робота. Переносной один раз
    # скачивается из кабинета, которым поставлен робот (config.json рядом с bin), со сверкой SHA-256; в системе
    # ничего не устанавливается. Нет и его — $null: передаётся вся выгрузка, обновление не срывается.
    if ($script:PythonChecked) { return $script:PythonExe }
    $script:PythonChecked = $true
    $script:PythonExe = $null
    foreach ($cmd in @(Get-Command python.exe -All -ErrorAction SilentlyContinue)) {
        if ($cmd.Source -notlike '*\WindowsApps\*' -and (Test-Python $cmd.Source)) { $script:PythonExe = $cmd.Source; return $script:PythonExe }
    }
    $own = Join-Path $PSScriptRoot 'python'
    $exe = Join-Path $own 'python.exe'
    if ((Test-Path -LiteralPath $exe) -and (Test-Python $exe)) { $script:PythonExe = $exe; return $exe }
    $settings = Join-Path (Split-Path -Parent $PSScriptRoot) 'config.json'
    if (-not (Test-Path -LiteralPath $settings) -or -not [Environment]::Is64BitOperatingSystem) { return $null }
    $zip = Join-Path $PSScriptRoot 'python.zip'
    $new = Join-Path $PSScriptRoot 'python.new'
    $blocked = Join-Path $PSScriptRoot 'python.blocked'
    try {
        $portal = (Get-Content -LiteralPath $settings -Raw -Encoding UTF8 | ConvertFrom-Json).portal
        if (-not $portal) { return $null }
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
        $python = (Invoke-RestMethod -Uri "$portal/downloads/manifest.json" -UseBasicParsing -TimeoutSec 30).python
        $want = ([string]$python.sha256).ToLower()
        if ($want -notmatch '^[0-9a-f]{64}$' -or [string]$python.name -notmatch '^[A-Za-z0-9._-]+$') { return $null }
        # Этот же архив уже не запустился здесь (запрет): не скачивать его каждую ночь.
        if ((Test-Path -LiteralPath $blocked) -and (Get-Content -LiteralPath $blocked -Raw).Trim() -eq $want) { return $null }
        Write-Log 'Python не найден: скачивается переносной в папку робота'
        $code = Invoke-Curl @('-sS', '-o', $zip, '-w', '%{http_code}', '--connect-timeout', '20', '--max-time', '600', "$portal/downloads/$($python.name)")
        if ($code -ne '200') { throw "HTTP $code" }
        if ((Get-Sha256 $zip) -ne $want) { throw 'контрольная сумма не совпала' }
        Remove-Item -LiteralPath $new, $own -Recurse -Force -ErrorAction SilentlyContinue
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        [System.IO.Compression.ZipFile]::ExtractToDirectory($zip, $new)
        if (-not (Test-Python (Join-Path $new 'python.exe'))) {
            Set-Content -LiteralPath $blocked -Value $want -Encoding ASCII
            throw 'не запускается на этом компьютере (антивирус или правила запуска программ)'
        }
        Move-Item -LiteralPath $new -Destination $own
        Write-Log 'Переносной Python готов: передаются только изменения'
        $script:PythonExe = $exe
    } catch {
        Write-Log "Переносной Python не поставлен: $($_.Exception.Message)"
    } finally {
        Remove-Item -LiteralPath $zip, $new -Recurse -Force -ErrorAction SilentlyContinue
    }
    return $script:PythonExe
}

function Invoke-DeltaRefresh($Item, [int]$Number, [int]$Attempt = 1, [long]$Deadline = 0) {
    if ($Deadline -eq 0) {
        $script:DeltaStopwatch = [System.Diagnostics.Stopwatch]::StartNew()
        $Deadline = $TimeoutMinutes * 60000
    }
    $base = "$AriadnaUrl/api/projects/$([uri]::EscapeDataString($Project))/sources/$([uri]::EscapeDataString($Item.Source))"
    $manifest = Join-Path $LogDir "manifest_$Number.json"
    $target = Join-Path $LogDir "target_$Number.json"
    $zip = Join-Path $DumpDir "delta_$Number.zip"
    $resp = Join-Path $LogDir 'ariadna_response.json'
    $getArgs = @('-sS', '-o', $manifest, '-w', '%{http_code}')
    if ($Token) { $getArgs += @('-H', "Authorization: Bearer $Token") }
    do {
        $getRemaining = [Math]::Max(1, [int][Math]::Ceiling(($Deadline - $script:DeltaStopwatch.ElapsedMilliseconds) / 1000))
        $getTimeout = [Math]::Min(60, $getRemaining)
        $getArgsWithTimeout = $getArgs + @('--max-time', "$getTimeout")
        $status = Invoke-Curl ($getArgsWithTimeout + "$base/manifest")
        if ($status -ne '409' -or $script:DeltaStopwatch.ElapsedMilliseconds -ge $Deadline) { break }
        Write-Log 'Источник занят; повтор запроса манифеста через 5 секунд'
        Start-Sleep -Seconds 5
    } while ($true)
    if ($status -eq '404') { return $false }
    if ($status -ne '200') { Fail 2 "Ошибка получения манифеста: HTTP $status" }
    $python = Get-Python
    if (-not $python) { return $false }
    Update-UiStep "$(Get-ItemLabel $Item): сравнение файлов с Ариадной"
    $built = & $python (Join-Path $PSScriptRoot 'build_delta.py') $Item.Dir $manifest $zip $target
    if ($LASTEXITCODE -ne 0) { Fail 2 'Не удалось собрать разницу' }
    $changed = try { ($built | Select-Object -Last 1 | ConvertFrom-Json).changed } catch { '?' }
    $baseVersion = (Get-Content $manifest -Raw -Encoding UTF8 | ConvertFrom-Json).version
    $targetVersion = (Get-Content $target -Raw -Encoding UTF8 | ConvertFrom-Json).version
    if ($baseVersion -and $baseVersion -eq $targetVersion) {
        # Файлы в Ариадне те же, что в выгрузке: передавать и переиндексировать нечего.
        Write-Log "Источник $($Item.Source): без изменений"
        Complete-UiStep "$(Get-ItemLabel $Item): без изменений"
        Remove-Item $zip -ErrorAction SilentlyContinue
        return $true
    }
    Write-Log ("Источник {0}: передаётся разница — файлов {1}, {2:N1} МБ" -f $Item.Source, $changed,
               ((Get-Item $zip).Length / 1MB))
    $script:Ui_Delta = "изменённых файлов {0}, {1}" -f $changed, (Format-Size (Get-Item $zip).Length)
    Update-UiStep "$(Get-ItemLabel $Item): передаются изменения ($script:Ui_Delta)"
    # reindex=0: Ариадна только применяет разницу; проект переиндексируется один раз в конце.
    $curl = @('-sS', '-o', $resp, '-w', '%{http_code}', '-X', 'POST', '-F', 'reindex=0',
              '-F', 'wait=1', '-F', "base_version=$baseVersion", '-F', "target_manifest=<$target",
              '-F', "delta_archive=@$zip;type=application/zip")
    if ($Token) { $curl += @('-H', "Authorization: Bearer $Token") }
    do {
        $leftMs = $Deadline - $script:DeltaStopwatch.ElapsedMilliseconds
        if ($leftMs -le 0) { Fail 2 'Истёк общий тайм-аут обновления до отправки разницы' }
        $remaining = [Math]::Max(1, [int][Math]::Ceiling($leftMs / 1000))
        $postArgs = $curl + @('-F', "timeout=$remaining", '--max-time', "$($remaining + 60)")
        $status = Invoke-Curl ($postArgs + "$base/delta")
        $body = if (Test-Path $resp) { Get-Content $resp -Raw -Encoding UTF8 } else { '' }
        if ($status -eq '409' -and $Attempt -eq 1 -and $body -match 'изменил') {
            Write-Log 'Манифест изменился во время передачи; пересобираю разницу'
            return (Invoke-DeltaRefresh $Item $Number 2 $Deadline)
        }
        if ($status -ne '409' -or $script:DeltaStopwatch.ElapsedMilliseconds -ge $Deadline) { break }
        Write-Log 'Источник занят; повтор запроса через 5 секунд'
        Start-Sleep -Seconds 5
    } while ($true)
    if (Test-LostResponse $status) {
        # Ответ не дошёл (обрыв сети, прокси): разница могла примениться, а
        # индексация — идти дальше. Ждём, пока сервер отдаст манифест, и сверяем версию.
        Write-Log "Ответ на передачу не получен (HTTP $status); проверяю, применилась ли разница"
        if (Test-DeltaApplied $base $targetVersion $Deadline) {
            $script:NeedReindex = $true
            Write-Log "Источник $($Item.Source): разница применена (ответ на передачу был потерян)"
            Complete-UiStep "$(Get-ItemLabel $Item): изменения переданы ($script:Ui_Delta)"
            Remove-Item $zip -ErrorAction SilentlyContinue
            return $true
        }
    }
    if ($status -ne '200') { Fail 2 "Ошибка обновления источника: HTTP $status; $body" }
    $json = $body | ConvertFrom-Json
    if ($json.status -eq 'applied') {
        $script:NeedReindex = $true
        Write-Log ("Источник {0}: разница принята за {1} с, индексация — после всех источников" -f $Item.Source, $json.duration_sec)
        Complete-UiStep "$(Get-ItemLabel $Item): изменения переданы ($script:Ui_Delta)"
    } else {
        # Ариадна без reindex=0 (старая версия) индексирует сразу.
        Write-Log ("Источник {0}: {1}, {2} с; модулей {3}, процедур {4}" -f $Item.Source, $json.status,
                   $json.duration_sec, $json.index.total_modules, $json.index.total_procedures)
        Complete-UiStep "$(Get-ItemLabel $Item): изменения переданы и проиндексированы"
    }
    Remove-Item $zip -ErrorAction SilentlyContinue
    return $true
}

function Get-ProjectStatus {
    # Состояние проекта или $null (нет ответа, старая Ариадна без маршрута).
    $out = Join-Path $LogDir 'project_status.json'
    $curlArgs = @('-sS', '-o', $out, '-w', '%{http_code}', '--max-time', '60')
    if ($Token) { $curlArgs += @('-H', "Authorization: Bearer $Token") }
    $code = Invoke-Curl ($curlArgs + "$AriadnaUrl/api/projects/$([uri]::EscapeDataString($Project))/status")
    if ($code -ne '200') { return $null }
    try { return (Get-Content $out -Raw -Encoding UTF8 | ConvertFrom-Json) } catch { return $null }
}

function Invoke-ProjectReindex {
    # Одна переиндексация проекта после всех источников — если разница принята без
    # индексации сейчас или в прерванном прошлом запуске (pending_reindex), либо
    # прошлая индексация закончилась ошибкой.
    $state = Get-ProjectStatus
    if ($null -eq $state) { return }
    if (-not ($script:NeedReindex -or $state.pending_reindex -eq $true -or $state.status -eq 'error')) { return }
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $limit = $TimeoutMinutes * 60000
    $url = "$AriadnaUrl/api/projects/$([uri]::EscapeDataString($Project))/reindex"
    $resp = Join-Path $LogDir 'reindex_response.json'
    $curlArgs = @('-sS', '-o', $resp, '-w', '%{http_code}', '-X', 'POST', '--max-time', '120',
              '-H', 'Accept: application/json')
    if ($Token) { $curlArgs += @('-H', "Authorization: Bearer $Token") }
    Write-Log 'Переиндексация проекта'
    Start-UiStep 'Обновление индекса Ариадны'
    while ($true) {
        $code = Invoke-Curl ($curlArgs + $url)
        $answer = if (Test-Path $resp) { Get-Content $resp -Raw -Encoding UTF8 } else { '' }
        $started = $code -eq '200' -and $answer -notmatch 'already_running'
        if ($started) { break }
        if (($code -ne '200' -and $code -ne '409') -or $sw.ElapsedMilliseconds -ge $limit) {
            Fail 2 "Не удалось запустить переиндексацию проекта: HTTP $code; $answer"
        }
        # Идёт другая индексация (Web UI, ночная задача) — дождаться и запустить свою:
        # уже идущая могла начаться до того, как приняты наши разницы.
        Start-Sleep -Seconds 10
    }
    # Время в очереди Ариадны (progress_phase = queued) в таймаут не входит: он считает только
    # саму индексацию. Старая Ариадна полей очереди не шлёт — тогда всё как раньше.
    $minute = 0
    $poll = if ($env:ARIADNA_POLL_SEC) { [double]$env:ARIADNA_POLL_SEC } else { 5.0 }
    $queueCap = if ($env:ARIADNA_QUEUE_CAP_SEC) { [long]$env:ARIADNA_QUEUE_CAP_SEC * 1000 } else { 21600000 }
    if ($env:ARIADNA_TIMEOUT_SEC) { $limit = [long]$env:ARIADNA_TIMEOUT_SEC * 1000 }
    $queuedMs = 0; $tick = $sw.ElapsedMilliseconds; $lastPos = $null; $lastStage = ''
    $stages = @{ scanning = 'просмотр файлов'; metadata = 'метаданные'; bsl = 'модули'; bsl_full = 'модули'
                 factory_functions = 'модули'; resolving = 'связи вызовов'; cards = 'поиск по описанию'
                 platform_check = 'проверка вызовов платформы'; base = 'сравнение с типовой' }
    while ($true) {
        Start-Sleep -Milliseconds ([int]($poll * 1000))
        $now = $sw.ElapsedMilliseconds
        $state = Get-ProjectStatus
        if ($state -and $state.status -ne 'indexing') { break }
        if ($state -and $state.progress_phase -eq 'queued') {
            $queuedMs += $now - $tick
            $pos = $state.queue_position
            if ($null -ne $pos -and $pos -is [ValueType] -and $pos -ne $lastPos) {
                $lastPos = $pos
                Write-UiNote ("Ариадна: в очереди на переиндексацию, позиция {0}" -f $pos)
            }
            if ($queuedMs -ge $queueCap) {
                Fail 2 ("Переиндексация стоит в очереди Ариадны дольше {0} ч; останавливаюсь. Запустите робота позже" -f [int]($queueCap / 3600000))
            }
        }
        if ($state -and $stages.ContainsKey([string]$state.progress_phase)) {
            # Этап и доля — строкой не чаще, чем через 10 %.
            $stage = $stages[[string]$state.progress_phase]
            if ([long]$state.progress_total -gt 0 -and $state.progress_phase -like 'bsl*') {
                $stage += " $([Math]::Min(100, [Math]::Floor(10 * [long]$state.progress_current / [long]$state.progress_total) * 10)) %"
            }
            if ($stage -ne $lastStage) { $lastStage = $stage; Update-UiStep "Обновление индекса Ариадны: $stage" }
        }
        $tick = $now
        $active = $now - $queuedMs
        if ($active -ge $limit) { Fail 2 "Переиндексация не закончилась за $TimeoutMinutes мин" }
        $cur = [int]($active / 60000)
        if ($cur -gt $minute -and -not $script:Ui) { $minute = $cur; Write-Host "  … идёт переиндексация $minute мин" }
    }
    if ($state.status -ne 'ready') { Fail 2 "Переиндексация проекта завершилась ошибкой: $($state.error)" }
    Write-Log ("Проект переиндексирован за {0:N0} с" -f ($sw.ElapsedMilliseconds / 1000))
    Complete-UiStep ("Индекс Ариадны обновлён за {0}" -f (Format-Duration $sw.Elapsed))
}

function Format-Size([long]$Bytes) {
    if ($Bytes -lt 1MB) { return '{0:N0} КБ' -f [Math]::Max(1, [Math]::Ceiling($Bytes / 1KB)) }
    return '{0:N1} МБ' -f ($Bytes / 1MB)
}

function Format-Duration([TimeSpan]$Span) {
    if ($Span.TotalSeconds -lt 60) { return '{0:N0} с' -f $Span.TotalSeconds }
    return '{0} мин {1} с' -f [int][Math]::Floor($Span.TotalMinutes), $Span.Seconds
}

function Get-ItemLabel($Item) {
    # Как источник называется на экране: основная конфигурация или расширение.
    if ($Item.Name) { return "Расширение «$($Item.Name)»" }
    return 'Основная конфигурация'
}

function Get-ExtensionLabel([string]$Dir) {
    # Синоним расширения (как его видят пользователи) или пусто.
    $text = Get-Content -LiteralPath (Join-Path $Dir 'Configuration.xml') -Raw -Encoding UTF8
    $props = ($text -split '<ChildObjects>', 2)[0]
    if ($props -match '<Synonym>\s*<v8:item>\s*<v8:lang>ru</v8:lang>\s*<v8:content>([^<]*)</v8:content>') {
        return [System.Net.WebUtility]::HtmlDecode($Matches[1]).Trim()
    }
    return ''
}

function Confirm-ExtensionSource($Item) {
    # Источник-расширение в проекте: создаётся, если его нет. $false — передавать нельзя.
    $url = "$AriadnaUrl/api/projects/$([uri]::EscapeDataString($Project))/sources/$([uri]::EscapeDataString($Item.Source))/extension"
    $resp = Join-Path $LogDir 'extension_response.json'
    $labelFile = Join-Path $LogDir 'extension_label.txt'
    # Подпись — из файла в UTF-8: аргументы curl.exe в Windows PowerShell 5.1 идут в ANSI.
    # Без синонима — полное имя расширения: идентификатор источника бывает укорочен.
    $label = Get-ExtensionLabel $Item.Dir
    if (-not $label) { $label = $Item.Name }
    [System.IO.File]::WriteAllText($labelFile, $label, (New-Object System.Text.UTF8Encoding $false))
    $auth = if ($Token) { @('-H', "Authorization: Bearer $Token") } else { @() }
    $code = Invoke-Curl (@('-sS', '-o', $resp, '-w', '%{http_code}', '-X', 'POST', '--max-time', '120') + $auth +
                         @('-F', "label=<$labelFile", $url))
    if ($code -eq '201') { Write-Log "Источник-расширение «$($Item.Source)» создан в проекте" }
    if ($code -eq '200' -or $code -eq '201') { return $true }
    $body = if (Test-Path $resp) { Get-Content $resp -Raw -Encoding UTF8 } else { '' }
    Write-Log "ПРЕДУПРЕЖДЕНИЕ: источник для расширения «$($Item.Name)» недоступен (HTTP $code): $body"
    $why = ''
    try { $why = [string]($body | ConvertFrom-Json).detail } catch { }
    if (-not $why) { $why = "ответ Ариадны HTTP $code" }
    if ($Item.Auto) { Write-UiWarning "Расширение «$($Item.Name)» не передано в Ариадну: $why" }
    # Явно перечисленные расширения (-Extensions) передаются как раньше: источник мог создать администратор.
    return (-not $Item.Auto)
}

function Send-PlatformHelp {
    # Своя копия справки клиента: книги платформы, которой выгружается база.
    # Отправляется один раз на версию; сбой не мешает обновлению индекса.
    if ($SkipPlatformHelp -or -not $Platform) { return }
    $bin = Split-Path -Parent $Platform
    $version = Split-Path -Leaf (Split-Path -Parent $bin)
    $context = Join-Path $bin 'shcntx_ru.hbk'
    if ($version -notmatch '^\d+(\.\d+){3}$' -or -not (Test-Path $context)) {
        Write-Log "Справка платформы не отправлена: нет shcntx_ru.hbk в $bin"
        return
    }
    $url = "$AriadnaUrl/api/projects/$([uri]::EscapeDataString($Project))/platform-help"
    $auth = if ($Token) { @('-H', "Authorization: Bearer $Token") } else { @() }
    $code = Invoke-Curl (@('-sS', '-o', 'NUL', '-w', '%{http_code}', '--max-time', '60') + $auth + "$url/$version")
    if ($code -eq '200') { return }
    Write-Log "Отправка справки платформы $version в Ариадну"
    Start-UiStep "Загрузка справки платформы $version"
    $resp = Join-Path $LogDir 'platform_help_response.json'
    $form = @('-F', "version=$version", '-F', "context=@$context")
    $query = Join-Path $bin 'shquery_ru.hbk'
    if (Test-Path $query) { $form += @('-F', "query=@$query") }
    $code = Invoke-Curl (@('-sS', '-o', $resp, '-w', '%{http_code}', '-X', 'POST', '--max-time', '1800') + $auth + $form + $url)
    if ($code -eq '200') {
        Write-Log "Справка платформы $version загружена"
        Complete-UiStep "Справка платформы $version загружена"
    } else {
        $body = if (Test-Path $resp) { Get-Content $resp -Raw -Encoding UTF8 } else { '' }
        Write-Log "ПРЕДУПРЕЖДЕНИЕ: справка платформы не загружена (HTTP $code): $body"
        Complete-UiStep 'Справка платформы не загрузилась — попробуем в следующий раз' -Warning
    }
}

$script:NeedReindex = $false
$n = 0
foreach ($item in $Items) {
    $n++
    if ($item.Name -and -not (Confirm-ExtensionSource $item)) { continue }
    Start-UiStep "$(Get-ItemLabel $item): отправка изменений в Ариадну"
    if (-not (Test-Path (Join-Path $item.Dir 'Configuration.xml'))) {
        Fail 2 "В $($item.Dir) нет выгрузки (Configuration.xml)"
    }
    if ($TargetRoot) {
        $target = Join-Path $TargetRoot "$($item.Source)\xml"
        Write-Log "Копирование в $target"
        # /MIR — зеркало: удалённые в базе файлы удаляются и в Ариадне.
        & robocopy.exe $item.Dir $target /MIR /XF 'Template.*' /XD logs (Join-Path $item.Dir 'Ext\ParentConfigurations') /R:2 /W:5 /NP /NFL /NDL /NJH /NJS | Out-Null
        if ($LASTEXITCODE -ge 8) { Fail 2 "robocopy завершился с кодом $LASTEXITCODE" }
        # Схемы компоновки — отдельно: /XF исключает все макеты.
        $srcRoot = (Resolve-Path $item.Dir).Path.TrimEnd('\')
        foreach ($f in (Get-DcsTemplates $item.Dir)) {
            $dst = Join-Path $target $f.Substring($srcRoot.Length + 1)
            New-Item -ItemType Directory -Force -Path (Split-Path $dst) | Out-Null
            Copy-Item -LiteralPath $f -Destination $dst -Force
        }
        Invoke-Refresh $item ''
    } elseif (-not $FullTransfer -and -not $TargetRoot) {
        if (Invoke-DeltaRefresh $item $n) { continue }
        Write-Log 'Полная передача: манифест недоступен или нет Python'
        $zip = Join-Path $DumpDir ("upload_{0}.zip" -f $n)
        Update-UiStep "$(Get-ItemLabel $item): упаковка файлов"
        New-SlimZip $item.Dir $zip
        Invoke-Refresh $item $zip
        Remove-Item $zip -ErrorAction SilentlyContinue
    } else {
        # Имя архива — латиницей: у расширений имена обычно русские, а curl.exe
        # в Windows PowerShell 5.1 получает аргументы в кодировке ANSI.
        $zip = Join-Path $DumpDir ("upload_{0}.zip" -f $n)
        Write-Log "Архив для передачи: $zip"
        Update-UiStep "$(Get-ItemLabel $item): упаковка файлов"
        New-SlimZip $item.Dir $zip
        Write-Log ("Передача {0:N0} МБ в Ариадну" -f ((Get-Item $zip).Length / 1MB))
        Invoke-Refresh $item $zip
        Remove-Item $zip -ErrorAction SilentlyContinue
    }
}
# Расширения, которых больше нет в базе, — убрать из Ариадны. Только когда выгружены все расширения
# базы (активные и нет) и выгрузка удалась: иначе список неполон.
if ($AutoExtensions -and (Test-Path $AllExtDir)) {
    $keep = @($Items | Where-Object { $_.Auto } | ForEach-Object { $_.Source }) -join ','
    $url = "$AriadnaUrl/api/projects/$([uri]::EscapeDataString($Project))/extensions/prune"
    $resp = Join-Path $LogDir 'prune_response.json'
    $keepFile = Join-Path $LogDir 'prune_keep.txt'
    [System.IO.File]::WriteAllText($keepFile, $keep, (New-Object System.Text.UTF8Encoding $false))
    $auth = if ($Token) { @('-H', "Authorization: Bearer $Token") } else { @() }
    $code = Invoke-Curl (@('-sS', '-o', $resp, '-w', '%{http_code}', '-X', 'POST', '--max-time', '300') + $auth +
                         @('-F', "keep=<$keepFile", $url))
    $body = if (Test-Path $resp) { Get-Content $resp -Raw -Encoding UTF8 } else { '' }
    if ($code -eq '200') {
        $gone = @()
        try { $gone = @(($body | ConvertFrom-Json).removed | ForEach-Object { if ($_.label) { $_.label } else { $_.id } }) } catch { }
        if ($gone.Count -gt 0) {
            Write-Log ("Удалены из Ариадны расширения, которых больше нет в базе: {0}" -f ($gone -join ', '))
            Write-UiNote ("Убраны из Ариадны (в базе их больше нет): {0}" -f ($gone -join ', '))
        }
    } elseif ($code -ne '404') {
        # 404 — Ариадна старой версии, без удаления расширений.
        Write-Log "ПРЕДУПРЕЖДЕНИЕ: удалённые из базы расширения не убраны из Ариадны (HTTP $code): $body"
    }
}
Invoke-ProjectReindex
Send-PlatformHelp
Write-Log 'Готово: индекс Ариадны обновлён'
if ($script:Ui) {
    Write-Host ''
    Write-UiBox @('Готово: индекс Ариадны обновлён') Green @([ConsoleColor]::Green)
    Write-Host "  Журнал: $RunLog" -ForegroundColor DarkGray
    Write-Host ''
    Close-Ui
}
exit 0
