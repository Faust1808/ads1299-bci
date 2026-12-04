# -*- coding: utf-8 -*-
"""SSVEP 在线检测：典型相关分析（CCA）。

全部计算用 NumPy 向量化（SVD 求典型相关系数），不写逐样本 Python 循环。
检测流程：
    1. 取选定通道最近 WINDOW_S 秒数据，按窗去均值；
    2. 对每个候选频率构造参考信号（正弦/余弦基，含 1~H 次谐波）；
    3. 计算 EEG 与参考信号的最大典型相关系数 rho；
    4. rho 最大且满足阈值 + 与次大值拉开距离，并连续多次一致才判定注视目标。
"""

from collections import deque

import numpy as np
from scipy import signal as sig


def make_reference(freqs, rate, n_samples, n_harmonics=2, t0=0.0):
    """为每个候选频率生成 (2*n_harmonics, n_samples) 的正弦/余弦参考矩阵。"""
    t = np.arange(n_samples) / rate + t0
    refs = {}
    for f in freqs:
        rows = []
        for h in range(1, n_harmonics + 1):
            rows.append(np.sin(2 * np.pi * f * h * t))
            rows.append(np.cos(2 * np.pi * f * h * t))
        refs[float(f)] = np.vstack(rows)
    return refs


def cca(X, Y, reg=1e-6):
    """X:(ch, n), Y:(ref, n) -> 最大典型相关系数（SVD 法，向量化）。"""
    n = X.shape[1]
    Xc = X - X.mean(axis=1, keepdims=True)
    Yc = Y - Y.mean(axis=1, keepdims=True)
    Cxx = Xc @ Xc.T / (n - 1) + np.eye(X.shape[0]) * reg
    Cyy = Yc @ Yc.T / (n - 1) + np.eye(Y.shape[0]) * reg
    Cxy = Xc @ Yc.T / (n - 1)
    Lx = np.linalg.cholesky(Cxx)
    Ly = np.linalg.cholesky(Cyy)
    K = np.linalg.solve(Lx, Cxy)
    K = np.linalg.solve(Ly, K.T).T
    return float(np.linalg.svd(K, compute_uv=False)[0])


class SSVEPDetector:
    """滑动窗口 + 滑窗刷新 + 连续判定去抖的 SSVEP 检测器。"""

    def __init__(self, channels, freqs, rate=250.0, window_s=3.0, refresh_s=0.5,
                 n_harmonics=2, threshold=0.45, margin=0.06, debounce=2,
                 bandpass=(8.0, 30.0), band_order=2):
        self.channels = [int(c) for c in channels]
        self.freqs = sorted(float(f) for f in freqs)
        self.rate = rate
        self.window_n = int(round(rate * window_s))
        self.refresh_s = refresh_s
        self.n_harmonics = n_harmonics
        self.threshold = threshold
        self.margin = margin
        self.debounce = max(1, int(debounce))
        self.band_order = band_order
        self.bandpass = tuple(bandpass) if bandpass else None
        self._sos = None
        self.buf = {c: deque(maxlen=self.window_n) for c in self.channels}
        self._refs = None
        self._last_t = -1.0
        self._last_cand = None
        self._consec = 0
        self.scores = {}          # 频率 -> 最近一次 rho
        self.decision = None      # 当前判定（Hz 或 None）

    # ---------- 数据输入 ----------

    def add(self, row):
        """row: {channel: 最新采样值}，逐帧调用。"""
        for c in self.channels:
            if c in row:
                self.buf[c].append(float(row[c]))

    def feed_block(self, X):
        """测试用：直接灌入 (ch, n) 数据块。"""
        for i, c in enumerate(self.channels):
            self.buf[c].clear()
            self.buf[c].extend(X[i].tolist())

    def _get_refs(self):
        if self._refs is None:
            self._refs = make_reference(self.freqs, self.rate, self.window_n,
                                        self.n_harmonics)
        return self._refs

    def reset(self):
        for c in self.channels:
            self.buf[c].clear()
        self._last_t = -1.0
        self._last_cand = None
        self._consec = 0
        self.scores = {}
        self.decision = None

    def set_bandpass(self, low, high):
        """开关带通：(5.0, 40.0) 或 (None, None) 关闭。"""
        if low is None or high is None:
            self.bandpass = None
        else:
            self.bandpass = (float(low), float(high))
        self._sos = None

    def _get_sos(self):
        if self._sos is None and self.bandpass is not None:
            self._sos = sig.butter(self.band_order, self.bandpass,
                                   btype="bandpass", fs=self.rate, output="sos")
        return self._sos

    # ---------- 检测 ----------

    def update(self, now=None, force=False):
        """有完整窗口且距上次刷新足够久时跑一次 CCA，返回本次判定或 None。"""
        if any(len(self.buf[c]) < self.window_n for c in self.channels):
            return None
        if now is None:
            now = 0.0
        if not force and self._last_t >= 0 and now - self._last_t < self.refresh_s:
            return None
        self._last_t = now

        X = np.array([list(self.buf[c]) for c in self.channels], dtype=np.float64)
        sos = self._get_sos()
        if sos is not None:
            X = sig.sosfiltfilt(sos, X, axis=1)
        refs = self._get_refs()
        scores = {f: cca(X, refs[f]) for f in self.freqs}
        self.scores = scores

        fs = self.freqs
        rhos = np.array([scores[f] for f in fs], dtype=np.float64)
        imax = int(np.argmax(rhos))
        rmax = float(rhos[imax])
        others = np.delete(rhos, imax)
        second = float(others.max()) if others.size else 0.0

        cand = fs[imax] if (rmax >= self.threshold and (rmax - second) >= self.margin) else None
        if cand is not None and cand == self._last_cand:
            self._consec += 1
        else:
            self._consec = 1
            self._last_cand = cand
        self.decision = cand if self._consec >= self.debounce else None
        return self.decision


def cca_selftest():
    """合成数据自检：10Hz / 12Hz 信号叠加噪声，应被正确识别。"""
    rng = np.random.default_rng(7)
    rate, n = 250.0, 750
    t = np.arange(n) / rate
    det = SSVEPDetector([6, 7, 8], [8.57, 10.0, 12.0, 15.0],
                        rate=rate, window_s=3.0, refresh_s=3.0)
    ok = True
    for f0 in (10.0, 12.0):
        X = np.stack([
            np.sin(2 * np.pi * f0 * t) + 0.03 * np.sin(2 * np.pi * 50 * t) + rng.normal(0, 0.35, n),
            0.8 * np.cos(2 * np.pi * f0 * t + 0.3) + 0.03 * np.sin(2 * np.pi * 50 * t) + rng.normal(0, 0.35, n),
            0.7 * np.sin(2 * np.pi * f0 * t + 0.7) + 0.03 * np.sin(2 * np.pi * 50 * t) + rng.normal(0, 0.35, n),
        ])
        det.reset()
        det.feed_block(X)
        dec = det.update(force=True)
        dec = det.update(force=True)   # 连续一致两次才出判定
        rho = det.scores.get(f0, 0.0)
        print("CCA 自检: 真实 %.1fHz -> 判定 %s, rho=%.3f" % (f0, dec, rho))
        ok = ok and (dec == f0)
    return ok
