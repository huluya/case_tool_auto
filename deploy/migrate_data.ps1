[CmdletBinding()]
param(
    [string]$BackupFile,
    [switch]$ConfirmMigration
)

$ErrorActionPreference = 'Stop'
$AppRoot = Split-Path -Parent $PSScriptRoot
Set-Location $AppRoot
$venvPython = "$AppRoot\.venv\Scripts\python.exe"

if (-not (Test-Path $venvPython)) {
    throw "未找到虚拟环境，请先执行 .\deploy\install_windows.ps1"
}
if (-not (Test-Path "$AppRoot\.env")) {
    throw "未找到 .env，请先填写数据库配置"
}

if ([string]::IsNullOrWhiteSpace($BackupFile)) {
    $BackupFile = Get-ChildItem "$AppRoot\migration\case_manager_backup_*.zip" -File |
        Sort-Object Name -Descending |
        Select-Object -First 1 -ExpandProperty FullName
} else {
    $BackupFile = [IO.Path]::GetFullPath((Join-Path (Get-Location) $BackupFile))
}

if ([string]::IsNullOrWhiteSpace($BackupFile) -or -not (Test-Path $BackupFile)) {
    throw "未找到全量迁移包，请检查 migration 目录或 -BackupFile 参数"
}

Write-Host "将导入：$BackupFile" -ForegroundColor Yellow
Write-Host "目标数据库中的应用表会被备份包覆盖；脚本会先生成保护备份。"
if (-not $ConfirmMigration) {
    $answer = Read-Host "确认继续请输入 YES"
    if ($answer -cne 'YES') {
        throw "已取消迁移"
    }
}

& $venvPython "$AppRoot\deploy\restore_data.py" --backup $BackupFile --confirm
exit $LASTEXITCODE
