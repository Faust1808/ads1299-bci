# 编译固件
# 前置：先激活 ESP-IDF 环境（export.ps1 / export.sh），确保 idf.py 在 PATH 中
$ErrorActionPreference = 'Stop'
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force

idf.py set-target esp32s3
idf.py build

Write-Host "Build done: $PSScriptRoot\build\esp32s3_ota.bin" -ForegroundColor Green
