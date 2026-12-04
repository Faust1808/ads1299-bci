#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""分析上位机录制功能生成的原始数据（CSV）：频谱 + 滑动 CCA。

用法:
    python analyze_rec.py                       # 分析 recordings/ 下所有 csv
    python analyze_rec.py a.csv b.csv           # 指定文件
    python analyze_rec.py --channels 6,7,8 --freqs 10,12 --plot cmp.png

输出: 每个文件的时长/帧率、4~45Hz 频谱峰、各候选频率 CCA rho 均值±标准差;
多文件时叠加对比图（PSD + CCA 柱状图）存为 PNG。
"""

import argparse
import glob
import os

import numpy as np
from scipy import signal as sig

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

from ssvep_cca import cca, make_reference

RATE = 250.0
plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei"]
plt.rcParams["axes.unicode_minus"] = False


def load_rec(path):
    meta = {}
    rows = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            if line.startswith("#"):
                body = line[1:].strip()
                if "=" in body:
                    k, _, v = body.partition("=")
                    meta[k.strip()] = v.strip()
                continue
            if line.startswith("seq"):
                continue
            parts = line.split(",")
            if len(parts) == 9:
                try:
                    rows.append([int(x) for x in parts])
                except ValueError:
                    continue
    if not rows:
        return None
    arr = np.array(rows, dtype=np.int64)
    seq = arr[:, 0]
    data = arr[:, 1:].astype(np.float64)
    span = int(seq[-1] - seq[0])
    fps = RATE * (len(seq) - 1) / span if span > 0 else RATE
    return meta, seq, data, fps


def avg_psd(data, chans):
    nperseg = min(1024, max(64, data.shape[0]))
    f, p = sig.welch(data[:, chans].T, fs=RATE, nperseg=nperseg, axis=-1)
    return f, np.mean(p, axis=0)


def top_peaks(f, p, lo=4.0, hi=45.0, n=6):
    m = (f >= lo) & (f <= hi)
    ff, pp = f[m], p[m]
    if pp.size < 3:
        return []
    idx = (np.arange(1, pp.size - 1) + 1)[(pp[1:-1] > pp[:-2]) & (pp[1:-1] > pp[2:])]
    if idx.size == 0:
        return []
    order = np.argsort(pp[idx])[::-1][:n]
    return [(float(ff[i]), float(pp[i])) for i in idx[order]]


def cca_analysis(data, chans, freqs, window_s=3.0, step_s=0.5,
                 bp=(5.0, 40.0), n_harmonics=2):
    X = data[:, chans].T
    n = int(round(RATE * window_s))
    if X.shape[1] < n:
        return {f: np.array([]) for f in freqs}
    sos = sig.butter(2, bp, btype="bandpass", fs=RATE, output="sos") if bp else None
    step = max(1, int(round(RATE * step_s)))
    refs = make_reference(freqs, RATE, n, n_harmonics)
    scores = {f: [] for f in freqs}
    for i in range(0, X.shape[1] - n + 1, step):
        seg = X[:, i:i + n]
        if sos is not None:
            seg = sig.sosfiltfilt(sos, seg, axis=1)
        for f in freqs:
            scores[f].append(cca(seg, refs[f]))
    return {f: np.array(v) for f, v in scores.items()}


def plot_summary(results, out):
    nf = len(results)
    if nf == 0:
        return
    fig, axes = plt.subplots(2, 1, figsize=(11, 8))
    ax = axes[0]
    for res in results:
        f, p = res["psd"]
        ax.plot(f, 10 * np.log10(p + 1e-12), label=res["label"])
    ax.set_xlim(0, 60)
    ax.set_xlabel("Hz")
    ax.set_ylabel("dB")
    ax.set_title("PSD（所选通道平均）")
    ax.legend(fontsize=8)
    ax.grid(alpha=0.3)

    ax = axes[1]
    freqs = sorted(results[0]["cca"].keys())
    x = np.arange(len(freqs))
    w = 0.8 / max(1, nf)
    for i, res in enumerate(results):
        means = [float(res["cca"][f].mean()) for f in freqs]
        ax.bar(x + i * w - 0.4 + w / 2, means, w, label=res["label"])
    ax.set_xticks(x)
    ax.set_xticklabels(["%.2f Hz" % f for f in freqs])
    ax.set_ylabel("CCA rho 均值")
    ax.set_ylim(0, 1)
    ax.set_title("CCA rho（%ds 窗滑动）" % 3.0)
    ax.legend(fontsize=8)
    ax.grid(alpha=0.3)
    fig.tight_layout()
    fig.savefig(out, dpi=120)
    print("对比图已保存:", out)


def main():
    ap = argparse.ArgumentParser(description="分析 BCI 录制原始数据")
    ap.add_argument("files", nargs="*", help="CSV 文件，缺省扫描 recordings/")
    ap.add_argument("--channels", default="6,7,8", help="参与分析的通道，默认 6,7,8")
    ap.add_argument("--freqs", default="10,12", help="CCA 候选频率，逗号分隔")
    ap.add_argument("--window", type=float, default=3.0, help="CCA 窗长秒")
    ap.add_argument("--plot", default="", help="输出对比图 PNG 路径")
    args = ap.parse_args()

    files = args.files
    if not files:
        here = os.path.dirname(os.path.abspath(__file__))
        files = sorted(glob.glob(os.path.join(here, "recordings", "*.csv")))
    if not files:
        print("没有找到录制文件，请先在上位机录制，或指定文件路径")
        return 1

    chans = [int(c) - 1 for c in args.channels.split(",") if c.strip()]
    freqs = [float(x) for x in args.freqs.split(",") if x.strip()]
    results = []
    for path in files:
        r = load_rec(path)
        if r is None:
            print("跳过空文件:", path)
            continue
        meta, seq, data, fps = r
        cond = meta.get("condition", os.path.basename(path))
        label = "%s [%s]" % (cond, os.path.basename(path))
        dur = len(seq) / fps
        f, p = avg_psd(data, chans)
        peaks = top_peaks(f, p)
        scores = cca_analysis(data, chans, freqs, window_s=args.window)
        print("=" * 64)
        print(label)
        print("  时长 %.1fs  帧数 %d  实际 %.0f SPS" % (dur, len(seq), fps))
        if peaks:
            print("  频谱峰(4-45Hz): " + ", ".join(
                "%.2fHz(%.0fdB)" % (pf, 10 * np.log10(pp + 1e-12)) for pf, pp in peaks))
        for fq in freqs:
            v = scores[fq]
            if v.size:
                print("  CCA %.2fHz: 均值 %.3f ± %.3f (n=%d)" % (fq, v.mean(), v.std(), v.size))
            else:
                print("  CCA %.2fHz: 数据太短，无窗口" % fq)
        results.append({"label": label, "psd": (f, p), "cca": scores})

    if args.plot and results:
        plot_summary(results, args.plot)
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
