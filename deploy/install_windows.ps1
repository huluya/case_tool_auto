[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$AppRoot = Split-Path -Parent $PSScriptRoot
Set-Location $AppRoot

Write-Host "应用目录：$AppRoot"

$pyCommand = Get-Command py -ErrorAction SilentlyContinue
if (-not (Test-Path "$AppRoot\.venv\Scripts\python.exe")) {
    if ($pyCommand) {
        & $pyCommand.Source -3 -m venv "$AppRoot\.venv"
    } else {
        $pythonCommand = Get-Command python -ErrorAction Stop
        & $pythonCommand.Source -m venv "$AppRoot\.venv"
    }
}

$venvPython = "$AppRoot\.venv\Scripts\python.exe"
& $venvPython -m pip install --upgrade pip
& $venvPython -m pip install -r "$AppRoot\requirements.txt"

foreach ($directory in @('Data_Backup', 'logs', 'migration')) {
    New-Item -ItemType Directory -Force -Path "$AppRoot\$directory" | Out-Null
}

if (-not (Test-Path "$AppRoot\.env")) {
    Copy-Item "$AppRoot\.env.example" "$AppRoot\.env"
    Write-Host "已创建 .env，请先填写 MySQL 和安全配置。" -ForegroundColor Yellow
} else {
    Write-Host ".env 已存在，未覆盖。"
}

Write-Host "依赖安装完成。下一步：编辑 .env，然后执行 .\deploy\migrate_data.ps1 -ConfirmMigration" -ForegroundColor Green
