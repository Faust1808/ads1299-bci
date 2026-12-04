# -*- coding: utf-8 -*-
"""扫描局域网，找出 BCI 板子（ESP32-S3）的 IP。

用法：
    python find_device.py                 # 自动用本机所在网段
    python find_device.py 192.168.2       # 指定 /24 网段前缀
    python find_device.py 192.168.2 9090  # 顺便扫结果广播端口

判定依据：TCP 8080 端口 + 握手串 "ADS1299STREAM1"；再尝试 /api/info 读固件版本。
"""
import concurrent.futures as cf
import json
import socket
import sys
import urllib.request


def local_prefixes():
    """返回本机各网卡的 /24 前缀，如 ['192.168.2']。"""
    out = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127."):
                out.append(".".join(ip.split(".")[:3]))
    except Exception:  # noqa: BLE001
        pass
    try:  # 兜底：连外部地址看本地出口 IP（UDP 不实际发包）
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        out.append(".".join(s.getsockname()[0].split(".")[:3]))
        s.close()
    except Exception:  # noqa: BLE001
        pass
    seen, uniq = set(), []
    for p in out:
        if p not in seen:
            seen.add(p)
            uniq.append(p)
    return uniq


def probe(ip, port=8080, timeout=0.35):
    """探测单个 IP：端口开放 + 握手串匹配。返回 (ip, ok, hello)。"""
    s = socket.socket()
    s.settimeout(timeout)
    try:
        s.connect((ip, port))
        s.settimeout(1.0)
        data = s.recv(64).decode("ascii", errors="replace").strip()
        return ip, data.startswith("ADS1299STREAM1"), data
    except Exception:  # noqa: BLE001
        return ip, False, ""
    finally:
        try:
            s.close()
        except Exception:  # noqa: BLE001
            pass


def api_info(ip, timeout=2.0):
    try:
        r = urllib.request.urlopen("http://%s/api/info" % ip, timeout=timeout)
        return json.loads(r.read().decode())
    except Exception:  # noqa: BLE001
        return None


def main():
    args = sys.argv[1:]
    port = 8080
    if len(args) >= 2:
        port = int(args[1])
    prefixes = [args[0]] if args else local_prefixes()
    if not prefixes:
        print("无法确定本机网段，请手动指定，如: python find_device.py 192.168.2")
        return 1

    found = []
    for prefix in prefixes:
        hosts = ["%s.%d" % (prefix, i) for i in range(1, 255)]
        print("扫描 %s.0/24 (%d 台, 端口 %d) ..." % (prefix, len(hosts), port))
        with cf.ThreadPoolExecutor(max_workers=128) as ex:
            for ip, ok, hello in ex.map(lambda h: probe(h, port), hosts):
                if ok:
                    info = api_info(ip)
                    ver = info.get("version") if info else "?"
                    slot = info.get("slot") if info else "?"
                    found.append(ip)
                    print("  [找到] %s  固件版本=%s  分区=%s  (握手: %s)"
                          % (ip, ver, slot, hello))
    if not found:
        print("未找到设备。可能原因：板子未上电/未连上该网络/防火墙拦了 8080。")
        return 1
    print("\n设备 IP:", ", ".join(found))
    return 0


if __name__ == "__main__":
    sys.exit(main())
