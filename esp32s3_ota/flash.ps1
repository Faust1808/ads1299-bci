# 首次有线烧录（之后用 WiFi OTA 升级）
# 前置：先激活 ESP-IDF 环境，确保 idf.py 在 PATH 中
param(
    [string]$Port = "COM3",
    [switch]$Monitor
)

$ErrorActionPreference = 'Stop'
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force

idf.py -p $Port flash

if ($Monitor) {
    idf.py -p $Port monitor
}
