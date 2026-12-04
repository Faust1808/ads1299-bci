#!/usr/bin/env python3
"""把固件通过 WiFi 上传到 ESP32-S3 进行 OTA 升级。

用法:
    python upload_ota.py <设备IP> <固件.bin>

示例:
    python upload_ota.py 192.168.1.100 build/esp32s3_ota.bin
"""

import sys
import urllib.request


def main() -> int:
    if len(sys.argv) != 3:
        print(__doc__)
        return 1

    host, path = sys.argv[1], sys.argv[2]

    with open(path, "rb") as f:
        data = f.read()

    print(f"上传 {len(data)} 字节到 http://{host}/ota ...")

    req = urllib.request.Request(
        f"http://{host}/ota",
        data=data,
        method="POST",
        headers={"Content-Type": "application/octet-stream"},
    )

    with urllib.request.urlopen(req, timeout=120) as resp:
        body = resp.read().decode("utf-8", errors="replace")
        print(body)

    print("完成。设备即将重启并运行新固件。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
