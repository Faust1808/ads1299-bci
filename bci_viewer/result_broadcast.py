# -*- coding: utf-8 -*-
"""把 SSVEP 识别结果广播到局域网。

同一端口 9090 上同时提供两种通道：
  - TCP: 客户端连接 0.0.0.0:9090，收到 \n 结尾的 JSON 行，结果刷新即推送；
  - UDP: 向 255.255.255.255:9090（以及本机 127.0.0.1）发送 JSON 报文，监听方直接收。

JSON 示例:
    {"t": 1724312345.67, "connected": true, "decision": 10.0,
     "decision_str": "注视 10.0 Hz", "channels": [6,7,8], "freqs": [10.0, 12.0],
     "scores": {"10.00": 0.42, "12.00": 0.18},
     "integrate_n": 12, "integrated": {"10.00": 0.35, "12.00": 0.20}}
"""

import json
import socket
import threading


class ResultBroadcaster:
    def __init__(self, port=9090, max_clients=4):
        self.port = int(port)
        self.max_clients = max_clients
        self._udp = None
        self._tcp = None
        self._clients = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._accept_t = None
        self.error = None

    def start(self):
        if self._tcp is not None:
            return False
        self.error = None
        try:
            self._udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._udp.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            self._tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self._tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._tcp.bind(("0.0.0.0", self.port))
            self._tcp.listen(5)
            self._tcp.settimeout(0.5)
        except OSError as e:
            self.error = str(e)
            self._close_sockets()
            return False
        self._stop.clear()
        self._accept_t = threading.Thread(target=self._accept_loop, daemon=True)
        self._accept_t.start()
        return True

    def _accept_loop(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._tcp.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            conn.settimeout(1.0)
            with self._lock:
                self._clients.append(conn)
                if len(self._clients) > self.max_clients:
                    old = self._clients.pop(0)
                    try:
                        old.close()
                    except OSError:
                        pass

    def publish(self, state):
        if self._udp is None:
            return
        try:
            line = (json.dumps(state, ensure_ascii=False) + "\n").encode("utf-8")
        except Exception:  # noqa: BLE001
            return
        try:
            self._udp.sendto(line, ("255.255.255.255", self.port))
            self._udp.sendto(line, ("127.0.0.1", self.port))
        except OSError:
            pass
        with self._lock:
            clients = list(self._clients)
        for c in clients:
            try:
                c.sendall(line)
            except OSError:
                try:
                    c.close()
                except OSError:
                    pass
                with self._lock:
                    if c in self._clients:
                        self._clients.remove(c)

    def stop(self):
        self._stop.set()
        self._close_sockets()
        with self._lock:
            for c in self._clients:
                try:
                    c.close()
                except OSError:
                    pass
            self._clients = []

    def _close_sockets(self):
        for s in (self._udp, self._tcp):
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass
        self._udp = None
        self._tcp = None
