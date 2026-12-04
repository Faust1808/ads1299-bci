#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SSVEP 视觉刺激工具：两个方块以不同频率闪烁（显示器刷新率帧同步）。

实时模式（pygame，逐帧与 vsync 对齐）：
    python ssvep_stim.py                       # 10Hz / 12Hz 两个方块
    python ssvep_stim.py --freq1 8.57 --freq2 15
    python ssvep_stim.py --fullscreen

视频模式（cv2 渲染 60fps MP4，用于快速测试/无 pygame 环境）：
    python ssvep_stim.py --video ssvep_test.mp4 --duration 12

按键：Q/Esc 退出，F 全屏切换，P 暂停，R 重置闪烁相位。
频率说明：闪烁周期按帧数取整（period = round(refresh/hz)），实际频率 =
refresh/period 会显示在屏幕上。要得到干净的 10/12Hz，请把显示器刷新率设为 60Hz。
"""

import argparse
import math
import sys
import time

import pygame


BG = (18, 20, 24)
ON = (255, 255, 255)
OFF = (62, 66, 72)
BORDER1 = (88, 166, 255)   # 目标1 边框色
BORDER2 = (255, 160, 64)   # 目标2 边框色

_FONT_CACHE = {}


def make_font(size):
    """取字体：优先 Consolas，失败退回 pygame 内置字体。"""
    if size in _FONT_CACHE:
        return _FONT_CACHE[size]
    font = None
    for name in ("consolas", "arial", "dejavusansmono"):
        try:
            font = pygame.font.SysFont(name, size)
            if font is not None:
                break
        except Exception:  # noqa: BLE001 - 某些环境字体枚举会炸
            font = None
    if font is None:
        font = pygame.font.Font(None, size)
    _FONT_CACHE[size] = font
    return font


class Flicker:
    """周期=period 帧的亮灭闪烁，50% 左右占空比。"""

    def __init__(self, hz, refresh, cx, cy, size, label, border):
        self.period = max(2, int(round(refresh / hz)))
        self.hz_actual = refresh / self.period
        self.rect = (cx - size // 2, cy - size // 2, size, size)
        self.label = label
        self.border = border

    def on(self, frame):
        return (frame % self.period) < (self.period // 2)


def parse_args():
    p = argparse.ArgumentParser(description="SSVEP 双目标闪烁刺激")
    p.add_argument("--freq1", type=float, default=10.0, help="目标1 频率 Hz")
    p.add_argument("--freq2", type=float, default=12.0, help="目标2 频率 Hz")
    p.add_argument("--width", type=int, default=1280)
    p.add_argument("--height", type=int, default=720)
    p.add_argument("--size", type=int, default=0, help="方块边长（0=自适应）")
    p.add_argument("--fullscreen", action="store_true")
    p.add_argument("--video", type=str, default="", help="输出 MP4 视频路径（视频模式）")
    p.add_argument("--duration", type=float, default=12.0, help="视频时长（秒）")
    p.add_argument("--video-fps", type=int, default=60, help="视频帧率")
    return p.parse_args()


def make_flickers(freq1, freq2, refresh, w, h, size):
    if size <= 0:
        size = int(min(w, h) * 0.33)
    cx1, cx2 = int(w * 1 / 6), int(w * 5 / 6)
    cy = int(h * 0.46)
    return [
        Flicker(freq1, refresh, cx1, cy, size, "%.2f Hz" % (refresh / max(2, round(refresh / freq1))), BORDER1),
        Flicker(freq2, refresh, cx2, cy, size, "%.2f Hz" % (refresh / max(2, round(refresh / freq2))), BORDER2),
    ]


def draw_scene(surf, flickers, frame, w, h, paused, warn=""):
    surf.fill(BG)
    for fl in flickers:
        color = ON if fl.on(frame) else OFF
        x, y, s, s2 = fl.rect
        pygame.draw.rect(surf, color, (x, y, s, s2))
        pygame.draw.rect(surf, fl.border, (x, y, s, s2), 4)
        font = make_font(26)
        img = font.render(fl.label, True, fl.border)
        surf.blit(img, (x + s // 2 - img.get_width() // 2, y + s2 + 10))
    font = make_font(20)
    tip = font.render("Q/Esc quit   F fullscreen   P pause   R reset" + ("   [PAUSED]" if paused else ""),
                      True, (90, 100, 110))
    surf.blit(tip, ((w - tip.get_width()) // 2, h - 36))
    if warn:
        wf = make_font(22)
        img = wf.render(warn, True, (255, 160, 100))
        surf.blit(img, ((w - img.get_width()) // 2, 10))


def measure_refresh(screen, n=30):
    """实测刷新率：数 n 次 vsync flip 的耗时（vsync 生效时约 n/60 秒）。"""
    for _ in range(5):           # 预热
        pygame.display.flip()
    t0 = time.perf_counter()
    for _ in range(n):
        pygame.display.flip()
    dt = time.perf_counter() - t0
    return n / dt if dt > 0 else 60.0


def create_screen(width, height, fullscreen):
    """创建窗口/全屏：优先 vsync，失败自动降级，绝不崩。返回 (screen, 实际全屏?)。"""
    flags = pygame.DOUBLEBUF
    mode = (width, height)
    if fullscreen:
        flags |= pygame.FULLSCREEN
        if hasattr(pygame, "SCALED"):
            flags |= pygame.SCALED
        try:
            ds = pygame.display.get_desktop_sizes()
            if ds:
                mode = tuple(ds[0])
        except Exception:  # noqa: BLE001
            pass
    last_err = None
    for fl, vsync in ((flags, True), (flags, False),
                      (pygame.DOUBLEBUF, True), (pygame.DOUBLEBUF, False)):
        try:
            scr = pygame.display.set_mode(mode, fl, vsync=1) if vsync \
                else pygame.display.set_mode(mode, fl)
            return scr, bool(fl & pygame.FULLSCREEN)
        except (TypeError, pygame.error) as e:  # noqa: BLE001
            last_err = e
    raise RuntimeError("pygame 无法创建显示模式: %s" % last_err)


def run_live(args):
    pygame.init()
    try:
        screen, is_full = create_screen(args.width, args.height, args.fullscreen)
    except RuntimeError as e:
        print(e)
        return 1
    pygame.display.set_caption("SSVEP Stimulator")
    refresh = measure_refresh(screen)
    if refresh > 200:
        print("警告: vsync 未生效（实测 %.0fHz），改用 60Hz 软件定时；请在本机显示器上运行以获得帧同步" % refresh)
        refresh = 60.0
    w, h = screen.get_size()
    flickers = make_flickers(args.freq1, args.freq2, refresh, w, h, args.size)
    warn = "全屏切换失败，已回退窗口模式" if (args.fullscreen and not is_full) else ""

    print("显示器刷新率: %.0f Hz" % refresh)
    for fl in flickers:
        print("目标 %s: 每周期 %d 帧 -> 实际 %.3f Hz" % (fl.label, fl.period, fl.hz_actual))
    print("提示: 最干净的频率需要 60Hz 显示器（10Hz=6帧, 12Hz=5帧, 8.57Hz=7帧, 15Hz=4帧）")

    clock = pygame.time.Clock()
    frame = 0
    paused = False
    fullscreen = args.fullscreen
    running = True
    while running:
        for ev in pygame.event.get():
            if ev.type == pygame.QUIT:
                running = False
            elif ev.type == pygame.KEYDOWN:
                if ev.key in (pygame.K_q, pygame.K_ESCAPE):
                    running = False
                elif ev.key == pygame.K_p:
                    paused = not paused
                elif ev.key == pygame.K_r:
                    frame = 0
                elif ev.key == pygame.K_f:
                    fullscreen = not fullscreen
                    try:
                        screen, is_full = create_screen(args.width, args.height, fullscreen)
                    except RuntimeError as e:
                        print(e)
                        warn = "全屏切换失败：" + str(e)
                        continue
                    fullscreen = is_full
                    warn = "" if is_full else "全屏切换失败，已回退窗口模式"
                    w, h = screen.get_size()
                    refresh = measure_refresh(screen)
                    flickers = make_flickers(args.freq1, args.freq2, refresh, w, h, args.size)
        if not paused:
            draw_scene(screen, flickers, frame, w, h, paused, warn)
            pygame.display.flip()
            frame += 1
            clock.tick(refresh)
        else:
            draw_scene(screen, flickers, frame, w, h, paused, warn)
            pygame.display.flip()
            clock.tick(30)
    pygame.quit()


def run_video(args):
    import cv2
    import numpy as np

    w, h = args.width, args.height
    fps = args.video_fps
    refresh = float(fps)
    size = args.size or int(min(w, h) * 0.33)
    flickers = make_flickers(args.freq1, args.freq2, refresh, w, h, size)
    print("视频: %s  %.0f fps  %.1fs" % (args.video, fps, args.duration))
    for fl in flickers:
        print("目标 %s: 每周期 %d 帧 -> 实际 %.3f Hz" % (fl.label, fl.period, fl.hz_actual))

    writer = cv2.VideoWriter(args.video, cv2.VideoWriter_fourcc(*"mp4v"), fps, (w, h))
    total = int(round(fps * args.duration))
    for frame in range(total):
        img = np.full((h, w, 3), BG, dtype=np.uint8)
        for fl in flickers:
            color = ON if fl.on(frame) else OFF
            x, y, s, s2 = fl.rect
            cv2.rectangle(img, (x, y), (x + s, y + s2), color, -1)
            cv2.rectangle(img, (x, y), (x + s, y + s2), fl.border, 4)
            cv2.putText(img, fl.label, (x, y + s2 + 26), cv2.FONT_HERSHEY_SIMPLEX,
                        0.9, fl.border, 2, cv2.LINE_AA)
        writer.write(img)
    writer.release()
    print("已生成 %s" % args.video)


def main():
    args = parse_args()
    if args.video:
        run_video(args)
    else:
        run_live(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
