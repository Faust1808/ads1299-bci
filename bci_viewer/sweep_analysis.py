#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""参数扫描：在录制数据上对比带通/窗长/谐波/空间滤波，找区分度最好的配置。

用法:
    python sweep_analysis.py                 # 自动扫描 recordings/ 下 10Hz/12Hz/不注视 文件
    python sweep_analysis.py --freqs 10,12 --bp "8,40;6,30" --windows 2,3,4

输出: 各配置下每个条件的 rho、目标-干扰余量、以及逐窗 argmax 判别率。
"""

import argparse
import glob
import os

import numpy as np
from scipy import signal as sig

from analyze_rec import load_rec
from ssvep_cca import cca, make_reference

RATE = 250.0


def find_recordings(here):
    files = sorted(glob.glob(os.path.join(here, "recordings", "*.csv")))
    out = {}
    for p in files:
        name = os.path.basename(p)
        if "10Hz" in name:
            out.setdefault("10Hz", p)
        elif "12Hz" in name:
            out.setdefault("12Hz", p)
        elif "不注视" in name or "rest" in name:
            out.setdefault("rest", p)
        else:
            out.setdefault("other", p)
    return out


def cca_seq(X, chans, freqs, bp, win_s, harm, car=False):
    Y = X[:, chans].T
    if car:
        Y = Y - Y.mean(axis=0, keepdims=True)
    sos = sig.butter(2, bp, btype="bandpass", fs=RATE, output="sos")
    n = int(round(RATE * win_s))
    refs = make_reference(freqs, RATE, n, harm)
    out = {f: [] for f in freqs}
    for i in range(0, Y.shape[1] - n + 1, int(RATE * 0.5)):
        seg = sig.sosfiltfilt(sos, Y[:, i:i + n], axis=1)
        for f in freqs:
            out[f].append(cca(seg, refs[f]))
    return {f: np.array(v) for f, v in out.items()}


def argmax_acc(scores, freqs, target):
    arr = np.array([scores[f] for f in freqs]).T
    pred = np.array(freqs)[arr.argmax(axis=1)]
    return (pred == target).mean()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--freqs", default="8.57,10,12,15", help="候选频率")
    ap.add_argument("--bp", default="5,40;8,40;7,35;6,30;8,30", help="带通组合;分隔")
    ap.add_argument("--windows", default="2,3,4", help="窗长秒,逗号分隔")
    ap.add_argument("--channels", default="6,7,8")
    ap.add_argument("--harm", default="1,2")
    args = ap.parse_args()

    here = os.path.dirname(os.path.abspath(__file__))
    recs = find_recordings(here)
    if "10Hz" not in recs or "12Hz" not in recs:
        print("需要在 recordings/ 下有 10Hz、12Hz、不注视 三个文件")
        print("找到:", recs)
        return 1
    data = {k: load_rec(p)[2] for k, p in recs.items() if k in ("10Hz", "12Hz", "rest")}
    freqs = [float(x) for x in args.freqs.split(",") if x.strip()]
    chans = [int(c) - 1 for c in args.channels.split(",") if c.strip()]
    windows = [float(x) for x in args.windows.split(",") if x.strip()]
    harms = [int(x) for x in args.harm.split(",") if x.strip()]
    bps = []
    for item in args.bp.split(";"):
        lo, _, hi = item.partition(",")
        try:
            bps.append((float(lo), float(hi)))
        except ValueError:
            pass

    print("文件: ", {k: os.path.basename(v) for k, v in recs.items() if k in data})
    print("候选频率:", freqs, " 通道:", chans)
    print("%-22s %7s %7s %7s %7s %7s | %5s %5s" % (
        "bp/w/h/car", "r10@10", "r12@12", "m10", "m12", "FPmax", "acc10", "acc12"))
    rows = []
    for bp in bps:
        for win in windows:
            for harm in harms:
                for car in (False, True):
                    res = {k: cca_seq(data[k], chans, freqs, bp, win, harm, car)
                           for k in ("10Hz", "12Hz", "rest")}
                    r10 = res["10Hz"][10.0].mean()
                    r12 = res["12Hz"][12.0].mean()
                    m10 = r10 - max(res["10Hz"][f].mean() for f in freqs if f != 10.0)
                    m12 = r12 - max(res["12Hz"][f].mean() for f in freqs if f != 12.0)
                    fp = max(res["rest"][f].mean() for f in freqs)
                    a10 = argmax_acc(res["10Hz"], freqs, 10.0)
                    a12 = argmax_acc(res["12Hz"], freqs, 12.0)
                    tag = "%s/%.0fs/h%d/car%d" % (bp, win, harm, car)
                    print("%-22s %7.3f %7.3f %7.3f %7.3f %7.3f | %5.2f %5.2f" % (
                        tag, r10, r12, m10, m12, fp, a10, a12))
                    rows.append((m10 + m12, r10, r12, m10, m12, fp, a10, a12, tag))
    rows.sort(reverse=True)
    print("\n综合排序（m10+m12 从高到低，前5）:")
    for row in rows[:5]:
        print("  %-22s m10+m12=%.3f acc10=%.2f acc12=%.2f FPmax=%.3f" % (
            row[8], row[0], row[6], row[7], row[5]))
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
