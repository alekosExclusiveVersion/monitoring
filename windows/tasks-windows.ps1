# tasks-windows.ps1 — создание задач Планировщика Windows для мониторинга и db-clean.
#
# Задачи:
#   tradesoft-pricing-alert     каждые 15 минут  — pricing_alert.py --collect-only (сбор журнала)
#   tradesoft-pricing-digest-*  09:00/15:00/21:00 — pricing_digest.py (сводка 3×/сутки, B24+Telegram)
#   tradesoft-tg-support-reader каждые 10 минут   — tg_support_alert.py (оповещения ts-support)
#   tradesoft-b24-support-reader каждые 10 минут  — b24_support_alert.py (оповещения B24 chat598)
#   tradesoft-db-clean          ежедневно 21:00  — db_clean.py --commit --notify
#   tradesoft-db-clean-sweep    ежедневно 06:00/12:00/18:00 — db_clean.py --sweep --notify
#     (очистка файлов логов/журналов всех найденных БД; без удаления)
#   tradesoft-share-clean       еженедельно ВС 03:00 — clean_client_dbs.py --commit
#     (шара \\aisql\share\БД клиентов: файлы старше 3 мес по маске
#      bak/zip/rar/7z/backup/mdf/ldf + пустые папки; отчёт B24+Telegram)
#
# Все задачи выполняются через pythonw.exe (GUI-подсистема) — окна консоли не
# появляются и не мешают работе за рабочим столом.
#
# На Windows db-clean шлёт в B24/Telegram только фактическое удаление БД;
# FAIL/dryrun/нули — в db-clean.log и Windows-тост.
#
# Зависимости репозиториев на Windows (по умолчанию):
#   %USERPROFILE%\Work\scripts\monitoring   — этот пакет + notify/pricing
#   %USERPROFILE%\Work\scripts\db-clean     — db_clean.py
#   %USERPROFILE%\Work\ts-b24               — b24_client + .env (B24 webhook)
#
# Env-переменные (нужные скриптам) задаются УРОВНЕМ ПОЛЬЗОВАТЕЛЯ через
# [Environment]::SetEnvironmentVariable — планировщик их подхватит.
# Секреты берутся из Windows Credential Manager (keyring) под той же учёткой.

[CmdletBinding()]
param(
    [string]$MonitoringRepo = "$env:USERPROFILE\Work\scripts\monitoring",
    [string]$DbCleanRepo    = "$env:USERPROFILE\Work\scripts\db-clean",
    [string]$B24Repo        = "$env:USERPROFILE\Work\ts-b24",
    [string]$PsaRepo        = "$env:USERPROFILE\Work\scripts\parallels-sql-admins",
    [string]$LogDir         = "$env:USERPROFILE\Work\logs"
)

$ErrorActionPreference = "Stop"
$venvPyw = "$MonitoringRepo\.venv\Scripts\pythonw.exe"
if (-not (Test-Path $venvPyw)) { throw "venv pythonw не найден: $venvPyw" }
if (-not (Test-Path $PsaRepo)) { throw "каталог parallels-sql-admins не найден: $PsaRepo" }

New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

# --- env уровня пользователя (виден планировщику и скриптам) -----------------
$env_map = @{
    PSA_REPO                  = $PsaRepo
    B24_REPO                  = $B24Repo
    MONITORING_REPO           = $MonitoringRepo
    TS_B24                    = "$B24Repo\scripts"
    AISQL_HOST                = "aisql.tradesoft.corp\supportsql"
    DB_CLEAN_LOG              = "$LogDir\db-clean.log"
    DB_CLEAN_SIGNALS          = "$LogDir\corp-vpn-signals"
    DB_CLEAN_RETRY_MARKER     = "$LogDir\db-clean.retry"
    ALERTS_LOG                = "$LogDir\alerts.log"
}
foreach ($k in $env_map.Keys) {
    [Environment]::SetEnvironmentVariable($k, $env_map[$k], "User")
    Write-Host "  env $k = $($env_map[$k])"
}

