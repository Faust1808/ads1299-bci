# 轮询等待手动下载模式后自动烧录（适用于 strapping 引脚接触不稳的板子）
# 前置：先激活 ESP-IDF 环境，确保 idf.py / esptool 可用
param(
    [string]$Port = "COM18",
    [string]$Baud = "115200"
)

$ErrorActionPreference = 'Stop'
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force

python "$PSScriptRoot\flash_wait.py" $Port $Baud
