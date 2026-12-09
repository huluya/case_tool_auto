[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$AppRoot = Split-Path -Parent $PSScriptRoot
Set-Location $AppRoot
$venvPython = "$AppRoot\.venv\Scripts\python.exe"

if (-not (Test-Path $venvPython)) {
    throw "未找到虚拟环境，请先执行 .\deploy\install_windows.ps1"
}
if (-not (Test-Path "$AppRoot\.env")) {
    throw "未找到 .env，请先复制 .env.example 并填写数据库配置"
}

Write-Host "用例管理平台启动中：http://0.0.0.0:5005" -ForegroundColor Green
& $venvPython "$AppRoot\app.py"
exit $LASTEXITCODE
