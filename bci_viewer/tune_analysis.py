#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""深入调优：通道组合/双极导联/频谱判别器，找 10Hz 与 12Hz 的最佳区分方式。"""

import glob
import os

import numpy as np
from scipy import signal as sig

from analyze_rec import load_rec
from ssvep_cca import cca, make_reference

RATE = 250.0
BP = (8.0, 30.0)
WIN = 2.0
HARM = 2


def montages():
    return {
        "678": [5, 6, 7],
        "67": [5, 6],
        "78": [6, 7],
        "68": [5, 7],
        "ch6": [5],
        "ch7": [6],
        "ch8": [7],
        "bip(7-6,7-8)": "bip",
    }


def build_montage(X, spec):
    if spec == "bip":
        return np.vstack([X[:, 6] - X[:, 5], X[:, 6] - X[:, 7]])
    return X[:, spec].T


def cca_scores(Y, freqs, win_s, harm):
    sos = sig.butter(2, BP, btype="bandpass", fs=RATE, output="sos")
    n = int(round(RATE * win_s))
    refs = make_reference(freqs, RATE, n, harm)
    out = {f: [] for f in freqs}
    for i in range(0, Y.shape[1] - n + 1, int(RATE * 0.5)):
        seg = sig.sosfiltfilt(sos, Y[:, i:i + n], axis=1)
        for f in freqs:
            out[f].append(cca(seg, refs[f]))
    return {f: np.array(v) for f, v in out.items()}


def acc_of(scores, freqs, target):
    arr = np.array([scores[f] for f in freqs]).T
    pred = np.array(freqs)[arr.argmax(axis=1)]
    return (pred == target).mean()


def spectral_metrics(Y):
    """逐窗 FFT：P10、P12、噪声中值，返回 argmax 判别。"""
    sos = sig.butter(2, BP, btype="bandpass", fs=RATE, output="sos")
    n = int(round(RATE * WIN))
    win = np.hanning(n)
    freqs_fft = np.fft.rfftfreq(n, 1.0 / RATE)
    def band_power(ps, lo, hi):
        m = (freqs_fft >= lo) & (freqs_fft <= hi)
        return ps[m].mean()
    p10s, p12s, snr10s, snr12s = [], [], [], []
    for i in range(0, Y.shape[1] - n + 1, int(RATE * 0.5)):
        seg = sig.sosfiltfilt(sos, Y[:, i:i + n], axis=1)
        ps = np.mean(np.abs(np.fft.rfft(seg * win, axis=1)) ** 2, axis=0)
        p10 = band_power(ps, 9.5, 10.5)
        p12 = band_power(ps, 11.5, 12.5)
        noise = np.median(ps[(freqs_fft >= 8) & (freqs_fft <= 30)])
        p10s.append(p10); p12s.append(p12)
        snr10s.append(p10 / max(noise, 1e-12)); snr12s.append(p12 / max(noise, 1e-12))
    return np.array(p10s), np.array(p12s), np.array(snr10s), np.array(snr12s)


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    files = {}
    for p in sorted(glob.glob(os.path.join(here, "recordings", "*.csv"))):
        name = os.path.basename(p)
        if "10Hz" in name:
            files["10Hz"] = p
        elif "12Hz" in name:
            files["12Hz"] = p
        elif "不注视" in name:
            files["rest"] = p
    data = {k: load_rec(p)[2] for k, p in files.items()}
    freqs = [10.0, 12.0]

    print("===== CCA 通道/导联对比 (bp8-30, 2s, h2) =====")
    print("%-14s %6s %6s %6s %6s %6s | %5s %5s" % (
        "montage", "r10", "r12", "m10", "m12", "FPm", "a10", "a12"))
    best = []
    for name, spec in montages().items():
        Y = {k: build_montage(data[k], spec) for k in data}
        sc = {k: cca_scores(Y[k], freqs, WIN, HARM) for k in data}
        r10 = sc["10Hz"][10.0].mean(); r12 = sc["12Hz"][12.0].mean()
        m10 = r10 - sc["10Hz"][12.0].mean()
        m12 = r12 - sc["12Hz"][10.0].mean()
        fp = max(sc["rest"][f].mean() for f in freqs)
        a10 = acc_of(sc["10Hz"], freqs, 10.0); a12 = acc_of(sc["12Hz"], freqs, 12.0)
        print("%-14s %6.3f %6.3f %6.3f %6.3f %6.3f | %5.2f %5.2f" % (
            name, r10, r12, m10, m12, fp, a10, a12))
        best.append((m10 + m12, name, a10, a12))
    best.sort(reverse=True)
    print("最佳:", best[0])

    print("\n===== 频谱判别器 (P10 vs P12, 含 SNR) =====")
    for name in data:
        Y = data[name][:, [6, 7]].T   # CH7/CH8（CH6 满码，排除）
        p10, p12, s10, s12 = spectral_metrics(Y)
        # 用 P10>P12 判 10Hz；用 SNR 高低判
        a_p = (p10 > p12).mean()
        a_s = (s10 > s12).mean()
        print("%-6s P10>P12 判10Hz: %.2f   SNR10>SNR12 判10Hz: %.2f" % (name, a_p, a_s))

    print("\n===== 阈值化频谱判别 (log2(P10/P12) 阈值, 无判别=休息) =====")
    import math
    Y = {k: data[k][:, [6, 7]].T for k in data}
    for thr in (0.3, 0.5, 0.7):
        row = []
        for name in ("10Hz", "12Hz", "rest"):
            p10, p12, _, _ = spectral_metrics(Y[name])
            ratio = np.log2(p10 / np.maximum(p12, 1e-12))
            dec = np.where(np.abs(ratio) > thr, np.where(ratio > 0, 10.0, 12.0), 0.0)
            none = (dec == 0).mean()
            if name == "10Hz":
                corr = (dec == 10).mean()
                wrong = (dec == 12).mean()
            elif name == "12Hz":
                corr = (dec == 12).mean()
                wrong = (dec == 10).mean()
            else:
                corr = wrong = 0.0
            row.append("none=%.2f 10=%.2f 12=%.2f" % (none, corr, wrong))
        print("thr=%.1f  " % thr + "   ".join(row))


if __name__ == "__main__":
    import sys
    sys.exit(main())
