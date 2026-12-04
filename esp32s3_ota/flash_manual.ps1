# 手动下载模式烧录（适用于没有自动复位电路的板子）
# 使用前：手动进入下载模式（按住 GPIO0 拉低 -> 上电 -> 松开 GPIO0）
# 前置：先激活 ESP-IDF 环境（esptool 由 IDF 的 Python 环境提供）
param(
    [string]$Port = "COM18",
    [int]$Baud = 115200
)

$ErrorActionPreference = 'Stop'
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force

Set-Location "$PSScriptRoot\build"
python -m esptool --chip esp32s3 -p $Port -b $Baud --before no_reset --after hard_reset write_flash '@flash_args'
