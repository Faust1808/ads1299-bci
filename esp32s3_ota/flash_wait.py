#!/usr/bin/env python3
"""轮询等待下载模式，检测到后立即自动烧录。

用法: python flash_wait.py [COM口] [波特率]
流程: 运行本脚本后，给板子断电 -> GPIO0接地 -> 上电 -> 松开GPIO0。
      脚本每几秒探测一次，一旦芯片进入下载模式立即开始写入。
"""

import os
import subprocess
import sys
import time

PORT = sys.argv[1] if len(sys.argv) > 1 else "COM18"
BAUD = sys.argv[2] if len(sys.argv) > 2 else "115200"

ROOT = os.path.dirname(os.path.abspath(__file__))
BUILD = os.path.join(ROOT, "build")

ESPT = [
    sys.executable, "-m", "esptool",
    "--chip", "esp32s3",
    "-p", PORT,
    "-b", BAUD,
    "--before", "no_reset",
]

FLASH_ARGS = [
    "--after", "hard_reset",
    "write_flash",
    "--flash_mode", "dio",
    "--flash_freq", "80m",
    "--flash_size", "16MB",
    "0x0", os.path.join(BUILD, "bootloader", "bootloader.bin"),
    "0x20000", os.path.join(BUILD, "esp32s3_ota.bin"),
    "0x8000", os.path.join(BUILD, "partition_table", "partition-table.bin"),
    "0xf000", os.path.join(BUILD, "ota_data_initial.bin"),
]

WAIT_SECONDS = 300


def run(args, timeout):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout)


def main():
    print(f"[{PORT} @ {BAUD}] 等待下载模式（最多 {WAIT_SECONDS}s）...")
    print("现在请操作：断电 -> GPIO0接地 -> 上电 -> 松开GPIO0")
    print("如果没被抓住，可以反复重试上电，脚本会持续探测。", flush=True)

    deadline = time.time() + WAIT_SECONDS
    attempt = 0
    while True:
        attempt += 1
        print(f"[探测 #{attempt}] ...", flush=True)
        try:
            r = run(ESPT + ["read_mac"], 45)
        except subprocess.TimeoutExpired:
            continue
        if r.returncode == 0:
            print(">>> 检测到下载模式，立即开始烧录", flush=True)
            break
        if time.time() > deadline:
            print(">>> 等待超时。请检查 GPIO0 接地是否可靠，然后重新运行本脚本。")
            return 1

    r = run(ESPT + FLASH_ARGS, 300)
    print(r.stdout)
    if r.stderr:
        print(r.stderr)
    if r.returncode == 0:
        print(">>> 烧录完成")
    else:
        print(">>> 烧录失败")
    return r.returncode


if __name__ == "__main__":
    sys.exit(main())