# --- задачи -----------------------------------------------------------------
function New-Task([string]$Name, [string]$Arguments, $Trigger) {
    $action = New-ScheduledTaskAction -Execute $venvPyw -Argument $Arguments -WorkingDirectory $MonitoringRepo
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable `
        -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 2)
    Register-ScheduledTask -TaskName $Name -Action $action -Trigger $Trigger `
        -Settings $settings -Force | Out-Null
    Write-Host "task created: $Name"
}

$trigAlert = New-ScheduledTaskTrigger -Once -At (Get-Date) `
    -RepetitionInterval (New-TimeSpan -Minutes 15)
$trigHourly = New-ScheduledTaskTrigger -Once -At (Get-Date) `
    -RepetitionInterval (New-TimeSpan -Hours 1)
$trig10min = New-ScheduledTaskTrigger -Once -At (Get-Date) `
    -RepetitionInterval (New-TimeSpan -Minutes 10)
$trigDaily = New-ScheduledTaskTrigger -Daily -At "21:00"
$trigMorning = New-ScheduledTaskTrigger -Daily -At "06:00"
$trigNoon = New-ScheduledTaskTrigger -Daily -At "12:00"
$trigEvening = New-ScheduledTaskTrigger -Daily -At "18:00"
$trigWeeklySun = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Sunday -At "03:00"

New-Task "tradesoft-pricing-alert" "`"$MonitoringRepo\pricing_alert.py`" --collect-only" $trigAlert
foreach ($at in @("09:00", "15:00", "21:00")) {
    $trigDigest = New-ScheduledTaskTrigger -Daily -At $at
    $tag = $at.Replace(":", "")
    New-Task "tradesoft-pricing-digest-$tag" "`"$MonitoringRepo\pricing_digest.py`"" $trigDigest
}
New-Task "tradesoft-tg-support-reader" "`"$MonitoringRepo\tg_support_alert.py`"" $trig10min
New-Task "tradesoft-b24-support-reader" "`"$MonitoringRepo\b24_support_alert.py`"" $trig10min
New-Task "tradesoft-db-clean" "`"$DbCleanRepo\db_clean.py`" --commit --notify" $trigDaily
$actionSweep = New-ScheduledTaskAction -Execute $venvPyw -Argument "`"$DbCleanRepo\db_clean.py`" --sweep --notify" -WorkingDirectory $MonitoringRepo
$settingsSweep = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 2)
Register-ScheduledTask -TaskName "tradesoft-db-clean-sweep" -Action $actionSweep -Triggers @($trigMorning, $trigNoon, $trigEvening) -Settings $settingsSweep -Force | Out-Null
Write-Host "task created: tradesoft-db-clean-sweep"
New-Task "tradesoft-share-clean" "`"$MonitoringRepo\clean_client_dbs.py`" --commit" $trigWeeklySun

# --- retry db-clean: каждые 30 мин, пока стоит маркер ------------------------
# Маркер DB_CLEAN_RETRY_MARKER ставит db_clean.py при недоступности aisql /
# ошибках удаления (включая FAIL precheck: DNS/ping) и снимает при успехе.
# Обёртка Invoke-DbCleanRetry.ps1 без маркера тихо выходит; повторные
# недоступности идут в тихом режиме (DB_CLEAN_RETRY=1) без дубля db-clean.fail.
$trigRetry = New-ScheduledTaskTrigger -Once -At (Get-Date) `
    -RepetitionInterval (New-TimeSpan -Minutes 30)
$retryAction = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$PSScriptRoot\Invoke-DbCleanRetry.ps1`"" `
    -WorkingDirectory $MonitoringRepo
$retrySettings = New-ScheduledTaskSettingsSet -StartWhenAvailable `
    -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 1) `
    -RunOnlyIfNetworkAvailable
Register-ScheduledTask -TaskName "tradesoft-db-clean-retry" `
    -Action $retryAction -Trigger $trigRetry -Settings $retrySettings -Force | Out-Null
Write-Host "task created: tradesoft-db-clean-retry"

Write-Host "Готово. Проверка: Get-ScheduledTask -TaskName 'tradesoft-*'"
Write-Host "Логи: $LogDir"