#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""BCI 8通道 EEG 波形查看器

连接 ESP32-S3 上的 ADS1299 TCP 数据流服务（默认 8080 端口），
实时显示 8 通道波形 / 频谱。

数字信号处理全部使用 NumPy + SciPy（C/Fortran 底层），
50Hz 工频陷波用 scipy.signal.iirnotch + lfilter 流式处理，可开关对比。

用法:
    python bci_viewer.py                启动图形界面
    python bci_viewer.py --selftest     无界面自检（连设备收 2 秒数据）
"""

import queue
import os
import socket
import sys
import threading
import time
import tkinter as tk
from collections import deque

import numpy as np
from scipy import signal as sig

from ssvep_cca import SSVEPDetector, cca_selftest
from result_broadcast import ResultBroadcaster

CHANNELS = 8
RATE = 250.0                 # 名义采样率（时间轴/滤波器设计用）
WINDOW_S = 5                 # 波形显示窗口秒数
WINDOW_POINTS = int(RATE * WINDOW_S)
FFT_POINTS = 512             # 频谱 FFT 点数（约 2 秒）
VREF = 4.5                   # 参考电压（V）
NOTCH_FREQ = 50.0
NOTCH_Q = 30.0

SSVEP_CH_DEFAULT = "7,8"   # SSVEP 使用通道（1 基）；2026-08-26 起暂只用 CH7/8（CH1~6 满码/浮空）
SSVEP_FREQ_DEFAULT = "10,12" # 候选频率（Hz），逗号分隔
SSVEP_WIN_DEFAULT = "2.0"    # CCA 窗长（秒）
SSVEP_THR_DEFAULT = "0.30"   # 判定阈值
SSVEP_MARGIN_DEFAULT = "0.04"  # 与次高值的最小差距
SSVEP_BP = (8.0, 30.0)       # CCA 前带通（依据录制数据扫描：滤掉 5Hz 漂移和 alpha 外噪声）
SSVEP_PANEL_H = 104          # 底部 SSVEP 面板高度

# 闭眼检测（α 波）：闭眼时枕区 α 节律增强、睁眼被抑制（Berger 效应）
EYES_BAND = (8.0, 13.0)      # α 带
EYES_TOTAL = (3.0, 40.0)     # 分母：全带（占比对增益/阻抗漂移不敏感）
EYES_WIN_S = 2.0             # 每次判定的窗长（秒）
EYES_REFRESH_S = 0.5         # 计算刷新周期（秒）
EYES_THR_DEFAULT = "0.35"    # α 功率占比阈值（建议用"校准"自动定）
EYES_DEBOUNCE = 3            # 连续 N 次一致才翻转状态
EYES_CAL_S = 8.0             # 校准每阶段时长（秒）
EYES_IAF_SEARCH = (6.0, 14.0)  # 校准时在闭眼段搜索个体 α 峰频(IAF)的范围
EYES_IAF_HALF = 2.0          # 校准后 α 带 = IAF ± 该值（比固定 8-13 更贴合个人峰频）
EYES_IAF_MIN_PROM = 3.0      # 峰/中位数 需 ≥ 此值才认定为真 α 峰（实测噪声≤2.0，弱α≥13）

PANEL_H = 88
PANEL_GAP = 2
MARGIN_L = 68
MARGIN_R = 14
MARGIN_T = 8
MARGIN_B = 26

COLORS = ["#e6194B", "#3cb44b", "#ffe119", "#4363d8",
          "#f58231", "#911eb4", "#42d4f4", "#f032e6"]

DEFAULT_HOST = "192.168.4.1"     # 默认连板子自带热点地址；接入路由器时改成板子的 DHCP 地址即可（也可用 find_device.py 扫）
DEFAULT_PORT = 8080
AP_HOST = "192.168.4.1"          # 板子自带热点(SoftAP)下的固定地址，无网时用它
DISP_CH_DEFAULT = "7,8"          # 默认只显示可用通道（CH1~6 满码/浮空，可改为如 "7,8" / "1-4" / 空=全部）


class StreamReader(threading.Thread):
    """连接 ESP32 流服务，逐行解析 CSV 帧，投递到队列。"""

    def __init__(self, host, port, outq):
        super().__init__(daemon=True)
        self.host = host
        self.port = port
        self.outq = outq
        self.sock = None
        self._stop = False

    def run(self):
        try:
            self.sock = socket.create_connection((self.host, self.port), timeout=5)
            self.sock.settimeout(2.0)
            f = self.sock.makefile("r", encoding="ascii", errors="replace")
            hello = f.readline().strip()
            if hello != "ADS1299STREAM1":
                self.outq.put(("error", "协议不匹配: " + hello))
                return
            self.outq.put(("status", "已连接"))
            for line in f:
                if self._stop:
                    break
                line = line.strip()
                if not line:
                    continue
                parts = line.split(",")
                if len(parts) != CHANNELS + 1:
                    continue
                try:
                    seq = int(parts[0])
                    ch = [int(x) for x in parts[1:CHANNELS + 1]]
                except ValueError:
                    continue
                self.outq.put(("frame", seq, ch))
            if not self._stop:
                self.outq.put(("error", "连接已断开（服务器关闭）"))
        except Exception as e:  # noqa: BLE001
            self.outq.put(("error", "连接失败: " + str(e)))
        finally:
            try:
                if self.sock:
                    self.sock.close()
            except Exception:  # noqa: BLE001
                pass

    def disconnect(self):
        self._stop = True
        try:
            if self.sock:
                self.sock.close()
        except Exception:  # noqa: BLE001
            pass


class Viewer:
    def __init__(self, root):
        self.root = root
        self.outq = queue.Queue()
        self.reader = None
        self.running = False
        self.paused = False
        self.frames = 0
        self.last_rate_t = time.time()

        self.auto_scale = tk.BooleanVar(value=True)
        self.auto_reconnect = tk.BooleanVar(value=True)
        self.notch_on = tk.BooleanVar(value=True)
        self.unit_var = tk.StringVar(value="µV")
        self.gain_var = tk.StringVar(value="12")
        self.spectrum_on = tk.BooleanVar(value=True)
        self.ssvep_on = tk.BooleanVar(value=False)
        self.ssvep_ch_var = tk.StringVar(value=SSVEP_CH_DEFAULT)
        self.ssvep_freq_var = tk.StringVar(value=SSVEP_FREQ_DEFAULT)
        self.ssvep_win_var = tk.StringVar(value=SSVEP_WIN_DEFAULT)
        self.ssvep_thr_var = tk.StringVar(value=SSVEP_THR_DEFAULT)
        self.ssvep_margin_var = tk.StringVar(value=SSVEP_MARGIN_DEFAULT)
        self.ssvep_bp_on = tk.BooleanVar(value=True)
        self.ssvep_integrate = False
        self.ssvep_sum = {}    # 频率 -> rho 累加和
        self.ssvep_cnt = {}    # 频率 -> 累加次数

        # 闭眼检测（α 波）状态
        self.eyes_on = tk.BooleanVar(value=False)
        self.eyes_thr_var = tk.StringVar(value=EYES_THR_DEFAULT)
        self.eyes_ratio = 0.0         # 最近一次 α 功率占比
        self.eyes_state = None        # True=闭眼 False=睁眼 None=未知
        self.eyes_open_base = None    # 校准：睁眼基线
        self.eyes_closed_base = None  # 校准：闭眼基线
        self._eyes_consec = 0
        self._eyes_last = None        # 上一次原始判定
        self._eyes_last_t = 0.0
        self._eyes_cal = None         # 校准状态机
        self.eyes_band = EYES_BAND    # 当前 α 带（校准后变为 IAF±2Hz）
        self.eyes_iaf = None          # 校准得到的个体 α 峰频
        self.eyes_iaf_prom = 0.0      # 该峰的突出度（峰/带内中位数）
        self._eyes_last_psd = None    # 最近一次合并 PSD（校准用）
        self._eyes_last_f = None      # 对应的频率轴

        # 注视测试窗口状态（双目标闪烁 + 计时积分判定）
        self.test_win = None        # Toplevel 窗口
        self.test_active = False    # 是否正在积分
        self.test_f1 = None         # 左方块频率
        self.test_f2 = None         # 右方块频率
        self.test_dur = 10.0        # 测试时长（秒）
        self.test_t0 = 0.0
        self.test_sum = {}          # 频率 -> rho 累加和
        self.test_cnt = {}          # 频率 -> 累加次数
        self.test_result = None     # 最近一次判定文本
        self.test_stim_proc = None  # pygame 刺激子进程（显示稳定闪烁方块）
        self.rec_on = False
        self.rec_fh = None
        self.rec_path = None
        self.rec_start_t = None
        self.rec_frames = 0
        self.rec_cond_var = tk.StringVar(value="注视10Hz")
        self.bcast = None
        self.bcast_on = tk.BooleanVar(value=False)
        self.bcast_port_var = tk.StringVar(value="9090")
        self._reconnect_after = None
        self._user_disconnect = False
        self.ssvep_det = None

        self.host_var = tk.StringVar(value=DEFAULT_HOST)
        self.port_var = tk.StringVar(value=str(DEFAULT_PORT))
        self.auto_host = tk.BooleanVar(value=True)   # 连不上输入框地址时自动回退到 ESP 热点(192.168.4.1)
        self.disp_ch_var = tk.StringVar(value=DISP_CH_DEFAULT)   # 要显示曲线的通道

        # 50Hz 陷波滤波器（IIR biquad），流式状态逐通道保存
        self._nb, self._na = sig.iirnotch(NOTCH_FREQ, NOTCH_Q, RATE)
        self._zi = [np.zeros(2) for _ in range(CHANNELS)]

        self.raw = [deque(maxlen=WINDOW_POINTS) for _ in range(CHANNELS)]
        self.disp = [deque(maxlen=WINDOW_POINTS) for _ in range(CHANNELS)]
        self.seq = deque(maxlen=WINDOW_POINTS)

        root.title("BCI 8通道波形查看器")
        root.configure(bg="#101418")
        root.geometry("1160x820")
        root.minsize(760, 580)
        root.protocol("WM_DELETE_WINDOW", self._on_close)

        self._build_ui()
        self._rebuild_ssvep_det()
        self._poll()

    def _build_ui(self):
        bar = tk.Frame(self.root, bg="#161b22")
        bar.pack(fill="x")

        tk.Label(bar, text="设备IP", bg="#161b22", fg="#c9d1d9",
                 font=("Microsoft YaHei UI", 10)).pack(side="left", padx=(10, 4), pady=6)
        tk.Entry(bar, textvariable=self.host_var, width=14,
                 bg="#0d1117", fg="#c9d1d9", insertbackground="#c9d1d9",
                 relief="flat", font=("Consolas", 10)).pack(side="left", pady=6)

        tk.Label(bar, text="端口", bg="#161b22", fg="#c9d1d9",
                 font=("Microsoft YaHei UI", 10)).pack(side="left", padx=(8, 4), pady=6)
        tk.Entry(bar, textvariable=self.port_var, width=5,
                 bg="#0d1117", fg="#c9d1d9", insertbackground="#c9d1d9",
                 relief="flat", font=("Consolas", 10)).pack(side="left", pady=6)

        self.btn = tk.Button(bar, text="连接", command=self.toggle_connect,
                             bg="#238636", fg="#ffffff", activebackground="#2ea043",
                             relief="flat", font=("Microsoft YaHei UI", 10),
                             padx=12, cursor="hand2")
        self.btn.pack(side="left", padx=8, pady=6)

        tk.Checkbutton(bar, text="ESP热点直连", variable=self.auto_host,
                       bg="#161b22", fg="#c9d1d9", selectcolor="#161b22",
                       activebackground="#161b22", activeforeground="#c9d1d9",
                       font=("Microsoft YaHei UI", 10)).pack(side="left", padx=(2, 4), pady=6)

        tk.Button(bar, text="暂停", command=self.toggle_pause,
                  bg="#1f6feb", fg="#ffffff", activebackground="#388bfd",
                  relief="flat", font=("Microsoft YaHei UI", 10),
                  padx=10, cursor="hand2").pack(side="left", pady=6)
        tk.Button(bar, text="清屏", command=self.clear_data,
                  bg="#30363d", fg="#c9d1d9", activebackground="#484f58",
                  relief="flat", font=("Microsoft YaHei UI", 10),
                  padx=10, cursor="hand2").pack(side="left", padx=4, pady=6)

        tk.Checkbutton(bar, text="50Hz陷波", variable=self.notch_on,
                       command=self._rebuild_disp,
                       bg="#161b22", fg="#c9d1d9", selectcolor="#161b22",
                       activebackground="#161b22", activeforeground="#c9d1d9",
                       font=("Microsoft YaHei UI", 10)).pack(side="left", padx=4, pady=6)

        tk.OptionMenu(bar, self.unit_var, "µV", "原始码").pack(side="left", padx=2, pady=6)
        tk.Label(bar, text="增益", bg="#161b22", fg="#c9d1d9",
                 font=("Microsoft YaHei UI", 10)).pack(side="left", padx=(8, 2), pady=6)
        tk.Entry(bar, textvariable=self.gain_var, width=4,
                 bg="#0d1117", fg="#c9d1d9", insertbackground="#c9d1d9",
                 relief="flat", font=("Consolas", 10)).pack(side="left", pady=6)

        tk.Label(bar, text="显示通道", bg="#161b22", fg="#c9d1d9",
                 font=("Microsoft YaHei UI", 10)).pack(side="left", padx=(10, 2), pady=6)
        tk.Entry(bar, textvariable=self.disp_ch_var, width=8,
                 bg="#0d1117", fg="#c9d1d9", insertbackground="#c9d1d9",
                 relief="flat", font=("Consolas", 10)).pack(side="left", pady=6)
        tk.Checkbutton(bar, text="频谱", variable=self.spectrum_on,
                       bg="#161b22", fg="#c9d1d9", selectcolor="#161b22",
                       activebackground="#161b22", activeforeground="#c9d1d9",
                       font=("Microsoft YaHei UI", 10)).pack(side="left", padx=(10, 2), pady=6)
        tk.Checkbutton(bar, text="自动量程", variable=self.auto_scale,
                       bg="#161b22", fg="#c9d1d9", selectcolor="#161b22",
                       activebackground="#161b22", activeforeground="#c9d1d9",
                       font=("Microsoft YaHei UI", 10)).pack(side="left", pady=6)
        tk.Checkbutton(bar, text="自动重连", variable=self.auto_reconnect,
                       bg="#161b22", fg="#c9d1d9", selectcolor="#161b22",
                       activebackground="#161b22", activeforeground="#c9d1d9",
                       font=("Microsoft YaHei UI", 10)).pack(side="left", pady=6)

        self.status_lbl = tk.Label(bar, text="未连接", bg="#161b22", fg="#7a8494",
                                   font=("Microsoft YaHei UI", 10))
        self.status_lbl.pack(side="right", padx=10)
        self.rate_lbl = tk.Label(bar, text="0 fps", bg="#161b22", fg="#d29922",
                                 font=("Consolas", 10))
        self.rate_lbl.pack(side="right", padx=6)

        # ---------------- SSVEP 控制行 ----------------
        sbar = tk.Frame(self.root, bg="#161b22")
        sbar.pack(fill="x")
        tk.Checkbutton(sbar, text="SSVEP检测", variable=self.ssvep_on,
                       bg="#161b22", fg="#c9d1d9", selectcolor="#161b22",
                       activebackground="#161b22", activeforeground="#c9d1d9",
                       font=("Microsoft YaHei UI", 10)).pack(side="left", padx=(10, 4), pady=3)
        tk.Label(sbar, text="通道", bg="#161b22", fg="#7a8494",
                 font=("Microsoft YaHei UI", 9)).pack(side="left", padx=(10, 2))
        tk.Entry(sbar, textvariable=self.ssvep_ch_var, width=8,
                 bg="#0d1117", fg="#c9d1d9", insertbackground="#c9d1d9",
                 relief="flat", font=("Consolas", 10)).pack(side="left", pady=3)
        tk.Label(sbar, text="候选Hz", bg="#161b22", fg="#7a8494",
                 font=("Microsoft YaHei UI", 9)).pack(side="left", padx=(10, 2))
        tk.Entry(sbar, textvariable=self.ssvep_freq_var, width=12,
                 bg="#0d1117", fg="#c9d1d9", insertbackground="#c9d1d9",
                 relief="flat", font=("Consolas", 10)).pack(side="left", pady=3)
        tk.Label(sbar, text="窗长s", bg="#161b22", fg="#7a8494",
                 font=("Microsoft YaHei UI", 9)).pack(side="left", padx=(10, 2))
        tk.Entry(sbar, textvariable=self.ssvep_win_var, width=4,
                 bg="#0d1117", fg="#c9d1d9", insertbackground="#c9d1d9",
                 relief="flat", font=("Consolas", 10)).pack(side="left", pady=3)
        tk.Label(sbar, text="阈值", bg="#161b22", fg="#7a8494",
                 font=("Microsoft YaHei UI", 9)).pack(side="left", padx=(10, 2))
        tk.Entry(sbar, textvariable=self.ssvep_thr_var, width=5,
                 bg="#0d1117", fg="#c9d1d9", insertbackground="#c9d1d9",
                 relief="flat", font=("Consolas", 10)).pack(side="left", pady=3)
        tk.Label(sbar, text="边距", bg="#161b22", fg="#7a8494",
                 font=("Microsoft YaHei UI", 9)).pack(side="left", padx=(10, 2))
        tk.Entry(sbar, textvariable=self.ssvep_margin_var, width=5,
                 bg="#0d1117", fg="#c9d1d9", insertbackground="#c9d1d9",
                 relief="flat", font=("Consolas", 10)).pack(side="left", pady=3)
        self.integrate_btn = tk.Button(sbar, text="积分rho", command=self.toggle_ssvep_integrate,
                                       bg="#9e6a03", fg="#ffffff", activebackground="#bb8009",
                                       relief="flat", font=("Microsoft YaHei UI", 10),
                                       padx=10, cursor="hand2")
        self.integrate_btn.pack(side="left", padx=8, pady=3)
        tk.Button(sbar, text="注视测试", command=self.open_gaze_test,
                  bg="#6f42c1", fg="#ffffff", activebackground="#8957e5",
                  relief="flat", font=("Microsoft YaHei UI", 10),
                  padx=10, cursor="hand2").pack(side="left", padx=(2, 4), pady=3)
        tk.Checkbutton(sbar, text="带通8-30", variable=self.ssvep_bp_on,
                       bg="#161b22", fg="#c9d1d9", selectcolor="#161b22",
                       activebackground="#161b22", activeforeground="#c9d1d9",
                       font=("Microsoft YaHei UI", 10)).pack(side="left", padx=(8, 2), pady=3)

        for var in (self.ssvep_ch_var, self.ssvep_freq_var, self.ssvep_win_var):
            var.trace_add("write", lambda *a: self._rebuild_ssvep_det())
        for var in (self.ssvep_thr_var, self.ssvep_margin_var):
            var.trace_add("write", lambda *a: self._apply_ssvep_threshold())
        self.ssvep_bp_on.trace_add("write", lambda *a: self._apply_ssvep_bandpass())

        # ---------------- 闭眼检测（α 波）控制行 ----------------
        ebar = tk.Frame(self.root, bg="#161b22")
        ebar.pack(fill="x")
        tk.Checkbutton(ebar, text="闭眼检测(α)", variable=self.eyes_on,
                       bg="#161b22", fg="#c9d1d9", selectcolor="#161b22",
                       activebackground="#161b22", activeforeground="#c9d1d9",
                       font=("Microsoft YaHei UI", 10)).pack(side="left", padx=(10, 4), pady=3)
        tk.Label(ebar, text="α阈值", bg="#161b22", fg="#7a8494",
                 font=("Microsoft YaHei UI", 9)).pack(side="left", padx=(10, 2))
        tk.Entry(ebar, textvariable=self.eyes_thr_var, width=5,
                 bg="#0d1117", fg="#c9d1d9", insertbackground="#c9d1d9",
                 relief="flat", font=("Consolas", 10)).pack(side="left", pady=3)
        self.eyes_cal_btn = tk.Button(ebar, text="校准(睁眼→闭眼)", command=self.start_eyes_calib,
                                      bg="#1f6feb", fg="#ffffff", activebackground="#388bfd",
                                      relief="flat", font=("Microsoft YaHei UI", 10),
                                      padx=10, cursor="hand2")
        self.eyes_cal_btn.pack(side="left", padx=8, pady=3)
        self.eyes_lbl = tk.Label(ebar, text="未启用", bg="#161b22", fg="#7a8494",
                                 font=("Microsoft YaHei UI", 10))
        self.eyes_lbl.pack(side="left", padx=10)
        self.eyes_on.trace_add("write", lambda *a: self._eyes_toggle())

        # ---------------- 录制控制行 ----------------
        rbar = tk.Frame(self.root, bg="#161b22")
        rbar.pack(fill="x")
        tk.Label(rbar, text="录制条件", bg="#161b22", fg="#7a8494",
                 font=("Microsoft YaHei UI", 9)).pack(side="left", padx=(10, 2), pady=3)
        tk.Entry(rbar, textvariable=self.rec_cond_var, width=14,
                 bg="#0d1117", fg="#c9d1d9", insertbackground="#c9d1d9",
                 relief="flat", font=("Consolas", 10)).pack(side="left", pady=3)
        self.rec_btn = tk.Button(rbar, text="开始录制", command=self.toggle_recording,
                                 bg="#1f6feb", fg="#ffffff", activebackground="#388bfd",
                                 relief="flat", font=("Microsoft YaHei UI", 10),
                                 padx=12, cursor="hand2")
        self.rec_btn.pack(side="left", padx=8, pady=3)
        self.marker_btn = tk.Button(rbar, text="打标", command=self.add_marker,
                                    bg="#30363d", fg="#c9d1d9", activebackground="#484f58",
                                    relief="flat", font=("Microsoft YaHei UI", 10),
                                    padx=10, state="disabled", cursor="hand2")
        self.marker_btn.pack(side="left", padx=4, pady=3)
        tk.Checkbutton(rbar, text="广播结果", variable=self.bcast_on,
                       command=self.toggle_broadcast,
                       bg="#161b22", fg="#c9d1d9", selectcolor="#161b22",
                       activebackground="#161b22", activeforeground="#c9d1d9",
                       font=("Microsoft YaHei UI", 10)).pack(side="left", padx=(14, 2), pady=3)
        tk.Label(rbar, text="端口", bg="#161b22", fg="#7a8494",
                 font=("Microsoft YaHei UI", 9)).pack(side="left", padx=(4, 2))
        tk.Entry(rbar, textvariable=self.bcast_port_var, width=5,
                 bg="#0d1117", fg="#c9d1d9", insertbackground="#c9d1d9",
                 relief="flat", font=("Consolas", 10)).pack(side="left", pady=3)
        self.bcast_lbl = tk.Label(rbar, text="", bg="#161b22", fg="#57606a",
                                  font=("Microsoft YaHei UI", 9))
        self.bcast_lbl.pack(side="left", padx=6, pady=3)
        self.rec_lbl = tk.Label(rbar, text="未录制（条件名会写进文件头）", bg="#161b22", fg="#57606a",
                                font=("Microsoft YaHei UI", 9))
        self.rec_lbl.pack(side="left", padx=8, pady=3)

        self.canvas = tk.Canvas(self.root, bg="#101418", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", lambda e: self.redraw())

    # ---------------- 连接控制 ----------------

    def _probe_host(self, host, port, timeout=1.5):
        """快速探测 host:port 是否可连（热点自动回退用）。"""
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except Exception:  # noqa: BLE001
            return False

    def _resolve_host(self, host, port):
        """勾选"ESP热点直连"时：输入框地址不通就自动改用板子自带热点地址。
        返回 (实际使用的主机, 提示文字)。"""
        if not self.auto_host.get() or not host:
            return host, ""
        if self._probe_host(host, port):
            return host, ""
        if host != AP_HOST and self._probe_host(AP_HOST, port):
            return AP_HOST, "已回退到 ESP 热点 %s" % AP_HOST
        return host, ""

    def toggle_connect(self):
        if self._reconnect_after is not None:
            self.root.after_cancel(self._reconnect_after)
            self._reconnect_after = None
        self._user_disconnect = False
        if self.running:
            self._disconnect()
            return
        host = self.host_var.get().strip() or DEFAULT_HOST
        try:
            port = int(self.port_var.get().strip())
        except ValueError:
            port = DEFAULT_PORT
        host, note = self._resolve_host(host, port)
        if note:
            self.host_var.set(host)          # 回退结果写回输入框，便于确认
        self.clear_data()
        self.running = True
        self.frames = 0
        self.last_rate_t = time.time()
        self.reader = StreamReader(host, port, self.outq)
        self.reader.start()
        self.btn.config(text="断开")
        self.status_lbl.config(text=note or "连接中...", fg="#d29922")

    def _disconnect(self):
        self._user_disconnect = True
        if self._reconnect_after is not None:
            self.root.after_cancel(self._reconnect_after)
            self._reconnect_after = None
        self.running = False
        if self.reader:
            self.reader.disconnect()
            self.reader = None
        self.btn.config(text="连接")
        self.status_lbl.config(text="未连接", fg="#7a8494")

    def toggle_pause(self):
        self.paused = not self.paused

    def clear_data(self):
        for d in self.raw + self.disp:
            d.clear()
        self.seq.clear()
        self._zi = [np.zeros(2) for _ in range(CHANNELS)]
        if self.ssvep_det is not None:
            self.ssvep_det.reset()
        self.ssvep_sum = {}
        self.ssvep_cnt = {}
        self.redraw()

    def _scale(self):
        """原始码 -> µV 换算系数"""
        try:
            gain = float(self.gain_var.get())
            if gain <= 0:
                gain = 12.0
        except ValueError:
            gain = 12.0
        if self.unit_var.get() == "µV":
            return VREF / (gain * (2 ** 23)) * 1e6
        return 1.0

    def _unit_label(self):
        return self.unit_var.get()

    # ---------------- SSVEP 检测 ----------------

    def _ssvep_parse_channels(self):
        try:
            chs = [int(x.strip()) for x in self.ssvep_ch_var.get().split(",") if x.strip()]
            chs = [c for c in chs if 1 <= c <= CHANNELS]
            if chs:
                return chs
        except ValueError:
            pass
        return [7, 8]

    def _disp_channels(self):
        """解析"显示通道"输入框 -> 要画曲线的通道号列表（1 基）。
        支持 "7,8"、区间 "1-4"、中文逗号；空或非法输入 = 全部通道。"""
        s = self.disp_ch_var.get().strip().replace("，", ",")
        if not s:
            return list(range(1, CHANNELS + 1))
        out = []
        try:
            for part in s.split(","):
                part = part.strip()
                if not part:
                    continue
                if "-" in part:
                    a, b = part.split("-", 1)
                    a, b = int(a), int(b)
                    out += list(range(min(a, b), max(a, b) + 1))
                else:
                    out.append(int(part))
        except ValueError:
            return list(range(1, CHANNELS + 1))
        out = sorted({c for c in out if 1 <= c <= CHANNELS})
        return out or list(range(1, CHANNELS + 1))

    def _ssvep_parse_freqs(self):
        try:
            fs = [float(x.strip()) for x in self.ssvep_freq_var.get().split(",") if x.strip()]
            fs = [f for f in fs if 0.5 <= f <= 40.0]
            if fs:
                return fs
        except ValueError:
            pass
        return [10.0, 12.0]

    def _rebuild_ssvep_det(self):
        try:
            win = float(self.ssvep_win_var.get())
            win = min(10.0, max(1.0, win))
        except ValueError:
            win = 3.0
        thr = self._ssvep_parse_float(self.ssvep_thr_var, 0.45, 0.0, 1.0)
        margin = self._ssvep_parse_float(self.ssvep_margin_var, 0.06, 0.0, 1.0)
        bp = SSVEP_BP if self.ssvep_bp_on.get() else None
        self.ssvep_det = SSVEPDetector(
            self._ssvep_parse_channels(),
            self._ssvep_parse_freqs(),
            rate=RATE, window_s=win, refresh_s=0.5,
            n_harmonics=2, threshold=thr, margin=margin, debounce=2,
            bandpass=bp,
        )
        self.ssvep_sum = {}
        self.ssvep_cnt = {}

    def _ssvep_parse_float(self, var, default, lo, hi):
        try:
            v = float(var.get())
            return min(hi, max(lo, v))
        except ValueError:
            return default

    def _apply_ssvep_threshold(self):
        det = self.ssvep_det
        if det is None:
            return
        det.threshold = self._ssvep_parse_float(self.ssvep_thr_var, 0.45, 0.0, 1.0)
        det.margin = self._ssvep_parse_float(self.ssvep_margin_var, 0.06, 0.0, 1.0)

    def _apply_ssvep_bandpass(self):
        det = self.ssvep_det
        if det is None:
            return
        if self.ssvep_bp_on.get():
            det.set_bandpass(*SSVEP_BP)
        else:
            det.set_bandpass(None, None)

    def _dead_channels(self):
        """检测选中的通道里有没有满码/恒定（断线或硬件故障）。"""
        dead = []
        if self.ssvep_det is None:
            return dead
        for c in self.ssvep_det.channels:
            d = self.raw[c - 1]
            if len(d) >= 100:
                vals = np.asarray(list(d)[-100:])
                if vals.min() == vals.max():
                    dead.append(c)
        return dead

    # ---------------- 原始数据录制 ----------------

    def _recordings_dir(self):
        if getattr(sys, "frozen", False):
            base = os.path.dirname(sys.executable)
        else:
            base = os.path.dirname(os.path.abspath(__file__))
        d = os.path.join(base, "recordings")
        os.makedirs(d, exist_ok=True)
        return d

    def toggle_recording(self):
        if not self.rec_on:
            cond = self.rec_cond_var.get().strip() or "unnamed"
            safe = "".join(c for c in cond if c.isalnum() or c in "-_")[:40] or "rec"
            ts = time.strftime("%Y%m%d_%H%M%S")
            path = os.path.join(self._recordings_dir(), "bci_%s_%s.csv" % (ts, safe))
            fh = open(path, "w", encoding="utf-8", newline="\n")
            fh.write("# BCI raw recording\n")
            fh.write("# time=%s\n" % time.strftime("%Y-%m-%d %H:%M:%S"))
            fh.write("# rate≈%.0f\n" % RATE)
            fh.write("# gain=%s unit=%s notch=%s\n" % (
                self.gain_var.get(), self.unit_var.get(),
                "on" if self.notch_on.get() else "off"))
            fh.write("# condition=%s\n" % cond)
            fh.write("# columns: seq,ch1,ch2,ch3,ch4,ch5,ch6,ch7,ch8\n")
            fh.write("seq,ch1,ch2,ch3,ch4,ch5,ch6,ch7,ch8\n")
            fh.flush()
            self.rec_fh = fh
            self.rec_on = True
            self.rec_path = path
            self.rec_start_t = time.time()
            self.rec_frames = 0
            self.rec_btn.config(text="停止录制", bg="#bf4c2e", activebackground="#d05a3c")
            self.rec_lbl.config(text="● 录制中 %s" % os.path.basename(path), fg="#ff7b72")
            self.marker_btn.config(state="normal")
        else:
            self._stop_recording()

    def _stop_recording(self):
        if self.rec_fh is not None:
            try:
                self.rec_fh.write("# end frames=%d\n" % self.rec_frames)
                self.rec_fh.flush()
                self.rec_fh.close()
            except Exception:  # noqa: BLE001
                pass
        self.rec_fh = None
        self.rec_on = False
        dur = (time.time() - self.rec_start_t) if self.rec_start_t else 0.0
        name = os.path.basename(self.rec_path or "")
        self.rec_btn.config(text="开始录制", bg="#1f6feb", activebackground="#388bfd")
        self.rec_lbl.config(text="已保存 %d 帧 (%.1fs): %s" % (self.rec_frames, dur, name),
                            fg="#7ee787")
        self.marker_btn.config(state="disabled")
        self.rec_path = None
        self.rec_start_t = None

    def add_marker(self):
        """录制中插入条件标记行：#MARK <条件> seq=<当前序号>"""
        if not self.rec_on or self.rec_fh is None:
            return
        cond = self.rec_cond_var.get().strip() or "-"
        seq = self.seq[-1] if self.seq else 0
        try:
            self.rec_fh.write("#MARK %s seq=%d\n" % (cond, seq))
            self.rec_fh.flush()
        except Exception:  # noqa: BLE001
            pass

    # ---------------- 结果广播 ----------------

    def toggle_broadcast(self):
        if self.bcast_on.get():
            try:
                port = int(self.bcast_port_var.get().strip())
            except ValueError:
                port = 9090
            b = ResultBroadcaster(port=port)
            if b.start():
                self.bcast = b
                self.bcast_lbl.config(text="广播中 TCP+UDP :%d" % port, fg="#7ee787")
            else:
                self.bcast_on.set(False)
                self.bcast_lbl.config(text="广播启动失败: %s" % b.error, fg="#ff7b72")
        else:
            if self.bcast is not None:
                self.bcast.stop()
            self.bcast = None
            self.bcast_lbl.config(text="广播已关闭", fg="#57606a")

    def _bcast_state(self):
        det = self.ssvep_det
        state = {
            "t": time.time(),
            "connected": self.running,
            "decision": det.decision if det else None,
            "decision_str": ("注视 %.1f Hz" % det.decision) if (det and det.decision) else "未检测",
            "channels": det.channels if det else [],
            "freqs": det.freqs if det else [],
            "scores": {("%.2f" % f): round(v, 4) for f, v in (det.scores.items() if det else {})},
        }
        if self.ssvep_integrate and det is not None:
            state["integrate_n"] = max(self.ssvep_cnt.values(), default=0)
            state["integrated"] = {
                ("%.2f" % f): round(self.ssvep_sum.get(f, 0.0) / self.ssvep_cnt.get(f, 1), 4)
                for f in det.freqs
            }
        if self.eyes_on.get():
            state["eyes_closed"] = self.eyes_state
            state["alpha_ratio"] = round(self.eyes_ratio, 4)
            state["alpha_threshold"] = round(self._eyes_threshold(), 3)
            state["alpha_band"] = [round(self.eyes_band[0], 2), round(self.eyes_band[1], 2)]
            state["alpha_iaf"] = round(self.eyes_iaf, 3) if self.eyes_iaf else None
        return state

    def toggle_ssvep_integrate(self):
        """积分调试：按下开始累加 rho，再按停止并清零。"""
        self.ssvep_integrate = not self.ssvep_integrate
        if self.ssvep_integrate:
            self.ssvep_sum = {}
            self.ssvep_cnt = {}
            self.integrate_btn.config(text="停止积分", bg="#bf4c2e",
                                      activebackground="#d05a3c")
        else:
            self.ssvep_sum = {}
            self.ssvep_cnt = {}
            self.integrate_btn.config(text="积分rho", bg="#9e6a03",
                                      activebackground="#bb8009")
        self.redraw()

    # ---------------- 注视测试（双目标闪烁 + 计时积分判定） ----------------

    def open_gaze_test(self):
        """打开"注视测试"：pygame 窗口显示两个稳定闪烁方块（vsync 帧同步），
        本窗口做控制面板 + 计时积分判定。"""
        if self.test_win is not None and self.test_win.winfo_exists():
            self.test_win.lift()
            return
        freqs = self._ssvep_parse_freqs()      # 取主界面"候选Hz"前两个
        if len(freqs) < 2:
            freqs = [10.0, 12.0]
        self.test_f1, self.test_f2 = float(freqs[0]), float(freqs[1])

        # 积分依赖检测器出 rho：确保 SSVEP 检测开启且两个频率在候选里
        if not self.ssvep_on.get():
            self.ssvep_on.set(True)
        if self.ssvep_det is None:
            self._rebuild_ssvep_det()
        if self.ssvep_det is not None:
            need = set(freqs)
            if not need.issubset(set(self.ssvep_det.freqs)):
                self._rebuild_ssvep_det()

        # 闪烁方块交给 pygame（ssvep_stim.py）：Tk 无 vsync，画不出稳定的 SSVEP 频闪
        try:
            import subprocess
            if getattr(sys, "frozen", False):
                # 打包后：启动同目录的 SSVEP_Stim.exe
                stim = os.path.join(os.path.dirname(sys.executable), "SSVEP_Stim.exe")
                if not os.path.exists(stim):
                    raise FileNotFoundError("未找到 SSVEP_Stim.exe（应与 BCI_Viewer.exe 同目录）")
                cmd = [stim, "--freq1", "%.4f" % self.test_f1,
                       "--freq2", "%.4f" % self.test_f2]
            else:
                stim = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ssvep_stim.py")
                cmd = [sys.executable, stim,
                       "--freq1", "%.4f" % self.test_f1,
                       "--freq2", "%.4f" % self.test_f2]
            self.test_stim_proc = subprocess.Popen(cmd)
        except Exception as e:  # noqa: BLE001
            self.test_stim_proc = None
            print("[gaze] 启动 pygame 刺激失败:", e)

        win = tk.Toplevel(self.root)
        win.title("SSVEP 注视测试 — 左 %.2f Hz vs 右 %.2f Hz" % (self.test_f1, self.test_f2))
        win.configure(bg="#161b22")
        win.protocol("WM_DELETE_WINDOW", self._test_close)
        self.test_win = win

        hint = ("闪烁方块在 pygame 窗口（vsync 帧同步，稳定）。左方块 %.2f Hz / 右方块 %.2f Hz，"
                "位置在屏宽 1/6 与 5/6，按键 F 全屏、P 暂停、R 重置、Q/Esc 退出。"
                % (self.test_f1, self.test_f2))
        tk.Label(win, text=hint, bg="#161b22", fg="#7a8494",
                 font=("Microsoft YaHei UI", 10), anchor="w", justify="left",
                 wraplength=520).pack(fill="x", padx=12, pady=(12, 4))

        ctrl = tk.Frame(win, bg="#161b22")
        ctrl.pack(fill="x", padx=12, pady=4)
        tk.Label(ctrl, text="测试时间(秒)", bg="#161b22", fg="#c9d1d9",
                 font=("Microsoft YaHei UI", 10)).pack(side="left")
        self.test_dur_var = tk.StringVar(value="10")
        tk.Entry(ctrl, textvariable=self.test_dur_var, width=5,
                 bg="#0d1117", fg="#c9d1d9", insertbackground="#c9d1d9",
                 relief="flat", font=("Consolas", 10)).pack(side="left", padx=(6, 12))
        self.test_start_btn = tk.Button(ctrl, text="开始测试", command=self._test_start,
                                        bg="#238636", fg="#ffffff", activebackground="#2ea043",
                                        relief="flat", font=("Microsoft YaHei UI", 10),
                                        padx=16, cursor="hand2")
        self.test_start_btn.pack(side="left")
        self.test_status_lbl = tk.Label(ctrl, text="未开始", bg="#161b22", fg="#7a8494",
                                        font=("Consolas", 11))
        self.test_status_lbl.pack(side="left", padx=16)

        self.test_result_lbl = tk.Label(win, text="", bg="#161b22", fg="#7ee787",
                                        font=("Microsoft YaHei UI", 12, "bold"),
                                        anchor="w", justify="left")
        self.test_result_lbl.pack(fill="x", padx=12, pady=(2, 10))

        self.test_active = False
        self.test_sum = {self.test_f1: 0.0, self.test_f2: 0.0}
        self.test_cnt = {self.test_f1: 0, self.test_f2: 0}
        self._test_tick_loop()
        self._test_update_status()
        win.lift()

    def _test_close(self):
        self.test_active = False
        self.test_result = None
        if self.test_stim_proc is not None and self.test_stim_proc.poll() is None:
            try:
                self.test_stim_proc.terminate()
            except Exception:  # noqa: BLE001
                pass
        self.test_stim_proc = None
        if self.test_win is not None:
            self.test_win.destroy()
            self.test_win = None

    def _test_tick_loop(self):
        """每 100ms 刷新进度/判定（窗口存活期间持续）。"""
        if self.test_win is None or not self.test_win.winfo_exists():
            return
        self._test_update_status()
        self.test_win.after(100, self._test_tick_loop)

    def _test_start(self):
        try:
            dur = float(self.test_dur_var.get())
        except ValueError:
            dur = 10.0
        self.test_dur = min(300.0, max(1.0, dur))
        self.test_active = True
        self.test_t0 = time.time()
        self.test_sum = {self.test_f1: 0.0, self.test_f2: 0.0}
        self.test_cnt = {self.test_f1: 0, self.test_f2: 0}
        self.test_result = None
        self.test_start_btn.config(text="测试中…", state="disabled",
                                   bg="#bf4c2e", activebackground="#d05a3c")
        self.test_result_lbl.config(text="", fg="#7ee787")
        self._test_update_status()

    def _test_update_status(self):
        if self.test_win is None or not self.test_win.winfo_exists():
            return
        if not self.test_active:
            if self.test_result:
                self.test_status_lbl.config(text="完成")
            return
        elapsed = time.time() - self.test_t0
        if elapsed >= self.test_dur:
            self._test_finish()
            return
        m1 = self.test_sum.get(self.test_f1, 0.0) / max(1, self.test_cnt.get(self.test_f1, 0))
        m2 = self.test_sum.get(self.test_f2, 0.0) / max(1, self.test_cnt.get(self.test_f2, 0))
        self.test_status_lbl.config(
            text="测试中 %.1f/%.0fs | 左%.2fHz:%.3f  右%.2fHz:%.3f"
                 % (elapsed, self.test_dur, self.test_f1, m1, self.test_f2, m2))

    def _test_finish(self):
        self.test_active = False
        m1 = self.test_sum.get(self.test_f1, 0.0) / max(1, self.test_cnt.get(self.test_f1, 0))
        m2 = self.test_sum.get(self.test_f2, 0.0) / max(1, self.test_cnt.get(self.test_f2, 0))
        if m1 == 0.0 and m2 == 0.0:
            self.test_result = None
            self.test_result_lbl.config(
                text="无有效窗口（请确认已连接且 SSVEP 检测在运行）", fg="#f0883e")
        else:
            if m1 > m2:
                win_txt = "左方块 (%.2f Hz)" % self.test_f1
            elif m2 > m1:
                win_txt = "右方块 (%.2f Hz)" % self.test_f2
            else:
                win_txt = "无法区分（积分相等）"
            self.test_result = win_txt
            self.test_result_lbl.config(
                text="判定：注视 %s\n左 %.2fHz 积分均值 %.3f (n=%d)   |   右 %.2fHz 积分均值 %.3f (n=%d)"
                     % (win_txt, self.test_f1, m1, self.test_cnt.get(self.test_f1, 0),
                        self.test_f2, m2, self.test_cnt.get(self.test_f2, 0)),
                fg="#7ee787")
        self.test_status_lbl.config(text="完成")
        self.test_start_btn.config(text="再测一次", state="normal",
                                   bg="#238636", activebackground="#2ea043")

    # ---------------- 闭眼检测（α 波） ----------------

    def _eyes_toggle(self):
        if self.eyes_on.get():
            self._set_eyes_label("等待满窗数据…", "#d29922")
        else:
            self._eyes_cal = None
            self.eyes_state = None
            self._eyes_last = None
            self._eyes_consec = 0
            self.eyes_cal_btn.config(text="校准(睁眼→闭眼)", state="normal")
            self._set_eyes_label("未启用", "#7a8494")

    def _eyes_threshold(self):
        try:
            v = float(self.eyes_thr_var.get())
        except ValueError:
            v = float(EYES_THR_DEFAULT)
        return min(0.99, max(0.02, v))

    def _set_eyes_label(self, text, color="#7a8494"):
        try:
            self.eyes_lbl.config(text=text, fg=color)
        except Exception:  # noqa: BLE001
            pass

    def start_eyes_calib(self):
        """双阶段校准：睁眼 EYES_CAL_S 秒 + 闭眼同样时长。
        闭眼段自动搜索个体 α 峰频(IAF) -> 把 α 带设为 IAF±EYES_IAF_HALF，
        再用新带宽重算两段基线并取中点作阈值（频带与阈值一起校准）。"""
        if self._eyes_cal is not None:
            return
        if not self.eyes_on.get():
            self.eyes_on.set(True)
        self.eyes_band = EYES_BAND      # 重新校准前先回到标准带
        self.eyes_iaf = None
        self.eyes_iaf_prom = 0.0
        self._eyes_cal = {"phase": "open", "t0": time.time(), "open": [], "closed": [],
                          "psd_open": [], "psd_closed": []}
        self.eyes_cal_btn.config(text="校准中…", state="disabled")
        self._set_eyes_label("校准①：请【睁眼】注视屏幕", "#d29922")

    def _eyes_cal_step(self, now):
        cal = self._eyes_cal
        el = now - cal["t0"]

        if cal["phase"] == "open":
            if self.eyes_ratio > 0:
                cal["open"].append(self.eyes_ratio)
            if self._eyes_last_psd is not None:
                cal["psd_open"].append(self._eyes_last_psd)
            self._set_eyes_label("校准①：睁眼注视 %.0f/%.0fs（α=%.3f）"
                                 % (min(el, EYES_CAL_S), EYES_CAL_S, self.eyes_ratio), "#d29922")
            if el >= EYES_CAL_S:
                cal["phase"] = "closed"
                cal["t0"] = now
            return

        if self.eyes_ratio > 0:
            cal["closed"].append(self.eyes_ratio)
        if self._eyes_last_psd is not None:
            cal["psd_closed"].append(self._eyes_last_psd)
        self._set_eyes_label("校准②：请【闭眼】放松 %.0f/%.0fs（α=%.3f）"
                             % (min(el, EYES_CAL_S), EYES_CAL_S, self.eyes_ratio), "#d29922")
        if el < EYES_CAL_S:
            return

        # ---------- 校准结束 ----------
        f = self._eyes_last_f

        # ① 个体 α 峰频：闭眼段平均谱在 6-14Hz 内找峰，抛物线插值到亚频点精度
        iaf = None
        if cal["psd_closed"] and f is not None:
            P = np.mean(np.vstack(cal["psd_closed"]), axis=0)
            m = (f >= EYES_IAF_SEARCH[0]) & (f <= EYES_IAF_SEARCH[1])
            if m.any():
                i = int(np.flatnonzero(m)[int(np.argmax(P[m]))])
                prom = float(P[i]) / max(float(np.median(P[m])), 1e-12)
                self.eyes_iaf_prom = prom
                if prom >= EYES_IAF_MIN_PROM:                # 峰不够突出则不采用
                    delta = 0.0
                    if 0 < i < len(P) - 1:
                        y0, y1, y2 = float(P[i - 1]), float(P[i]), float(P[i + 1])
                        den = y0 - 2.0 * y1 + y2
                        if den != 0.0:
                            delta = max(-1.0, min(1.0, 0.5 * (y0 - y2) / den))
                    iaf = float(f[i] + delta * float(f[1] - f[0]))
        if iaf is not None:
            self.eyes_iaf = iaf
            self.eyes_band = (max(5.0, iaf - EYES_IAF_HALF), min(15.0, iaf + EYES_IAF_HALF))

        # ② 用最终频带重算两段基线（从存下来的谱，保证与频带一致）
        band = self.eyes_band

        def _band_ratio(P):
            a = float(P[(f >= band[0]) & (f <= band[1])].sum())
            t = float(P[(f >= EYES_TOTAL[0]) & (f <= EYES_TOTAL[1])].sum())
            return a / t if t > 0 else 0.0

        if cal["psd_open"] and f is not None:
            self.eyes_open_base = float(np.mean([_band_ratio(P) for P in cal["psd_open"]]))
        elif cal["open"]:
            self.eyes_open_base = float(np.mean(cal["open"]))
        if cal["psd_closed"] and f is not None:
            self.eyes_closed_base = float(np.mean([_band_ratio(P) for P in cal["psd_closed"]]))
        elif cal["closed"]:
            self.eyes_closed_base = float(np.mean(cal["closed"]))

        # ③ 阈值 = 两段中点
        thr = (self.eyes_open_base + self.eyes_closed_base) / 2.0
        if self.eyes_closed_base - self.eyes_open_base < 0.05:
            thr = self.eyes_open_base + 0.05      # 基线差太小：给保底间隔
        thr = min(0.95, max(0.05, thr))
        self.eyes_thr_var.set("%.3f" % thr)
        self._eyes_cal = None
        self.eyes_cal_btn.config(text="校准(睁眼→闭眼)", state="normal")
        iaf_txt = ("IAF %.2fHz(峰/中位 %.1f×)" % (self.eyes_iaf, self.eyes_iaf_prom)
                   if self.eyes_iaf else
                   "IAF未检出(峰/中位 %.1f×，用标准带)" % self.eyes_iaf_prom)
        self._set_eyes_label(
            "校准完成：%s α带 %.1f–%.1fHz | 睁眼 %.3f / 闭眼 %.3f → 阈值 %.3f"
            % (iaf_txt, band[0], band[1], self.eyes_open_base,
               self.eyes_closed_base, thr), "#7ee787")

    def _eyes_update(self, now):
        """α 功率占比（α带 / 3-40Hz）+ 连续去抖，判定闭眼/睁眼。
        α 带默认 8-13Hz；经"校准"后会换成个体 IAF±2Hz。"""
        if now - self._eyes_last_t < EYES_REFRESH_S:
            return
        self._eyes_last_t = now

        chs = self._ssvep_parse_channels()   # 与 SSVEP 共用通道（默认 7,8 = Oz/O2 枕区）
        n = int(EYES_WIN_S * RATE)
        if any(len(self.disp[c - 1]) < n for c in chs):
            self.eyes_state = None
            if self._eyes_cal is None:
                self._set_eyes_label("等待满窗数据（%.0fs）…" % EYES_WIN_S, "#7a8494")
            return

        f = None
        pooled = None
        for c in chs:
            x = np.asarray(list(self.disp[c - 1])[-n:], dtype=np.float64)
            x = x - x.mean()
            f, pxx = sig.welch(x, fs=RATE, nperseg=min(512, len(x)))
            pooled = pxx if pooled is None else pooled + pxx
        if pooled is None or f is None:
            return
        total = float(pooled[(f >= EYES_TOTAL[0]) & (f <= EYES_TOTAL[1])].sum())
        if total <= 0:
            return
        band = self.eyes_band
        self.eyes_ratio = float(pooled[(f >= band[0]) & (f <= band[1])].sum()) / total
        self._eyes_last_psd = pooled      # 校准需要完整谱来自适应频带
        self._eyes_last_f = f

        thr = self._eyes_threshold()
        raw = self.eyes_ratio >= thr
        if raw == self._eyes_last:
            self._eyes_consec += 1
        else:
            self._eyes_last = raw
            self._eyes_consec = 1
        if self._eyes_consec >= EYES_DEBOUNCE:
            self.eyes_state = raw

        if self._eyes_cal is not None:
            self._eyes_cal_step(now)
        elif self.eyes_state is True:
            self._set_eyes_label("闭眼  α=%.3f（带 %.1f–%.1fHz，阈值 %.3f）"
                                 % (self.eyes_ratio, band[0], band[1], thr), "#7ee787")
        elif self.eyes_state is False:
            self._set_eyes_label("睁眼  α=%.3f（带 %.1f–%.1fHz，阈值 %.3f）"
                                 % (self.eyes_ratio, band[0], band[1], thr), "#f0883e")
        else:
            self._set_eyes_label("判定中…  α=%.3f（带 %.1f–%.1fHz，阈值 %.3f）"
                                 % (self.eyes_ratio, band[0], band[1], thr), "#d29922")

    def _draw_eyes_status(self):
        """画布右上角叠加显示闭眼/睁眼状态。"""
        if not self.eyes_on.get():
            return
        c = self.canvas
        w = c.winfo_width()
        if w < 320:
            return
        iaf_s = ("  @%.1fHz" % self.eyes_iaf) if self.eyes_iaf else ""
        if self._eyes_cal is not None:
            txt, col = "闭眼检测：校准中", "#d29922"
        elif self.eyes_state is None:
            txt, col = "闭眼检测：等待数据", "#7a8494"
        elif self.eyes_state:
            txt, col = "闭眼  α=%.3f%s" % (self.eyes_ratio, iaf_s), "#7ee787"
        else:
            txt, col = "睁眼  α=%.3f%s" % (self.eyes_ratio, iaf_s), "#f0883e"
        x1 = w - MARGIN_R
        y1 = MARGIN_T
        c.create_rectangle(x1 - 220, y1, x1, y1 + 26, fill="#0b1220", outline=col)
        c.create_text(x1 - 211, y1 + 13, text=txt, fill=col, anchor="w",
                      font=("Microsoft YaHei UI", 11, "bold"))

    def _ssvep_feed(self, pending):
        """把本 tick 新到的帧按通道喂给检测器（用陷波后的 disp 数据）。"""
        det = self.ssvep_det
        if det is None or not pending:
            return
        n_new = len(pending)
        for i in range(n_new):
            row = {}
            for c in det.channels:
                d = self.disp[c - 1]
                row[c] = d[len(d) - n_new + i]
            det.add(row)

    # ---------------- 数据处理 ----------------

    def _rebuild_disp(self):
        """陷波开关变化时，用 raw 重建 disp 并重置滤波状态"""
        for i in range(CHANNELS):
            vals = np.array(self.raw[i], dtype=np.float64)
            self.disp[i].clear()
            if self.notch_on.get() and vals.size:
                y = sig.lfilter(self._nb, self._na, vals)
                self.disp[i].extend(y.tolist())
            else:
                self.disp[i].extend(vals.tolist())
            self._zi[i] = np.zeros(2)

    def _handle_frames(self, pending):
        """pending: 本 tick 内到达的帧列表（每帧 8 个 int）"""
        if not pending:
            return
        frames = np.array(pending, dtype=np.float64)   # (N, 8)
        for i in range(CHANNELS):
            chunk = frames[:, i]
            self.raw[i].extend([int(v) for v in chunk])
            if self.notch_on.get():
                y, self._zi[i] = sig.lfilter(self._nb, self._na, chunk, zi=self._zi[i])
                self.disp[i].extend([float(v) for v in y])
            else:
                self.disp[i].extend([float(v) for v in chunk])

    def _poll(self):
        pending = []
        pending_seqs = []
        try:
            while True:
                msg = self.outq.get_nowait()
                if msg[0] == "frame":
                    _, seq, ch = msg
                    if not self.paused:
                        self.seq.append(seq)
                        pending.append(ch)
                        pending_seqs.append(seq)
                        self.frames += 1
                elif msg[0] == "status":
                    self.status_lbl.config(text=msg[1], fg="#7ee787")
                elif msg[0] == "error":
                    self.status_lbl.config(text=msg[1], fg="#ff7b72")
                    self.running = False
                    self.btn.config(text="连接")
                    if (self.auto_reconnect.get() and not self._user_disconnect
                            and self._reconnect_after is None):
                        self._reconnect_after = self.root.after(2000, self._auto_reconnect)
        except queue.Empty:
            pass

        self._handle_frames(pending)
        self._ssvep_feed(pending)

        if self.rec_on and self.rec_fh is not None and pending:
            for i, frm in enumerate(pending):
                self.rec_fh.write("%d,%s\n" % (pending_seqs[i], ",".join(str(v) for v in frm)))
                self.rec_frames += 1
            if self.rec_frames % 250 == 0:
                self.rec_fh.flush()
                self.rec_lbl.config(
                    text="● 录制中 %d帧 %.0fs" % (self.rec_frames, time.time() - self.rec_start_t),
                    fg="#ff7b72")

        now = time.time()
        if now - self.last_rate_t >= 1.0:
            self.rate_lbl.config(text="%.0f fps" % (self.frames / (now - self.last_rate_t)))
            self.frames = 0
            self.last_rate_t = now

        if self.ssvep_on.get() and self.ssvep_det is not None:
            before = self.ssvep_det.scores
            self.ssvep_det.update(now)
            if self.ssvep_det.scores is not before:
                if self.ssvep_integrate:
                    for f, r in self.ssvep_det.scores.items():
                        self.ssvep_sum[f] = self.ssvep_sum.get(f, 0.0) + r
                        self.ssvep_cnt[f] = self.ssvep_cnt.get(f, 0) + 1
                if self.test_active and self.test_f1 is not None:
                    for f, r in self.ssvep_det.scores.items():
                        if f == self.test_f1 or f == self.test_f2:
                            self.test_sum[f] = self.test_sum.get(f, 0.0) + r
                            self.test_cnt[f] = self.test_cnt.get(f, 0) + 1
                    self._test_update_status()
                if self.bcast is not None:
                    self.bcast.publish(self._bcast_state())

        if self.eyes_on.get():
            self._eyes_update(now)

        self.redraw()
        self.root.after(33, self._poll)

    def _auto_reconnect(self):
        self._reconnect_after = None
        if self.running or self._user_disconnect:
            return
        self.status_lbl.config(text="自动重连...", fg="#d29922")
        self.toggle_connect()

    # ---------------- 绘制 ----------------

    def redraw(self):
        if self.spectrum_on.get():
            self._draw_spectrum()
        else:
            self._draw_waveform()
        if self.ssvep_on.get():
            self._draw_ssvep_panel()
        self._draw_eyes_status()

    def _draw_waveform(self):
        c = self.canvas
        w = c.winfo_width()
        h = c.winfo_height()
        if w < 100 or h < 100:
            return
        c.delete("all")
        c.create_rectangle(0, 0, w, h, fill="#101418", outline="")

        base_h = h - (SSVEP_PANEL_H if self.ssvep_on.get() else 0)
        plot_w = w - MARGIN_L - MARGIN_R
        axis_bottom = base_h - MARGIN_B
        avail = max(60, axis_bottom - MARGIN_T)
        chs = [c - 1 for c in self._disp_channels()]     # 只画勾选显示的通道
        k = max(1, len(chs))
        # 通道少时自动放大每个面板（最多 320px），便于看细节
        panel_h = int(min(320, max(46, (avail - (k - 1) * PANEL_GAP) / k)))
        total_panels = k * panel_h + (k - 1) * PANEL_GAP
        top = MARGIN_T + max(0, (avail - total_panels) // 2)
        n = len(self.seq)
        scale = self._scale()
        unit = self._unit_label()

        for idx, ch in enumerate(chs):
            y0 = top + idx * (panel_h + PANEL_GAP)
            y1 = y0 + panel_h
            c.create_rectangle(MARGIN_L, y0, w - MARGIN_R, y1,
                               fill="#161b22", outline="#2a323c")
            for gi in range(1, 5):
                gy = y0 + panel_h * gi / 5
                c.create_line(MARGIN_L, gy, w - MARGIN_R, gy, fill="#1f2831")

            if n >= 2:
                vals = np.array(self.disp[ch], dtype=np.float64) * scale
                vmin, vmax = float(vals.min()), float(vals.max())
                if self.auto_scale.get():
                    if vmax - vmin < 1e-6:
                        mid = (vmax + vmin) / 2
                        vmin, vmax = mid - 0.5, mid + 0.5
                else:
                    vmin, vmax = -8388608.0 * scale, 8388607.0 * scale
                span = (vmax - vmin) or 1.0

                step = max(1, n // 900)
                pts = []
                for i in range(0, n, step):
                    x = MARGIN_L + plot_w * i / (WINDOW_POINTS - 1)
                    y = y1 - (vals[i] - vmin) * panel_h / span
                    pts.append(x)
                    pts.append(y)
                if len(pts) >= 4:
                    c.create_line(*pts, fill=COLORS[ch], width=1)

                vpp = vmax - vmin
                c.create_text(w - MARGIN_R - 2, y1 - 2,
                              text="%.0f%spp" % (vpp, unit),
                              fill="#7a8494", anchor="se", font=("Consolas", 8))

            c.create_text(MARGIN_L - 6, y0 + panel_h / 2, text="CH%d" % (ch + 1),
                          fill=COLORS[ch], anchor="e", font=("Consolas", 11, "bold"))

        for sec in range(WINDOW_S + 1):
            t = WINDOW_S - sec
            x = MARGIN_L + plot_w * (1 - t / WINDOW_S)
            c.create_line(x, top + total_panels, x, axis_bottom + 4, fill="#1f2831")
            c.create_text(x, axis_bottom + 14, text="-%ds" % t,
                          fill="#7a8494", font=("Consolas", 9))

    def _draw_spectrum(self):
        c = self.canvas
        w = c.winfo_width()
        h = c.winfo_height()
        if w < 100 or h < 100:
            return
        c.delete("all")
        c.create_rectangle(0, 0, w, h, fill="#101418", outline="")

        plot_w = w - MARGIN_L - MARGIN_R
        top = MARGIN_T
        bottom = h - MARGIN_B - (SSVEP_PANEL_H if self.ssvep_on.get() else 0)
        c.create_rectangle(MARGIN_L, top, w - MARGIN_R, bottom,
                           fill="#161b22", outline="#2a323c")

        n = min(FFT_POINTS, len(self.seq))
        if n < 64:
            c.create_text(MARGIN_L + plot_w / 2, top + (bottom - top) / 2,
                          text="等待数据...", fill="#7a8494", font=("Microsoft YaHei UI", 12))
            return

        win = np.hanning(n)
        freqs = np.fft.rfftfreq(n, 1.0 / RATE)
        fmax = 100.0
        mask = freqs <= fmax
        fx = freqs[mask]

        vis = [c - 1 for c in self._disp_channels()]     # 只画勾选显示的通道
        all_db = []
        traces = {}
        for ch in vis:
            x = np.array(list(self.disp[ch])[-n:], dtype=np.float64)
            mag = np.abs(np.fft.rfft(x * win))
            mag = mag / (n * np.sum(win) / n)
            db = 20.0 * np.log10(mag[mask] + 1e-12)
            all_db.extend(db.tolist())
            traces[ch] = db

        lo, hi = min(all_db), max(all_db)
        if hi - lo < 20:
            lo, hi = hi - 60, hi

        def x_px(f):
            return MARGIN_L + plot_w * f / fmax

        def y_px(d):
            return bottom - (d - lo) * (bottom - top) / (hi - lo)

        for gi in range(6):
            f = fmax * gi / 5
            gy = bottom - gi * (bottom - top) / 5
            c.create_line(MARGIN_L, gy, w - MARGIN_R, gy, fill="#1f2831")
            c.create_text(MARGIN_L - 4, gy, text="%ddB" % int(hi - gi * (hi - lo) / 5),
                          fill="#7a8494", anchor="e", font=("Consolas", 8))

        for gi in range(11):
            f = fmax * gi / 10
            gx = x_px(f)
            c.create_line(gx, top, gx, bottom, fill="#1f2831")
            c.create_text(gx, bottom + 12, text="%dHz" % int(f),
                          fill="#7a8494", font=("Consolas", 9))

        for ch in vis:
            pts = []
            for i in range(0, fx.size, max(1, fx.size // 500)):
                pts.append(x_px(fx[i]))
                pts.append(y_px(traces[ch][i]))
            if len(pts) >= 4:
                c.create_line(*pts, fill=COLORS[ch], width=1)

        c.create_text(MARGIN_L, top + 4, text="50Hz陷波: %s" % ("开" if self.notch_on.get() else "关"),
                      fill="#d29922", anchor="nw", font=("Microsoft YaHei UI", 10))
        for i, ch in enumerate(vis):
            c.create_text(w - MARGIN_R - 4, top + 4 + i * 14,
                          text="CH%d" % (ch + 1), fill=COLORS[ch],
                          anchor="ne", font=("Consolas", 9))

    def _draw_ssvep_panel(self):
        c = self.canvas
        w = c.winfo_width()
        h = c.winfo_height()
        if w < 320 or h < 180:
            return
        det = self.ssvep_det
        y0 = h - SSVEP_PANEL_H
        c.create_rectangle(0, y0, w, h, fill="#0b1220", outline="")
        c.create_rectangle(MARGIN_L, y0 + 5, w - MARGIN_R, h - 3,
                           fill="#161b22", outline="#2a323c")
        if det is None:
            return

        if not det.scores:
            c.create_text(MARGIN_L + 12, (y0 + h) / 2,
                          text="SSVEP: 等待满窗数据（至少 %.0fs）..." % (det.window_n / det.rate),
                          fill="#7a8494", anchor="w", font=("Microsoft YaHei UI", 11))
            return

        c.create_text(MARGIN_L + 12, y0 + 15, text="SSVEP  CCA",
                      fill="#58a6ff", anchor="w", font=("Consolas", 11, "bold"))
        c.create_text(MARGIN_L + 12, y0 + 31,
                      text="通道 " + ",".join(str(x) for x in det.channels),
                      fill="#7a8494", anchor="w", font=("Microsoft YaHei UI", 9))
        dec = det.decision
        dec_text = ("注视 %.1f Hz" % dec) if dec else "未检测"
        dec_color = "#7ee787" if dec else "#7a8494"
        c.create_text(MARGIN_L + 12, y0 + 53, text=dec_text, fill=dec_color, anchor="w",
                      font=("Microsoft YaHei UI", 14, "bold"))
        if self.ssvep_integrate:
            n = max(self.ssvep_cnt.values(), default=0)
            c.create_text(MARGIN_L + 12, y0 + 76,
                          text="积分中 N=%d" % n, fill="#d29922", anchor="w",
                          font=("Microsoft YaHei UI", 9, "bold"))
        else:
            c.create_text(MARGIN_L + 12, y0 + 76,
                          text="未积分", fill="#57606a", anchor="w",
                          font=("Microsoft YaHei UI", 9))
        dead = self._dead_channels()
        if dead:
            c.create_text(MARGIN_L + 12, y0 + 91,
                          text="⚠ " + " ".join("CH%d 无信号/满码" % c for c in dead),
                          fill="#ff7b72", anchor="w", font=("Microsoft YaHei UI", 9, "bold"))

        freqs = sorted(det.freqs)
        bar_area_w = max(80, (w - MARGIN_L - MARGIN_R) - 210)
        bw = max(50, min(150, (bar_area_w - 12 * (len(freqs) - 1)) // max(1, len(freqs))))
        x0 = MARGIN_L + 205
        track_y0, track_h = y0 + 12, 40
        for k, f in enumerate(freqs):
            x = x0 + k * (bw + 12)
            rho = det.scores.get(f, 0.0)
            c.create_rectangle(x, track_y0, x + bw, track_y0 + track_h,
                               fill="#0d1117", outline="#2a323c")
            fh = max(2.0, track_h * min(1.0, max(0.0, rho)))
            c.create_rectangle(x, track_y0 + track_h - fh, x + bw, track_y0 + track_h,
                               fill="#1f6feb", outline="")
            c.create_text(x + bw / 2, track_y0 + 5, text="%.3f" % rho,
                          fill="#d29922", anchor="n", font=("Consolas", 9, "bold"))
            c.create_text(x + bw / 2, track_y0 + track_h + 10, text="%.2fHz" % f,
                          fill="#c9d1d9", font=("Consolas", 10))
            n = self.ssvep_cnt.get(f, 0)
            if self.ssvep_integrate and n > 0:
                avg = self.ssvep_sum.get(f, 0.0) / n
                c.create_text(x + bw / 2, track_y0 + track_h + 24,
                              text="均 %.3f" % avg, fill="#7ee787",
                              font=("Consolas", 9, "bold"))
            else:
                c.create_text(x + bw / 2, track_y0 + track_h + 24,
                              text="均 --", fill="#57606a",
                              font=("Consolas", 9))

        bp_txt = "· 带通%.0f-%.0fHz" % det.bandpass if det.bandpass else "· 无带通"
        c.create_text(w - MARGIN_R - 6, y0 + 14,
                      text="阈值 %.3f · 连续一致2次 · 刷新0.5s %s" % (det.threshold, bp_txt),
                      fill="#57606a", anchor="ne", font=("Microsoft YaHei UI", 9))

    def _on_close(self):
        self._stop_recording()
        if self.bcast is not None:
            self.bcast.stop()
            self.bcast = None
        if self.reader:
            self.reader.disconnect()
        self.root.destroy()


def selftest(host, port):
    # scipy 滤波自检（打包后验证 scipy 可用）
    b, a = sig.iirnotch(NOTCH_FREQ, NOTCH_Q, RATE)
    t = np.arange(RATE) / RATE
    x = np.sin(2 * np.pi * 50 * t) + 0.1 * np.sin(2 * np.pi * 10 * t)
    y = sig.lfilter(b, a, x)
    att = 20 * np.log10(np.std(y) / np.std(x) + 1e-12)
    print("scipy OK, 50Hz 陷波衰减: %.1f dB" % att)

    if not cca_selftest():
        print("CCA 自检失败")
        return 1

    outq = queue.Queue()
    r = StreamReader(host, port, outq)
    r.start()
    frames = 0
    t0 = time.time()
    while time.time() - t0 < 2.0:
        try:
            msg = outq.get(timeout=0.5)
        except queue.Empty:
            continue
        if msg[0] == "frame":
            frames += 1
            if frames <= 2:
                print("frame", msg[1], msg[2])
        elif msg[0] == "status":
            print(msg[1])
        elif msg[0] == "error":
            print(msg[1])
            return 1
    r.disconnect()
    print("收到 %d 帧 / %.2fs = %.0f fps" % (frames, time.time() - t0,
                                            frames / max(0.01, time.time() - t0)))
    return 0 if frames > 100 else 1


def main():
    args = sys.argv[1:]
    if "--selftest" in args:
        host = DEFAULT_HOST
        port = DEFAULT_PORT
        if len(args) >= 3 and args[0] == "--selftest":
            host = args[1]
            port = int(args[2])
        return selftest(host, port)

    root = tk.Tk()
    Viewer(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
