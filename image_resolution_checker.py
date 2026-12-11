#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
图片分辨率检测工具
==================
选择文件夹 → 自动列出其中每张图片的分辨率（宽 × 高）、宽高比、格式、色彩模式、DPI、文件大小。
支持子文件夹递归、列头排序、单行预览、分辨率统计、导出 CSV。

运行环境：Python 3.8+（Windows / macOS / Linux）
依赖：Pillow 为可选增强；未安装时自动退化为纯标准库读取文件头，仍可正常读取常见格式。
"""

import os
import sys
import csv
import math
import re
import struct
import threading
import queue
import webbrowser
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from datetime import datetime

# ---------------------------------------------------------------- 可选依赖
try:
    from PIL import Image, ImageTk, ImageDraw
    Image.MAX_IMAGE_PIXELS = 300_000_000
    HAS_PIL = True
except Exception:
    HAS_PIL = False
    ImageTk = None

# ---------------------------------------------------------------- 资源路径（兼容 PyInstaller 单文件打包）
def resource_path(rel):
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, rel)


# ---------------------------------------------------------------- 常量
IMAGE_EXTS = {
    ".png", ".jpg", ".jpeg", ".jpe", ".jfif", ".bmp", ".dib", ".gif", ".webp",
    ".tif", ".tiff", ".ico", ".tga", ".ppm", ".pgm", ".pbm", ".jp2", ".j2k",
    ".heic", ".heif", ".avif", ".psd", ".dds", ".exr", ".hdr",
}

# ---------------------------------------------------------------- 预览模式
# 语义与「TGA 批量原色查看器」一致：
#   transparent 透明效果 → 保留原 alpha，让背景（棋盘格）透出来
#   original    RGB 原色 → alpha 强制 255，只铺 RGB，不看透明度
#   mix         50/50 混合 → alpha = (a + 256) / 2，压到 128~255
#   alpha       Alpha    → RGB 三通道都填 alpha 值（灰度轮廓）
MODE_LABEL = {"transparent": "透明效果", "original": "RGB 原色",
              "mix": "50/50 混合", "alpha": "Alpha"}
MIX_LUT = [(v + 256) // 2 for v in range(256)]


def apply_preview_mode(im, mode, inplace=False):
    """把 RGBA 图按预览模式变换，返回新的 RGBA 图。

    inplace=True 时允许直接改传入的图（调用方确认该图是独占的临时对象），
    可以省掉一次整图复制。
    """
    if mode == "alpha":
        a = im.getchannel("A")
        return Image.merge("RGBA", (a, a, a, Image.new("L", im.size, 255)))
    if inplace and im.mode == "RGBA":
        out = im
    else:
        out = im.copy() if im.mode == "RGBA" else im.convert("RGBA")
    if mode == "original":
        out.putalpha(255)          # 原色：忽略 alpha，把 RGB 直接铺满
    elif mode == "mix":
        out.putalpha(out.getchannel("A").point(MIX_LUT))
    # transparent：保留原 alpha，由调用方合成到棋盘格上
    return out


def fit_box(size, box, allow_upscale=False):
    """等比缩放到 box 内，默认不放大。"""
    w, h = size
    bw, bh = box
    k = min(bw / w, bh / h)
    if not allow_upscale:
        k = min(k, 1.0)
    return max(1, int(round(w * k))), max(1, int(round(h * k)))


def resize_preview(im, size, resample=None):
    """缩放 RGBA 图：RGB 与 Alpha 分开缩放再合并。

    Pillow 对带 alpha 的图做插值缩放时会先预乘、且不反预乘，
    导致全透明区域的 RGB 被清成黑色（表现为整块发黑）。分开缩放可避免。
    """
    if im.size == size:
        return im
    rs = Image.LANCZOS if resample is None else resample
    rgb = im.convert("RGB").resize(size, rs)
    a = im.getchannel("A").resize(size, rs)
    r, g, b = rgb.split()
    return Image.merge("RGBA", (r, g, b, a))

def checker_tile(cell, light, dark):
    """生成 2×2 格的棋盘格贴片（cell 像素一格）。"""
    tile = Image.new("RGB", (cell * 2, cell * 2), light)
    d = ImageDraw.Draw(tile)
    d.rectangle([cell, 0, cell * 2 - 1, cell - 1], fill=dark)
    d.rectangle([0, cell, cell - 1, cell * 2 - 1], fill=dark)
    return tile


def checker_board(size, cell, light, dark):
    """按尺寸平铺棋盘格底板。"""
    w, h = size
    tile = checker_tile(cell, light, dark)
    board = Image.new("RGB", size)
    row = Image.new("RGB", (w, cell * 2))
    for x in range(0, w, cell * 2):
        row.paste(tile, (x, 0))
    for y in range(0, h, cell * 2):
        board.paste(row, (0, y))
    return board


COLUMNS = [
    ("idx",   "序号",    56,  "e", "int"),
    ("name",  "文件名",  240, "w", "str"),
    ("w",     "宽度",    76,  "e", "int"),
    ("h",     "高度",    76,  "e", "int"),
    ("ratio", "宽高比",  90,  "center", "str"),
    ("mp",    "百万像素", 90, "e", "float"),
    ("fmt",   "格式",    76,  "center", "str"),
    ("mode",  "色彩模式", 84,  "center", "str"),
    ("dpi",   "DPI",     90,  "center", "str"),
    ("size",  "文件大小", 96, "e", "int"),
    ("mtime", "修改时间", 148, "center", "str"),
]


# ---------------------------------------------------------------- 纯标准库兜底：读文件头取尺寸
def _read_size_stdlib(path):
    """无 Pillow 时通过解析文件头拿到 (w, h)，失败返回 (None, None)。"""
    with open(path, "rb") as f:
        head = f.read(64)
        if len(head) < 16:
            return None, None

        # PNG
        if head[:8] == b"\x89PNG\r\n\x1a\n":
            f.seek(16)
            return struct.unpack(">II", f.read(8))

        # GIF
        if head[:6] in (b"GIF87a", b"GIF89a"):
            return struct.unpack("<HH", head[6:10])

        # BMP
        if head[:2] == b"BM":
            f.seek(18)
            w, h = struct.unpack("<ii", f.read(8))
            return abs(w), abs(h)

        # WEBP
        if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
            chunk = head[12:16]
            if chunk == b"VP8X":
                w = int.from_bytes(head[24:27], "little") + 1
                h = int.from_bytes(head[27:30], "little") + 1
                return w, h
            if chunk == b"VP8 ":
                f.seek(26)
                w = struct.unpack("<H", f.read(2))[0] & 0x3FFF
                h = struct.unpack("<H", f.read(2))[0] & 0x3FFF
                return w, h
            if chunk == b"VP8L":
                bits = int.from_bytes(head[21:25], "little")
                return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1

        # TIFF
        if head[:4] in (b"II*\x00", b"MM\x00*"):
            end = "<" if head[:2] == b"II" else ">"
            f.seek(4)
            offset = struct.unpack(end + "I", f.read(4))[0]
            f.seek(offset)
            count = struct.unpack(end + "H", f.read(2))[0]
            w = h = None
            for _ in range(count):
                entry = f.read(12)
                if len(entry) < 12:
                    break
                tag, typ = struct.unpack(end + "HH", entry[:4])
                if tag in (256, 257):
                    if typ == 3:
                        val = struct.unpack(end + "H", entry[8:10])[0]
                    elif typ == 4:
                        val = struct.unpack(end + "I", entry[8:12])[0]
                    else:
                        continue
                    if tag == 256:
                        w = val
                    else:
                        h = val
            return w, h

        # JPEG：扫描 SOFn 段
        if head[:2] == b"\xff\xd8":
            f.seek(2)
            while True:
                b = f.read(1)
                while b and b != b"\xff":
                    b = f.read(1)
                while b == b"\xff":
                    b = f.read(1)
                if not b:
                    return None, None
                marker = b[0]
                if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                    continue
                seg = f.read(2)
                if len(seg) < 2:
                    return None, None
                length = struct.unpack(">H", seg)[0]
                if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                    data = f.read(5)
                    h, w = struct.unpack(">HH", data[1:5])
                    return w, h
                f.seek(length - 2, 1)

    return None, None


# ---------------------------------------------------------------- 单张图片探测
def probe_image(path):
    """返回 dict：w, h, fmt, mode, dpi, frames, error"""
    info = {"w": None, "h": None, "fmt": "", "mode": "", "dpi": "", "frames": 1, "error": ""}
    ext = os.path.splitext(path)[1].lower().lstrip(".")
    info["fmt"] = "JPG" if ext in ("jpg", "jpeg", "jpe", "jfif") else ext.upper()

    if HAS_PIL:
        try:
            with Image.open(path) as im:
                info["w"], info["h"] = im.size
                info["fmt"] = (im.format or info["fmt"] or ext.upper()).upper()
                info["mode"] = im.mode or ""
                try:
                    info["frames"] = getattr(im, "n_frames", 1) or 1
                except Exception:
                    info["frames"] = 1
                dpi = im.info.get("dpi")
                if dpi:
                    try:
                        dx, dy = float(dpi[0]), float(dpi[1])
                        info["dpi"] = f"{round(dx)}" if abs(dx - dy) < 1 else f"{round(dx)}×{round(dy)}"
                    except Exception:
                        info["dpi"] = str(dpi)[:14]
                if not info["dpi"]:
                    info["dpi"] = "-"
            return info
        except Exception as e:
            info["error"] = f"{type(e).__name__}: {e}"
            return info

    try:
        w, h = _read_size_stdlib(path)
        info["w"], info["h"] = w, h
        info["mode"] = "-"
        info["dpi"] = "-"
        if not w or not h:
            info["error"] = "无法识别的图片格式"
    except Exception as e:
        info["error"] = f"{type(e).__name__}: {e}"
    return info


def ratio_str(w, h):
    if not w or not h:
        return ""
    try:
        g = math.gcd(int(w), int(h))
        a, b = int(w) // g, int(h) // g
        if a <= 40 and b <= 40:
            return f"{a}:{b}"
        return f"{w / h:.2f}:1"
    except Exception:
        return ""


def human_size(n):
    if n is None:
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} GB"


# ---------------------------------------------------------------- 独立预览窗口
class PreviewWindow:
    """双击列表行打开的独立查看器：滚轮缩放、左键拖动、模式切换、像素取色。"""

    ZOOM_MIN, ZOOM_MAX = 0.02, 40.0
    CHECKER = 12
    PAD = 0.15         # 预渲染边距：多画一圈，平移时直接挪坐标，不用重绘
    FINAL_DELAY = 160  # 缩放停手多久后补一张高清帧

    def __init__(self, master, app, row):
        self.app = app
        self.path = row["path"]
        self.name = row["name"]

        with Image.open(self.path) as im:
            im.seek(0)
            self.full = im.convert("RGBA")
        self.full_w, self.full_h = self.full.size

        self.scale = 1.0
        self.off_x = 0.0
        self.off_y = 0.0
        self._photo = None
        self._bg_photo = None
        self._drag = None
        self._pending = None
        self._cache = None          # 预渲染缓存 (rect, scale, mode)
        self._alpha_l = None        # RGB 原色模式缓存的 Alpha 单通道图
        self._board_cache = {}      # 棋盘格底板缓存（按尺寸）
        self._render_job = None     # 渲染节流句柄
        self._final_job = None      # 高清补帧句柄
        self._fast = False
        self.fullscreen = False

        self.win = tk.Toplevel(master)
        self.win.title(f"{self.name}   ({self.full_w} × {self.full_h})")
        self.win.configure(bg="#23262c")
        try:
            sw, sh = self.win.winfo_screenwidth(), self.win.winfo_screenheight()
            w, h = min(int(sw * 0.78), 1300), min(int(sh * 0.84), 940)
            self.win.geometry(f"{w}x{h}+{max((sw - w) // 2, 0)}+{max((sh - h) // 2 - 24, 0)}")
        except Exception:
            self.win.geometry("1120x820")
        self.win.minsize(460, 340)
        # 注意：这里不设 transient。设为从属窗口时 Windows 只给「关闭」按钮，
        # iconify() 也会被系统忽略，最小化按钮就失效了。

        # ---- 顶部工具条
        bar = tk.Frame(self.win, bg="#2f333b")
        bar.pack(fill="x")
        self.mode_var = tk.StringVar(value=app.mode_var.get())
        for mtext, mval in (("透明效果", "transparent"), ("RGB 原色", "original"),
                            ("50/50 混合", "mix"), ("Alpha", "alpha")):
            tk.Radiobutton(bar, text=mtext, value=mval, variable=self.mode_var,
                           command=self.on_mode, bg="#2f333b", fg="#e6e9ef",
                           selectcolor="#454c59", activebackground="#2f333b",
                           activeforeground="#ffffff", highlightthickness=0,
                           bd=0, font=ui_font(9)).pack(
                               side="left", padx=(10, 0), pady=6)
        tk.Frame(bar, bg="#454c59", width=1).pack(side="left", fill="y", padx=10, pady=6)
        for text, cmd in (("适应窗口", self.fit), ("1:1", self.zoom_100)):
            tk.Button(bar, text=text, command=cmd, bg="#3d434e", fg="#e6e9ef",
                      activebackground="#4a5160", activeforeground="#ffffff",
                      bd=0, padx=10, pady=3, cursor="hand2",
                      font=ui_font(9)).pack(side="left", padx=3, pady=6)

        # 右上角只保留「全屏」——最小化/关闭系统标题栏已有，重复没意义。
        # 全屏时标题栏会隐藏，此时才补出一个关闭按钮（见 toggle_fullscreen）。
        self.btn_full = tk.Button(bar, text="全屏", command=self.toggle_fullscreen,
                                  bg="#3d434e", fg="#e6e9ef", activebackground="#4a5160",
                                  activeforeground="#ffffff", bd=0, padx=10, pady=3,
                                  cursor="hand2", font=ui_font(9))
        self.btn_full.pack(side="right", padx=(3, 8), pady=6)
        self.btn_close = tk.Button(bar, text="✕", command=self.close, bg="#3d434e",
                                   fg="#e6e9ef", activebackground="#c0392b",
                                   activeforeground="#ffffff", bd=0, width=3, pady=3,
                                   cursor="hand2", font=ui_font(9))

        # ---- 画布
        self.canvas = tk.Canvas(self.win, bg="#1b1e23", highlightthickness=0, bd=0)
        self.bg_item = self.canvas.create_image(0, 0, anchor="nw")
        self.img_item = self.canvas.create_image(0, 0, anchor="nw")
        self.canvas.pack(fill="both", expand=True)

        # ---- 底部状态条
        self.status_var = tk.StringVar(value="")
        tk.Label(self.win, textvariable=self.status_var, bg="#2f333b", fg="#cfd5df",
                 anchor="w", padx=10, pady=5,
                 font=("Consolas", 9)).pack(fill="x", side="bottom")

        self.canvas.bind("<Configure>", self.on_configure)
        self.canvas.bind("<MouseWheel>", self.on_wheel)
        self.canvas.bind("<ButtonPress-1>", self.on_press)
        self.canvas.bind("<B1-Motion>", self.on_drag)
        self.canvas.bind("<ButtonRelease-1>", self.on_release)
        self.canvas.bind("<Motion>", self.on_motion)
        self.canvas.bind("<Double-Button-1>", lambda e: self.fit())
        self.win.bind("<Escape>", self.on_escape)
        self.win.bind("<F11>", lambda e: self.toggle_fullscreen())
        self.win.bind("<Control-Key-0>", lambda e: self.fit())
        self.win.bind("<Control-Key-1>", lambda e: self.zoom_100())
        self.win.bind("<plus>", lambda e: self.zoom_at(None, 1.25))
        self.win.bind("<minus>", lambda e: self.zoom_at(None, 0.8))
        self.win.focus_set()
        self.win.after(80, self.fit)

    # ---------- 窗口控制
    def toggle_fullscreen(self):
        self.fullscreen = not self.fullscreen
        self.win.attributes("-fullscreen", self.fullscreen)
        if self.fullscreen:
            self.btn_full.configure(text="还原")
            # 全屏时系统标题栏被隐藏，补一个关闭按钮（关在最右，还原在它左边）
            self.btn_close.pack(side="right", padx=(3, 8), pady=6)
            self.btn_full.pack(side="right", padx=3, pady=6)
        else:
            self.btn_full.configure(text="全屏")
            self.btn_close.pack_forget()
            self.btn_full.pack(side="right", padx=(3, 8), pady=6)
        self._cache = None
        self.win.after(80, self.fit)

    def on_escape(self, _e=None):
        if self.fullscreen:
            self.toggle_fullscreen()
        else:
            self.close()

    # ---------- 视图控制
    def fit(self):
        cw, ch = self.canvas.winfo_width(), self.canvas.winfo_height()
        if cw < 4 or ch < 4:
            cw, ch = 1000, 760
        s = min(cw / self.full_w, ch / self.full_h) * 0.97
        self.scale = max(min(s, self.ZOOM_MAX), self.ZOOM_MIN)
        self.off_x = (cw - self.full_w * self.scale) / 2
        self.off_y = (ch - self.full_h * self.scale) / 2
        self.render()
        self.update_status()

    def zoom_100(self):
        cw, ch = self.canvas.winfo_width(), self.canvas.winfo_height()
        self.scale = 1.0
        self.off_x = (cw - self.full_w) / 2
        self.off_y = (ch - self.full_h) / 2
        self.render()
        self.update_status()

    def zoom_at(self, point, factor):
        """以 point（画布坐标，None 表示中心）为锚点缩放。"""
        cw, ch = self.canvas.winfo_width(), self.canvas.winfo_height()
        mx, my = point if point else (cw / 2, ch / 2)
        ns = max(self.ZOOM_MIN, min(self.scale * factor, self.ZOOM_MAX))
        if abs(ns - self.scale) < 1e-9:
            return
        ix = (mx - self.off_x) / self.scale
        iy = (my - self.off_y) / self.scale
        self.off_x = mx - ix * ns
        self.off_y = my - iy * ns
        self.scale = ns
        self.request_render()          # 节流：连续滚轮只渲染最后一帧
        self.update_status()

    # ---------- 事件
    def on_configure(self, _e=None):
        if self._pending:
            self.win.after_cancel(self._pending)
        self._pending = self.win.after(40, self._refresh_all)

    def _refresh_all(self):
        self._pending = None
        self._draw_bg()
        self._cache = None
        self.render()
        self.update_status()

    def on_wheel(self, e):
        if e.delta == 0:
            return
        self.zoom_at((e.x, e.y), 1.2 if e.delta > 0 else 1 / 1.2)

    def on_press(self, e):
        self._drag = (e.x, e.y, self.off_x, self.off_y)
        self.canvas.configure(cursor="fleur")

    def on_drag(self, e):
        if not self._drag:
            return
        x0, y0, ox, oy = self._drag
        self.off_x = ox + (e.x - x0)
        self.off_y = oy + (e.y - y0)
        self.render()      # 命中预渲染缓存时只挪坐标，成本近似 0

    def on_release(self, _e=None):
        self._drag = None
        self.canvas.configure(cursor="")

    def on_mode(self):
        self.app.mode_var.set(self.mode_var.get())
        self.app.render_preview()
        self.render()
        self.update_status()

    def on_motion(self, e):
        if self._drag:
            return
        ix = int((e.x - self.off_x) / self.scale)
        iy = int((e.y - self.off_y) / self.scale)
        if 0 <= ix < self.full_w and 0 <= iy < self.full_h:
            r, g, b, a = self.full.getpixel((ix, iy))
            self.status_var.set(
                f"{self.name}   {self.full_w}×{self.full_h}   {self.scale * 100:.0f}%"
                f"   X {ix}  Y {iy}   R {r:3d} G {g:3d} B {b:3d} A {a:3d}"
                f"   #{r:02X}{g:02X}{b:02X}{a:02X}")
        else:
            self.update_status()

    def update_status(self):
        self.status_var.set(
            f"{self.name}   {self.full_w}×{self.full_h}   {self.scale * 100:.0f}%"
            f"   滚轮缩放 · 左键拖动 · 双击适应窗口 · Esc 关闭")

    def close(self):
        for job in (self._render_job, self._final_job, self._pending):
            if job is not None:
                try:
                    self.win.after_cancel(job)
                except Exception:
                    pass
        self._render_job = self._final_job = self._pending = None
        self.win.destroy()

    # ---------- 绘制
    def _board(self, size):
        """按尺寸取一块棋盘格（含缓存）。

        只作为合成底板/临时缓冲：调用方会把图 paste 上去覆盖整块，
        下次再 paste 时会整体重写，所以可以安全复用同一块。
        """
        b = self._board_cache.get(size)
        if b is None:
            b = checker_board(size, self.CHECKER, (74, 78, 86), (60, 64, 71))
            if len(self._board_cache) > 3:
                self._board_cache.pop(next(iter(self._board_cache)))
            self._board_cache[size] = b
        return b

    def _draw_bg(self):
        cw, ch = self.canvas.winfo_width(), self.canvas.winfo_height()
        if cw < 2 or ch < 2:
            return
        board = checker_board((cw, ch), self.CHECKER, (74, 78, 86), (60, 64, 71))
        self._bg_photo = ImageTk.PhotoImage(board)
        self.canvas.itemconfigure(self.bg_item, image=self._bg_photo)
        self.canvas.coords(self.bg_item, 0, 0)

    def request_render(self, delay=10, fast=True):
        """合并短时间内的重复渲染请求。

        fast=True 用低成本重采样先出一帧（滚轮连滚时保持跟手），
        停手 FINAL_DELAY 毫秒后再补一张 LANCZOS 高清帧。
        """
        if self._render_job is not None:
            self.win.after_cancel(self._render_job)
        self._fast = fast
        self._render_job = self.win.after(delay, self._flush_render)

    def _flush_render(self):
        self._render_job = None
        self.render(fast=self._fast)
        if self._fast and self._final_job is None:
            self._final_job = self.win.after(self.FINAL_DELAY, self._flush_final)

    def _flush_final(self):
        self._final_job = None
        if self._render_job is not None:      # 还在滚，等它停下再来
            self._final_job = self.win.after(self.FINAL_DELAY, self._flush_final)
            return
        self._cache = None
        self.render(fast=False)

    def _alpha_source(self):
        """RGB 原色模式用：原图 Alpha 的单通道副本（只占 RGBA 的 1/4 内存）。

        该模式完全不看原图 RGB，所以缓存 Alpha 的 L 图即可，缩放量也只有
        RGBA 的四分之一；超大图不缓存，避免内存翻倍。
        """
        if self._alpha_l is None:
            a = self.full.getchannel("A")
            if self.full_w * self.full_h <= 40_000_000:
                self._alpha_l = a
            return a
        return self._alpha_l

    def render(self, force=False, fast=False):
        cw, ch = self.canvas.winfo_width(), self.canvas.winfo_height()
        if cw < 2 or ch < 2:
            return
        s = self.scale
        mode = self.mode_var.get()

        # 可见区域（原图坐标）
        vx0 = int(max(0, math.floor(-self.off_x / s)))
        vy0 = int(max(0, math.floor(-self.off_y / s)))
        vx1 = int(min(self.full_w, math.ceil((cw - self.off_x) / s) + 1))
        vy1 = int(min(self.full_h, math.ceil((ch - self.off_y) / s) + 1))
        if vx1 <= vx0 or vy1 <= vy0:
            self.canvas.itemconfigure(self.img_item, image="")
            return

        # 命中预渲染缓存：平移时只挪坐标，不重新采样（拖动的顺滑关键）
        c = self._cache
        if (not force and c is not None and c["scale"] == s and c["mode"] == mode
                and vx0 >= c["rect"][0] and vy0 >= c["rect"][1]
                and vx1 <= c["rect"][2] and vy1 <= c["rect"][3]):
            self.canvas.coords(self.img_item,
                               self.off_x + c["rect"][0] * s,
                               self.off_y + c["rect"][1] * s)
            return

        # 高清帧多渲染一圈边距，给平移留余量；快帧不需要（视野反正要全换）
        pad_ratio = 0.0 if fast else self.PAD
        pad_x = int((vx1 - vx0) * pad_ratio)
        pad_y = int((vy1 - vy0) * pad_ratio)
        x0 = max(0, vx0 - pad_x)
        y0 = max(0, vy0 - pad_y)
        x1 = min(self.full_w, vx1 + pad_x)
        y1 = min(self.full_h, vy1 + pad_y)

        # 输出尺寸（屏幕像素）
        tw = max(1, int(round((x1 - x0) * s)))
        th = max(1, int(round((y1 - y0) * s)))

        if fast:
            rs = Image.BILINEAR if s >= 0.5 else Image.BOX
        else:
            # 缩小到一半以下用 BOX（面积采样），比 LANCZOS 快近一倍且画质无差
            rs = Image.BOX if s < 0.5 else Image.LANCZOS

        if mode == "alpha":
            # RGB 原色模式：只缩放 Alpha 单通道（原图 RGB 在此模式下无用），
            # 再展开成灰度 RGB。比缩放整幅 RGBA 轻得多。
            la = self._alpha_source().crop((x0, y0, x1, y1))
            if (tw, th) != la.size:
                la = la.resize((tw, th), rs)
            if la.mode != "L":
                la = la.convert("L")
            shown = la.convert("RGB")
        else:
            crop = self.full.crop((x0, y0, x1, y1))
            if (tw, th) != crop.size:
                # 必须 RGB/Alpha 分开缩放，否则 Pillow 的预乘会把透明区 RGB 清成黑色
                crop = resize_preview(crop, (tw, th), rs)
            if mode == "mix":
                crop.putalpha(crop.getchannel("A").point(MIX_LUT))
            if mode == "original":
                # 原色模式：丢掉 alpha，直接出 RGB
                shown = crop.convert("RGB")
            else:
                # 透明效果 / 50% 混合：在 Python 侧压到棋盘格上。
                # 关键：Tk 拿到带全透明像素的图时创建贴图会慢上千倍
                # （实测 1440×1126 从 7ms 涨到 3.9s），必须先合成成不透明图。
                board = self._board((tw, th))
                board.paste(crop, (0, 0), crop)
                shown = board

        # 尺寸没变就复用同一个 PhotoImage，避免反复分配百万像素级缓冲区
        if self._photo is not None and self._photo.width() == tw and self._photo.height() == th:
            try:
                self._photo.paste(shown)
            except Exception:      # 模式变了（RGBA↔RGB）就重建
                self._photo = ImageTk.PhotoImage(shown)
        else:
            self._photo = ImageTk.PhotoImage(shown)
        self.canvas.itemconfigure(self.img_item, image=self._photo)
        self.canvas.coords(self.img_item, self.off_x + x0 * s, self.off_y + y0 * s)
        # 快帧也要更新缓存，否则坐标会和实际画面不一致
        self._cache = {"rect": (x0, y0, x1, y1), "scale": s, "mode": mode, "fast": fast}


# ---------------------------------------------------------------- 单图分辨率修改窗口
class ResizeWindow:
    """单图分辨率修改（UI 参照 qiuwowo.com/tools/image-resizer）。

    选择一张图 → 设定目标宽/高（可锁等比、可点快捷比例）→ 选导出格式与质量 → 另存导出。
    原图永不被覆盖。
    """

    QUICK = (0.25, 0.50, 0.75, 1.50, 2.00)
    PREVIEW_BOX = (320, 150)

    def __init__(self, master, path=None):
        self.master = master
        self.src = None
        self.src_w = self.src_h = 0
        self.src_bytes = 0
        self.src_path = ""
        self.lock_ratio = True
        self._updating = False
        self._est_job = None
        self._prev_photo = None

        self.win = tk.Toplevel(master)
        self.win.title("图片分辨率修改")
        self.win.configure(bg="#f4f6f9")
        self.win.geometry("560x660")
        self.win.minsize(520, 600)

        # ---- 图片选择区
        top = ttk.Frame(self.win, padding=(14, 12, 14, 6))
        top.pack(fill="x")
        ttk.Button(top, text="选择图片…", command=self.choose_image).pack(side="left")
        self.info_var = tk.StringVar(value="未选择图片")
        ttk.Label(top, textvariable=self.info_var, foreground="#5a6472").pack(side="left", padx=10)

        # ---- 缩略预览
        self.prev_canvas = tk.Canvas(self.win, height=self.PREVIEW_BOX[1], bg="#eef1f5",
                                     highlightthickness=1, highlightbackground="#d5dbe3")
        self.prev_canvas.pack(fill="x", padx=14, pady=(4, 0))

        # ---- 尺寸调整设置
        f1 = ttk.LabelFrame(self.win, text="尺寸调整设置", padding=(12, 8))
        f1.pack(fill="x", padx=14, pady=(10, 6))
        row = ttk.Frame(f1)
        row.pack(fill="x", pady=4)
        ttk.Label(row, text="宽度 (px):", width=10).pack(side="left")
        self.w_var = tk.StringVar(value="0")
        ttk.Entry(row, textvariable=self.w_var, width=10).pack(side="left", padx=(0, 12))
        self.lock_btn = ttk.Button(row, text="🔗 等比锁定", command=self.toggle_lock, width=12)
        self.lock_btn.pack(side="left", padx=8)
        ttk.Label(row, text="高度 (px):").pack(side="left")
        self.h_var = tk.StringVar(value="0")
        ttk.Entry(row, textvariable=self.h_var, width=10).pack(side="left", padx=(4, 0))

        qrow = ttk.Frame(f1)
        qrow.pack(fill="x", pady=(8, 2))
        ttk.Label(qrow, text="快捷缩放比例:").pack(side="left")
        for p in self.QUICK:
            ttk.Button(qrow, text=f"{int(p * 100)}%", width=6,
                       command=lambda p=p: self.apply_quick(p)).pack(side="left", padx=3)

        # ---- 导出设置
        f2 = ttk.LabelFrame(self.win, text="导出设置", padding=(12, 8))
        f2.pack(fill="x", padx=14, pady=6)
        self.fmt_var = tk.StringVar(value="JPG")
        rrow = ttk.Frame(f2)
        rrow.pack(fill="x")
        for fmt in ("JPG", "PNG", "WebP"):
            ttk.Radiobutton(rrow, text=fmt, value=fmt, variable=self.fmt_var,
                            command=self.on_fmt_changed).pack(side="left", padx=8)
        ttk.Label(f2, text="注：JPG 格式不支持透明背景，透明部分将被填充为白色。",
                  foreground="#8a94a6").pack(anchor="w", pady=(4, 0))

        qrow2 = ttk.Frame(f2)
        qrow2.pack(fill="x", pady=(6, 0))
        ttk.Label(qrow2, text="质量控制:").pack(side="left")
        self.quality_var = tk.IntVar(value=80)
        self.quality_scale = ttk.Scale(qrow2, from_=10, to=100, variable=self.quality_var,
                                       command=lambda _v: self.on_quality())
        self.quality_scale.pack(side="left", fill="x", expand=True, padx=8)
        self.quality_label = ttk.Label(qrow2, text="80%", width=6)
        self.quality_label.pack(side="left")

        # ---- 处理后预计信息
        f3 = ttk.LabelFrame(self.win, text="处理后预计信息", padding=(12, 8))
        f3.pack(fill="x", padx=14, pady=6)
        self.result_var = tk.StringVar(value="—")
        ttk.Label(f3, textvariable=self.result_var, font=("Consolas", 10)).pack(anchor="w")

        self.export_btn = ttk.Button(self.win, text="导出处理后的图片",
                                     command=self.export_image, state="disabled")
        self.export_btn.pack(fill="x", padx=14, pady=(10, 14), ipady=6)

        self.w_var.trace_add("write", lambda *_: self.on_size_changed("w"))
        self.h_var.trace_add("write", lambda *_: self.on_size_changed("h"))
        self.fmt_var.trace_add("write", lambda *_: self.schedule_estimate())
        self.quality_var.trace_add("write", lambda *_: self.schedule_estimate())

        if path:
            self.load_image(path)

    # ---------- 图片载入
    def choose_image(self):
        init = os.path.dirname(self.src_path) if self.src_path else os.path.expanduser("~")
        path = filedialog.askopenfilename(
            title="选择图片", initialdir=init,
            filetypes=[("图片文件", " ".join("*" + e for e in sorted(IMAGE_EXTS))),
                       ("所有文件", "*.*")])
        if path:
            self.load_image(path)

    def load_image(self, path):
        if not HAS_PIL:
            messagebox.showwarning("缺少 Pillow", "缩放功能需要 Pillow，请先安装。", parent=self.win)
            return
        try:
            with Image.open(path) as im:
                im.seek(0)
                self.src = im.convert("RGBA")
            self.src_path = path
            self.src_w, self.src_h = self.src.size
            self.src_bytes = os.path.getsize(path)
            self._updating = True
            self.w_var.set(str(self.src_w))
            self.h_var.set(str(self.src_h))
            self._updating = False
            self.info_var.set(
                f"{os.path.basename(path)}    原尺寸 {self.src_w} × {self.src_h} px"
                f"    原大小 {human_size(self.src_bytes)}")
            self.export_btn.configure(state="normal")
            self.schedule_estimate()
        except Exception as e:
            messagebox.showerror("无法读取图片", f"{type(e).__name__}: {e}", parent=self.win)

    # ---------- 尺寸联动
    def toggle_lock(self):
        self.lock_ratio = not self.lock_ratio
        self.lock_btn.configure(text="🔗 等比锁定" if self.lock_ratio else "🔓 自由拉伸")
        if self.lock_ratio and self.src is not None:
            w = self._parse(self.w_var.get()) or self.src_w
            self._updating = True
            self.h_var.set(str(max(1, round(w * self.src_h / self.src_w))))
            self._updating = False
            self.schedule_estimate()

    @staticmethod
    def _parse(v):
        try:
            n = int(str(v).strip())
            return n if n > 0 else None
        except ValueError:
            return None

    def on_size_changed(self, which):
        if self._updating or self.src is None:
            return
        w = self._parse(self.w_var.get())
        h = self._parse(self.h_var.get())
        if w is None or h is None:
            return
        if self.lock_ratio:
            self._updating = True
            if which == "w":
                self.h_var.set(str(max(1, round(w * self.src_h / self.src_w))))
            else:
                self.w_var.set(str(max(1, round(h * self.src_w / self.src_h))))
            self._updating = False
        self.schedule_estimate()

    def apply_quick(self, p):
        if self.src is None:
            return
        self._updating = True
        self.w_var.set(str(max(1, round(self.src_w * p))))
        self.h_var.set(str(max(1, round(self.src_h * p))))
        self._updating = False
        self.schedule_estimate()

    # ---------- 格式 / 质量
    def on_fmt_changed(self):
        is_lossy = self.fmt_var.get() in ("JPG", "WebP")
        self.quality_scale.configure(state="normal" if is_lossy else "disabled")
        self.schedule_estimate()

    def on_quality(self):
        self.quality_label.configure(text=f"{int(self.quality_var.get())}%")
        self.schedule_estimate()

    # ---------- 估算与缩略
    def schedule_estimate(self):
        if self._est_job is not None:
            self.win.after_cancel(self._est_job)
        self._est_job = self.win.after(180, self.refresh_estimate)

    def _target_size(self):
        w = self._parse(self.w_var.get()) or self.src_w
        h = self._parse(self.h_var.get()) or self.src_h
        return max(1, w), max(1, h)

    def _render_target(self, tw, th):
        return resize_preview(self.src, (tw, th), Image.LANCZOS)

    def _encode(self, target):
        """按当前格式/质量编码到 BytesIO，返回字节数。"""
        import io
        buf = io.BytesIO()
        fmt = self.fmt_var.get()
        q = int(self.quality_var.get())
        if fmt == "JPG":
            bg = Image.new("RGB", target.size, (255, 255, 255))
            bg.paste(target, (0, 0), target)
            bg.save(buf, format="JPEG", quality=q, optimize=True)
        elif fmt == "PNG":
            target.save(buf, format="PNG", optimize=True)
        else:
            target.save(buf, format="WebP", quality=q, method=6)
        return buf.tell()

    def refresh_estimate(self):
        if self.src is None:
            return
        tw, th = self._target_size()
        target = self._render_target(tw, th)
        try:
            nbytes = self._encode(target)
        except Exception as e:
            self.result_var.set(f"估算失败：{type(e).__name__}")
            return
        ratio = (tw * 100.0 / self.src_w) if self.src_w else 0
        self.result_var.set(
            f"{tw} × {th} px    缩放比 {ratio:.0f}%    约 {human_size(nbytes)}")
        try:
            box = fit_box(target.size, self.PREVIEW_BOX)
            thumb = resize_preview(target, box)
            self._prev_photo = ImageTk.PhotoImage(thumb)
            cw, ch = self.PREVIEW_BOX
            self.prev_canvas.delete("all")
            self.prev_canvas.create_image(cw // 2, ch // 2, image=self._prev_photo)
        except Exception:
            pass

    # ---------- 导出
    def export_image(self):
        if self.src is None:
            return
        tw, th = self._target_size()
        target = self._render_target(tw, th)
        stem = os.path.splitext(os.path.basename(self.src_path))[0]
        ext = {"JPG": ".jpg", "PNG": ".png", "WebP": ".webp"}[self.fmt_var.get()]
        default = f"{stem}_{tw}x{th}{ext}"
        path = filedialog.asksaveasfilename(
            title="导出处理后的图片", initialdir=os.path.dirname(self.src_path),
            initialfile=default, defaultextension=ext,
            filetypes=[(self.fmt_var.get(), "*" + ext), ("所有文件", "*.*")])
        if not path:
            return
        try:
            fmt = self.fmt_var.get()
            q = int(self.quality_var.get())
            if fmt == "JPG":
                out = Image.new("RGB", target.size, (255, 255, 255))
                out.paste(target, (0, 0), target)
                out.save(path, format="JPEG", quality=q, optimize=True)
            elif fmt == "PNG":
                target.save(path, format="PNG", optimize=True)
            else:
                target.save(path, format="WebP", quality=q, method=6)
            self.win.title(f"图片分辨率修改 - 已导出 {os.path.basename(path)}")
            messagebox.showinfo("导出完成", f"已保存：\n{path}", parent=self.win)
        except Exception as e:
            messagebox.showerror("导出失败", f"{type(e).__name__}: {e}", parent=self.win)


# ---------------------------------------------------------------- 版本信息
APP_NAME = "图片分辨率检测修改工具"
APP_VERSION = "v.2.0.1"
APP_AUTHOR = "zohyrr（烟花易冷）"
GITHUB_URL = "https://github.com/zohyrr"
WINDOW_TITLE = f"{APP_NAME}{APP_VERSION}"

# ---------------------------------------------------------------- 字体
# 直接用系统字体，不随包携带字库（体积优先）。
UI_FAMILY = "Microsoft YaHei UI"
UI_FAMILY_BOLD = None   # 为 None 时靠 weight="bold" 合成粗体


def ui_font(size, bold=False):
    """统一的界面字体元组。"""
    if bold and UI_FAMILY_BOLD:
        return (UI_FAMILY_BOLD, size)
    return (UI_FAMILY, size, "bold") if bold else (UI_FAMILY, size)


# ---------------------------------------------------------------- 关于窗口
class AboutWindow:
    """关于页：软件图标 + 版本作者 + 操作方式说明。"""

    TIPS = (
        "选择文件夹或添加文件，列出分辨率、格式、色彩模式与体积。",
        "点列头排序；双击行预览，可滚轮缩放、拖动平移、取色。",
        "右键：默认程序打开、打开所在文件夹、复制分辨率/名称、调整分辨率。",
        "「调整分辨率」设宽高或快捷比例，选格式与质量另存，不覆盖原图。",
        "「分辨率汇总」按尺寸分组统计；「导出 CSV」导出全部记录。",
    )
    TIP_WRAP = 424    # 说明文字的换行宽度（像素）

    def _open_homepage(self):
        """作者名当链接用：点一下打开 GitHub 主页。"""
        try:
            webbrowser.open(GITHUB_URL)
        except Exception:
            pass

    def __init__(self, master):
        self.win = tk.Toplevel(master)
        self.win.title("关于")
        self.win.configure(bg="#ffffff")
        self.win.resizable(False, False)
        try:
            self.win.transient(master)
        except Exception:
            pass

        self._icon = None
        body = tk.Frame(self.win, bg="#ffffff", padx=28, pady=20)
        body.pack(fill="both", expand=True)

        if HAS_PIL:
            p = resource_path("app_icon.png")
            if os.path.exists(p):
                self._icon = ImageTk.PhotoImage(
                    Image.open(p).convert("RGBA").resize((88, 88), Image.LANCZOS))
                tk.Label(body, image=self._icon, bg="#ffffff").pack(pady=(0, 10))

        tk.Label(body, text=APP_NAME, bg="#ffffff",
                 font=ui_font(14, True)).pack()
        meta = tk.Frame(body, bg="#ffffff")
        meta.pack(pady=(6, 0))
        tk.Label(meta, text=f"{APP_VERSION}    @2026    ", bg="#ffffff",
                 fg="#5a6472", font=ui_font(9)).pack(side="left")
        link = tk.Label(meta, text=APP_AUTHOR, bg="#ffffff", fg="#1a6ed8",
                        font=(UI_FAMILY, 9, "underline"), cursor="hand2")
        link.pack(side="left")
        link.bind("<Button-1>", lambda _e: self._open_homepage())
        link.bind("<Enter>", lambda _e: link.configure(fg="#0d4fa0"))
        link.bind("<Leave>", lambda _e: link.configure(fg="#1a6ed8"))

        tk.Frame(body, bg="#e3e7ed", height=1).pack(fill="x", pady=14)

        tk.Label(body, text="操作方式", bg="#ffffff", anchor="w",
                 font=ui_font(10, True)).pack(fill="x", pady=(0, 9))

        tipbox = tk.Frame(body, bg="#ffffff")
        tipbox.pack(fill="x")
        tipbox.columnconfigure(1, weight=1)
        for i, tip in enumerate(self.TIPS, 1):
            tk.Label(tipbox, text=f"{i}.", bg="#ffffff", fg="#9aa4b2", width=2,
                     anchor="ne", font=ui_font(9)).grid(
                row=i - 1, column=0, sticky="ne", padx=(0, 2), pady=(0, 8))
            tk.Label(tipbox, text=tip, bg="#ffffff", fg="#3b4452", anchor="w",
                     justify="left", wraplength=self.TIP_WRAP,
                     font=ui_font(9)).grid(
                row=i - 1, column=1, sticky="w", pady=(0, 8))

        ttk.Button(body, text="关闭", width=14, command=self.win.destroy).pack(pady=(16, 0))

        self.win.update_idletasks()
        w, h = self.win.winfo_width(), self.win.winfo_height()
        sw, sh = self.win.winfo_screenwidth(), self.win.winfo_screenheight()
        self.win.geometry(f"+{max((sw - w) // 2, 0)}+{max((sh - h) // 2 - 60, 0)}")
        self.win.lift()
        try:
            self.win.focus_set()
        except Exception:
            pass


# ---------------------------------------------------------------- 主界面
class App:
    def __init__(self, root):
        self.root = root
        self.rows = []            # 全部数据（含隐藏路径）
        self.view_rows = []       # 当前展示/排序后的数据
        self._res_filter = None   # 按分辨率筛选时记录 "宽×高"，None 表示显示全部
        self._summary_win = None  # 分辨率汇总窗口（避免重复打开）
        self.scanning = False
        self.cancel_flag = False
        self.q = queue.Queue()
        self.total_files = 0
        self.done_files = 0
        self.failed = 0
        self.folder = ""
        self._preview_img = None
        self._thumb = None        # 缩略后的 RGBA（模式切换只动这份）
        self._full = None         # 原尺寸 RGBA（取色用）
        self._full_size = (0, 0)
        self._board_cache = {}    # 棋盘格背景缓存
        self._canvas_box = None   # 图像在画布中的外接框
        self._previews = []       # 打开着的独立预览窗口
        self._about_win = None    # 关于窗口（避免重复打开）
        self._sort_col = None
        self._sort_desc = False
        self._build_ui()

    # ---------------- UI
    def _build_ui(self):
        self.root.title(WINDOW_TITLE)
        self.root.protocol("WM_DELETE_WINDOW", self.quit_app)
        self._set_app_icon()

    def _set_app_icon(self):
        """设置窗口图标：优先 iconphoto 多尺寸（高 DPI 下更清晰），ico 兜底。"""
        self._icon_photos = []
        png = resource_path("app_icon.png")
        if HAS_PIL and os.path.exists(png):
            try:
                src = Image.open(png).convert("RGBA")
                # 第一张作默认：48px 缩到任务栏 24px 是整数倍，边缘最干净
                for s in (48, 64, 32, 16):
                    ph = ImageTk.PhotoImage(src.resize((s, s), Image.LANCZOS))
                    self._icon_photos.append(ph)
                self.root.iconphoto(True, *self._icon_photos)
            except Exception:
                self._icon_photos = []
        if not self._icon_photos:
            try:
                ico = resource_path("app_icon.ico")
                if os.path.exists(ico):
                    self.root.iconbitmap(ico)
            except Exception:
                pass
        try:
            sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
            w, h = min(int(sw * 0.82), 1500), min(int(sh * 0.82), 960)
            self.root.geometry(f"{w}x{h}+{max((sw - w) // 2, 0)}+{max((sh - h) // 2 - 40, 0)}")
        except Exception:
            self.root.geometry("1240x780")
        self.root.minsize(900, 520)

        style = ttk.Style()
        try:
            if "vista" in style.theme_names():
                style.theme_use("vista")
            elif "clam" in style.theme_names():
                style.theme_use("clam")
        except Exception:
            pass
        base = ui_font(9)
        style.configure(".", font=base)
        style.configure("Treeview", rowheight=24, font=base)
        style.configure("Treeview.Heading", font=ui_font(9, True))
        style.configure("Title.TLabel", font=ui_font(12, True))
        style.configure("Stat.TLabel", font=ui_font(9))

        # ---- 顶部：文件夹选择区
        top = ttk.Frame(self.root, padding=(12, 10, 12, 6))
        top.pack(fill="x")

        ttk.Label(top, text="文件夹：").pack(side="left")
        self.path_var = tk.StringVar(value="（尚未选择）")
        self.path_entry = ttk.Entry(top, textvariable=self.path_var, state="readonly")
        self.path_entry.pack(side="left", fill="x", expand=True, padx=(0, 8))

        ttk.Button(top, text="选择文件夹…", command=self.choose_folder, width=14).pack(side="left", padx=3)
        ttk.Button(top, text="添加文件…", command=self.add_files, width=11).pack(side="left", padx=3)
        self.recursive_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(top, text="包含子文件夹", variable=self.recursive_var).pack(side="left", padx=6)
        self.recursive_var.trace_add("write", lambda *_: self._on_recursive_changed())
        self.rescan_btn = ttk.Button(top, text="重新扫描", command=self.rescan, width=10)
        self.rescan_btn.pack(side="left", padx=3)
        self.stop_btn = ttk.Button(top, text="停止", command=self.stop_scan, width=7, state="disabled")
        self.stop_btn.pack(side="left", padx=3)

        # ---- 第二行：工具条 + 进度
        bar = ttk.Frame(self.root, padding=(12, 0, 12, 8))
        bar.pack(fill="x")
        self.export_btn = ttk.Button(bar, text="导出 CSV", command=self.export_csv, width=11)
        self.export_btn.pack(side="left", padx=(0, 4))
        ttk.Button(bar, text="复制选中分辨率", command=self.copy_selected, width=16).pack(side="left", padx=4)
        ttk.Button(bar, text="分辨率汇总", command=self.show_summary, width=12).pack(side="left", padx=4)
        ttk.Button(bar, text="调整分辨率", command=self.open_resizer, width=12).pack(side="left", padx=4)
        # 只有在"按分辨率筛选"时才显示，点击恢复全部
        self.clear_filter_btn = ttk.Button(bar, text="显示全部", command=self.clear_res_filter, width=24)
        # 关于入口：放在进度条最右侧，不遮挡其他控件
        self._about_icon = None
        if HAS_PIL:
            p = resource_path("icon_sliders.png")
            if os.path.exists(p):
                self._about_icon = ImageTk.PhotoImage(
                    Image.open(p).resize((20, 20), Image.LANCZOS))
                self._about_btn = ttk.Label(bar, image=self._about_icon, cursor="hand2")
                self._about_btn.pack(side="right", padx=(10, 0))
                self._about_btn.bind("<Button-1>", lambda e: self.show_about())

        self.progress = ttk.Progressbar(bar, mode="determinate", length=240)
        self.progress.pack(side="right", padx=(8, 0))
        self.progress_var = tk.StringVar(value="等待选择文件夹")
        ttk.Label(bar, textvariable=self.progress_var, style="Stat.TLabel").pack(side="right", padx=6)

        # ---- 主体：左表格 + 右预览
        body = ttk.Frame(self.root, padding=(12, 0, 12, 8))
        body.pack(fill="both", expand=True)

        left = ttk.Frame(body)

        cols = [c[0] for c in COLUMNS]
        self.tree = ttk.Treeview(left, columns=cols, show="headings", selectmode="browse")
        for key, title, width, anchor, _kind in COLUMNS:
            self.tree.heading(key, text=title, command=lambda k=key: self.sort_by(k))
            self.tree.column(key, width=width, minwidth=44, anchor=anchor, stretch=(key == "name"))

        vsb = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
        hsb = ttk.Scrollbar(left, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        left.rowconfigure(0, weight=1)
        left.columnconfigure(0, weight=1)

        self.tree.tag_configure("odd", background="#f7f9fb")
        self.tree.tag_configure("error", foreground="#c0392b")
        self.tree.bind("<<TreeviewSelect>>", self.on_select)
        self.tree.bind("<Double-1>", self.open_preview)
        self.tree.bind("<Return>", self.open_preview)
        self.tree.bind("<Button-3>", self.popup_menu)

        # 右键菜单
        self.menu = tk.Menu(self.root, tearoff=0)
        self.menu.add_command(label="用默认程序打开", command=self.open_file)
        self.menu.add_command(label="打开所在文件夹", command=self.open_in_explorer)
        self.menu.add_separator()
        self.menu.add_command(label="复制分辨率", command=self.copy_selected)
        self.menu.add_command(label="复制名称", command=self.copy_name)
        self.menu.add_command(label="调整分辨率", command=self.open_resizer)

        # 右侧预览面板（先 pack 右侧，左侧表格再扩展填充剩余空间）
        right = ttk.Frame(body, width=344)
        right.pack(side="right", fill="y", padx=(10, 0))
        right.pack_propagate(False)
        left.pack(side="left", fill="both", expand=True)

        head = ttk.Frame(right)
        head.pack(fill="x", pady=(0, 4))
        ttk.Label(head, text="预览", style="Title.TLabel").pack(side="left")
        self.mode_text = tk.StringVar(value="透明效果")
        ttk.Label(head, textvariable=self.mode_text, style="Stat.TLabel",
                  foreground="#5a6472").pack(side="right")

        # 预览模式：对应「TGA 批量原色查看器」的四种查看方式
        mode_row = ttk.Frame(right)
        mode_row.pack(fill="x", pady=(0, 6))
        self.mode_var = tk.StringVar(value="transparent")
        for mtext, mval in (("透明", "transparent"), ("原色", "original"),
                            ("混合", "mix"), ("Alpha", "alpha")):
            ttk.Radiobutton(mode_row, text=mtext, value=mval, variable=self.mode_var,
                            command=self.render_preview, width=6).pack(side="left")

        self.PREVIEW_W, self.PREVIEW_H = 332, 232
        self.preview_canvas = tk.Canvas(right, width=self.PREVIEW_W, height=self.PREVIEW_H,
                                        bg="#eef1f5", highlightthickness=1, bd=0,
                                        highlightbackground="#d5dbe3")
        self.preview_canvas.pack()
        self._ph_text = self.preview_canvas.create_text(
            self.PREVIEW_W // 2, self.PREVIEW_H // 2, text="选中一行查看预览",
            fill="#8a94a6", font=base)
        self._img_item = None
        self.preview_canvas.bind("<Motion>", self.on_preview_motion)
        self.preview_canvas.bind("<Leave>", self.on_preview_leave)
        self.preview_canvas.bind("<Double-Button-1>", self.open_preview)

        ttk.Label(right, text="双击列表或预览图可放大查看（滚轮缩放 / 拖动平移）",
                  style="Stat.TLabel", foreground="#2f6fed",
                  wraplength=332, justify="left").pack(anchor="w", pady=(4, 0))
        ttk.Label(right, text="棋盘格处为透明区域",
                  style="Stat.TLabel", foreground="#8a94a6",
                  wraplength=332, justify="left").pack(anchor="w", pady=(0, 0))

        self.info_var = tk.StringVar(value="")
        ttk.Label(right, textvariable=self.info_var, style="Stat.TLabel",
                  justify="left", wraplength=332).pack(anchor="w", pady=(8, 2), fill="x")
        self.pixel_var = tk.StringVar(value="")
        ttk.Label(right, textvariable=self.pixel_var, style="Stat.TLabel",
                  foreground="#2f6fed", justify="left",
                  wraplength=332).pack(anchor="w", pady=(0, 6), fill="x")

        ttk.Separator(right, orient="horizontal").pack(fill="x", pady=4)
        ttk.Label(right, text="统计概览", style="Title.TLabel").pack(anchor="w", pady=(2, 4))
        self.stat_text = tk.Text(right, height=14, width=32, relief="flat", bg="#f7f9fb",
                                 font=base, wrap="word", state="disabled", padx=6, pady=6)
        self.stat_text.pack(fill="both", expand=True)

        # ---- 底部状态栏
        self.status_var = tk.StringVar(value="就绪。" if HAS_PIL else "就绪（未安装 Pillow，已启用内置解析，DPI/色彩模式不可用）。")
        status = ttk.Label(self.root, textvariable=self.status_var, anchor="w",
                           padding=(12, 4), relief="sunken")
        status.pack(fill="x", side="bottom")

    # ---------------- 文件夹选择与扫描
    def choose_folder(self):
        init = self.folder if self.folder and os.path.isdir(self.folder) else os.path.expanduser("~")
        d = filedialog.askdirectory(title="选择包含图片的文件夹", initialdir=init, mustexist=True)
        if not d:
            return
        d = os.path.normpath(d)
        self.folder = d
        self.path_var.set(d)
        self.start_scan()

    def add_files(self):
        """手动追加单个/多个图片（对应原查看器的「添加文件」）。"""
        init = self.folder if self.folder and os.path.isdir(self.folder) else os.path.expanduser("~")
        paths = filedialog.askopenfilenames(
            title="添加图片文件",
            initialdir=init,
            filetypes=[("图片文件", " ".join("*" + e for e in sorted(IMAGE_EXTS))),
                       ("所有文件", "*.*")],
        )
        if not paths:
            return
        exist = {r["path"].lower() for r in self.rows}
        added = []
        for p in paths:
            p = os.path.normpath(p)
            if p.lower() in exist or not os.path.isfile(p):
                continue
            root = self.folder if self.folder else os.path.dirname(p)
            row = self._make_row(len(self.rows) + 1, p, root)
            self.rows.append(row)
            added.append(row)
            exist.add(p.lower())
        if not added:
            self.status_var.set("所选文件都已存在于列表中。")
            return
        self._insert_rows(added)
        self.export_btn.configure(state="normal")
        self.refresh_stats()
        self.status_var.set(f"已添加 {len(added)} 个文件，当前列表共 {len(self.rows)} 个。")
        iid = added[0]["_iid"]
        self.tree.selection_set(iid)
        self.tree.focus(iid)
        self.tree.see(iid)

    def rescan(self):
        if self.folder:
            self.start_scan()
        else:
            self.choose_folder()

    def _on_recursive_changed(self):
        """勾选/取消「包含子文件夹」后立即按新范围重新扫描。"""
        if self.folder and not self.scanning:
            self.start_scan()

    def start_scan(self):
        if self.scanning:
            return
        if not self.folder:
            return
        self.scanning = True
        self.cancel_flag = False
        self._res_filter = None          # 重新扫描时清掉筛选
        self.clear_filter_btn.pack_forget()
        self.tree.delete(*self.tree.get_children())
        self.rows.clear()
        self.view_rows.clear()
        self.failed = 0
        self.done_files = 0
        self.total_files = 0
        self.progress.configure(value=0, maximum=100)
        self.progress_var.set("正在枚举文件…")
        self.status_var.set(f"正在扫描：{self.folder}")
        self.stop_btn.configure(state="normal")
        self.rescan_btn.configure(state="disabled")
        self.export_btn.configure(state="disabled")
        self.reset_preview()
        threading.Thread(target=self._scan_worker, args=(self.folder, self.recursive_var.get()),
                         daemon=True).start()
        self.root.after(60, self._poll_queue)

    def stop_scan(self):
        if self.scanning:
            self.cancel_flag = True
            self.status_var.set("正在停止…")

    def _scan_worker(self, folder, recursive):
        files = []
        try:
            if recursive:
                for dirpath, _dirnames, filenames in os.walk(folder):
                    for fn in filenames:
                        if os.path.splitext(fn)[1].lower() in IMAGE_EXTS:
                            files.append(os.path.join(dirpath, fn))
                    if self.cancel_flag:
                        break
            else:
                with os.scandir(folder) as it:
                    for e in it:
                        if e.is_file() and os.path.splitext(e.name)[1].lower() in IMAGE_EXTS:
                            files.append(e.path)
        except Exception as e:
            self.q.put(("error", f"无法读取文件夹：{e}"))
            return

        files.sort(key=lambda p: os.path.relpath(p, folder).lower())
        self.q.put(("total", len(files)))

        for i, p in enumerate(files, 1):
            if self.cancel_flag:
                break
            self.q.put(("item", self._make_row(i, p, folder)))

        self.q.put(("done", None))

    def _make_row(self, idx, path, root_dir):
        info = probe_image(path)
        try:
            st = os.stat(path)
            size = st.st_size
            mtime = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")
        except Exception:
            size, mtime = 0, ""
        w, h = info["w"], info["h"]
        return {
            "idx": idx,
            "name": os.path.basename(path),
            "rel": os.path.relpath(path, root_dir),
            "w": w or 0,
            "h": h or 0,
            "ratio": ratio_str(w, h) if not info["error"] else "",
            "mp": round(w * h / 1e6, 2) if (w and h) else 0,
            "fmt": info["fmt"],
            "mode": info["mode"] or "-",
            "dpi": info["dpi"] or "-",
            "size": size,
            "mtime": mtime,
            "frames": info["frames"],
            "error": info["error"],
            "path": path,
        }

    def _poll_queue(self):
        batch = []
        done = False
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "item":
                    batch.append(payload)
                elif kind == "total":
                    self.total_files = payload
                    self.progress.configure(maximum=max(payload, 1), value=0)
                    self.progress_var.set(f"0 / {payload}")
                elif kind == "error":
                    self.status_var.set(payload)
                elif kind == "done":
                    done = True
                    break
        except queue.Empty:
            pass

        if batch:
            for row in batch:
                self.rows.append(row)
                if row["error"]:
                    self.failed += 1
            self.done_files += len(batch)
            self._insert_rows(batch)
            self.progress.configure(value=self.done_files)
            self.progress_var.set(f"{self.done_files} / {self.total_files}")

        if done:
            self.finish_scan()
            return

        if self.scanning:
            self.root.after(60, self._poll_queue)

    def _display_values(self, row):
        size_txt = human_size(row["size"]) if row["size"] else "-"
        mp_txt = f"{row['mp']:.2f}" if row["mp"] else "-"
        w_txt = row["w"] if row["w"] else "—"
        h_txt = row["h"] if row["h"] else "—"
        if row["error"]:
            w_txt = h_txt = "读取失败"
            mp_txt = row["ratio"] = "-"
        return (
            row["idx"], row["name"], w_txt, h_txt, row["ratio"], mp_txt,
            row["fmt"], row["mode"], row["dpi"], size_txt, row["mtime"],
        )

    def _insert_rows(self, rows):
        for row in rows:
            tags = ["error"] if row["error"] else (["odd"] if len(self.view_rows) % 2 else [])
            iid = str(id(row))
            self.tree.insert("", "end", iid=iid, values=[str(v) for v in self._display_values(row)], tags=tags)
            row["_iid"] = iid
            self.view_rows.append(row)

    def finish_scan(self):
        self.scanning = False
        self.stop_btn.configure(state="disabled")
        self.rescan_btn.configure(state="normal")
        self.export_btn.configure(state="normal")
        if self.cancel_flag:
            self.status_var.set(f"已停止。已读取 {len(self.rows)} 张图片。")
        else:
            self.status_var.set(f"扫描完成：共 {len(self.rows)} 张图片"
                                + (f"，{self.failed} 张读取失败" if self.failed else ""))
        if not self.cancel_flag:
            try:
                self.progress.configure(value=int(float(self.progress.cget("maximum"))))
            except Exception:
                pass
        if self.rows:
            first = self.tree.get_children()
            if first:
                self.tree.selection_set(first[0])
                self.tree.focus(first[0])
                self.tree.see(first[0])
                self.tree.focus_set()      # 键盘焦点交给表格：回车即可放大预览
        self.refresh_stats()

    # ---------------- 排序
    def sort_by(self, col):
        if not self.view_rows:
            return
        if self._sort_col == col:
            self._sort_desc = not self._sort_desc
        else:
            self._sort_col, self._sort_desc = col, False
        self._apply_sort()

    def _apply_sort(self):
        """按当前排序列重排表格并更新表头箭头。"""
        if not self._sort_col:
            return
        col = self._sort_col
        kind = next((c[4] for c in COLUMNS if c[0] == col), "str")

        def key(row):
            v = row.get(col)
            if kind in ("int", "float"):
                return float(v or 0)
            # 文本列按自然顺序：2.jpg 排在 10.jpg 前面
            parts = re.split(r"(\d+)", str(v or "").lower())
            return [(0, int(t)) if t.isdigit() else (1, t) for t in parts]

        self.view_rows.sort(key=key, reverse=self._sort_desc)
        iids = [r["_iid"] for r in self.view_rows if r.get("_iid")]
        err_map = {r["_iid"]: bool(r.get("error")) for r in self.view_rows if r.get("_iid")}
        for i, iid in enumerate(iids):
            try:
                self.tree.move(iid, "", i)
                self.tree.item(iid, tags=["error"] if err_map.get(iid) else (["odd"] if i % 2 else []))
            except Exception:
                pass
        for key2, title, *_ in COLUMNS:
            arrow = ""
            if key2 == self._sort_col:
                arrow = " ▼" if self._sort_desc else " ▲"
            self.tree.heading(key2, text=title + arrow)

    # ---------------- 按分辨率筛选
    def filter_by_res(self, text):
        """双击汇总里的分辨率：只显示这种分辨率的图；同一项再双击则取消。"""
        if self._res_filter == text:
            self.clear_res_filter()
            return
        self._res_filter = text
        self._apply_res_filter()
        if self._summary_win is not None:
            try:
                self._summary_win.destroy()
            except Exception:
                pass
            self._summary_win = None

    def clear_res_filter(self):
        if self._res_filter is None:
            return
        self._res_filter = None
        self._apply_res_filter()

    def _apply_res_filter(self):
        if self._res_filter is None:
            rows = list(self.rows)
        else:
            rows = [r for r in self.rows
                    if not r["error"] and f"{r['w']}×{r['h']}" == self._res_filter]

        self.tree.delete(*self.tree.get_children())
        for r in self.rows:
            r["_iid"] = None
        self.view_rows.clear()
        self._insert_rows(rows)
        if self._sort_col:
            self._apply_sort()

        if self._res_filter is None:
            self.clear_filter_btn.pack_forget()
            self._restore_status()
        else:
            self.clear_filter_btn.configure(text=f"显示全部（{self._res_filter} {len(rows)} 张）")
            self.clear_filter_btn.pack(side="left", padx=4)
            self.status_var.set(f"已筛选：{self._res_filter}，共 {len(rows)} 张"
                                + ("" if rows else "（无匹配，点右侧按钮恢复）"))

        kids = self.tree.get_children()
        if kids:
            self.tree.selection_set(kids[0])
            self.tree.focus(kids[0])
            self.tree.see(kids[0])
            self.tree.focus_set()
        self.refresh_stats()

    def _restore_status(self):
        if not self.rows:
            self.status_var.set("等待选择文件夹")
            return
        self.status_var.set(f"扫描完成：共 {len(self.rows)} 张图片"
                            + (f"，{self.failed} 张读取失败" if self.failed else ""))

    def _row_by_iid(self, iid):
        for r in self.view_rows:
            if r.get("_iid") == iid:
                return r
        return {}

    # ---------------- 选中与预览
    def current_row(self):
        sel = self.tree.selection()
        if not sel:
            return None
        return self._row_by_iid(sel[0])

    def _show_placeholder(self, text):
        if self._img_item is not None:
            self.preview_canvas.delete(self._img_item)
            self._img_item = None
        self.preview_canvas.itemconfigure(self._ph_text, state="normal", text=text)

    def reset_preview(self):
        self._thumb = None
        self._full = None
        self._canvas_box = None
        self._preview_img = None
        self.info_var.set("")
        self.pixel_var.set("")
        self._show_placeholder("选中一行查看预览")

    def on_select(self, _event=None):
        row = self.current_row()
        if not row:
            self.reset_preview()
            return
        self.load_preview(row)

    def load_preview(self, row):
        self._thumb = None
        self._full = None
        self._canvas_box = None
        self._preview_img = None
        self.pixel_var.set("")

        lines = [f"文件：{row['name']}"]
        if row["error"]:
            lines.append(f"错误：{row['error'][:120]}")
            self.info_var.set("\n".join(lines))
            self._show_placeholder("无法预览")
            return

        lines.append(f"分辨率：{row['w']} × {row['h']}")
        lines.append(f"路径：{row['rel']}")
        if row.get("frames", 1) > 1:
            lines.append(f"帧数：{row['frames']}")

        if not HAS_PIL:
            lines.append("未安装 Pillow，无法生成预览")
            self.info_var.set("\n".join(lines))
            self._show_placeholder("未安装 Pillow")
            return

        try:
            with Image.open(row["path"]) as im:
                im.seek(0)
                has_alpha = (im.mode in ("RGBA", "LA", "PA")
                             or (im.mode == "P" and "transparency" in im.info)
                             or (im.mode == "RGB" and "transparency" in im.info))
                full = im.convert("RGBA")

            # alpha 直方图统计（C 层实现，大图也快）
            hist = full.getchannel("A").histogram()
            total = max(full.size[0] * full.size[1], 1)
            fully = hist[0]
            transparent = total - hist[255]
            lines.append(f"透明像素：{transparent:,}（{transparent * 100.0 / total:.1f}%）"
                         f"   全透明：{fully:,}")
            if not has_alpha:
                lines.append("无 Alpha 通道（全不透明）")
            self.info_var.set("\n".join(lines))

            thumb = resize_preview(full, fit_box(full.size, (self.PREVIEW_W, self.PREVIEW_H)))
            self._full = full
            self._full_size = full.size
            self._thumb = thumb
            self.render_preview()
        except Exception as e:
            lines.append(f"预览失败：{type(e).__name__}")
            self.info_var.set("\n".join(lines))
            self._show_placeholder("预览失败")

    # ---- 四种预览模式（对齐 TGA 批量原色查看器的实现）
    def _checkerboard(self, size, cell=12):
        key = (size[0], size[1], cell)
        board = self._board_cache.get(key)
        if board is not None:
            return board
        board = checker_board(size, cell, (255, 255, 255), (223, 228, 234))
        if len(self._board_cache) > 12:
            self._board_cache.pop(next(iter(self._board_cache)))
        self._board_cache[key] = board
        return board

    def render_preview(self):
        mode = self.mode_var.get()
        self.mode_text.set(MODE_LABEL.get(mode, ""))
        if self._thumb is None:
            return
        try:
            shown = apply_preview_mode(self._thumb, mode)
            board = self._checkerboard(shown.size).copy()
            board.paste(shown, (0, 0), shown)
            self._preview_img = ImageTk.PhotoImage(board)
            size = board.size
        except Exception as e:
            self._show_placeholder("渲染失败：" + type(e).__name__)
            return

        self.preview_canvas.itemconfigure(self._ph_text, state="hidden")
        w, h = size
        cx, cy = self.PREVIEW_W // 2, self.PREVIEW_H // 2
        if self._img_item is None:
            self._img_item = self.preview_canvas.create_image(cx, cy, image=self._preview_img)
        else:
            self.preview_canvas.itemconfigure(self._img_item, image=self._preview_img)
            self.preview_canvas.coords(self._img_item, cx, cy)
        self.preview_canvas.tag_raise(self._img_item)
        self._canvas_box = (cx - w // 2, cy - h // 2, w, h)

    def on_preview_motion(self, event):
        if self._full is None or self._canvas_box is None:
            return
        ox, oy, dw, dh = self._canvas_box
        if not (ox <= event.x < ox + dw and oy <= event.y < oy + dh):
            self.pixel_var.set("")
            return
        fw, fh = self._full_size
        x = min(int((event.x - ox) * fw / dw), fw - 1)
        y = min(int((event.y - oy) * fh / dh), fh - 1)
        try:
            r, g, b, a = self._full.getpixel((x, y))
        except Exception:
            return
        self.pixel_var.set(f"X {x}   Y {y}   RGBA {r}, {g}, {b}, {a}"
                           f"   #{r:02X}{g:02X}{b:02X}{a:02X}")

    def on_preview_leave(self, _event=None):
        self.pixel_var.set("")

    # ---------------- 右键操作
    def popup_menu(self, event):
        iid = self.tree.identify_row(event.y)
        if iid:
            self.tree.selection_set(iid)
            self.menu.tk_popup(event.x_root, event.y_root)

    def open_preview(self, event=None):
        """双击／回车：打开独立预览窗口（可缩放、拖动、取色）。"""
        if event is not None and getattr(event, "widget", None) is self.tree:
            iid = self.tree.identify_row(event.y)
            if not iid:
                return
        row = self.current_row()
        if not row:
            return
        if row["error"]:
            messagebox.showwarning("无法预览", f"{row['name']} 读取失败：{row['error']}", parent=self.root)
            return
        if not HAS_PIL:
            self.open_file()
            return
        try:
            win = PreviewWindow(self.root, self, row)
            win.win.lift()
            self._previews.append(win)
            win.win.bind("<Destroy>",
                         lambda e, w=win: self._forget_preview(e, w), add="+")
        except Exception as e:
            messagebox.showerror("无法预览", f"{type(e).__name__}: {e}", parent=self.root)

    def _forget_preview(self, event, win):
        if event.widget is win.win and win in self._previews:
            self._previews.remove(win)

    def quit_app(self):
        """退出前先关掉所有预览窗口（它们不是 root 的子控件会自动销毁）。"""
        for w in list(self._previews):
            try:
                w.close()
            except Exception:
                pass
        self._previews.clear()
        self.root.destroy()

    def open_file(self):
        row = self.current_row()
        if row and os.path.exists(row["path"]):
            try:
                os.startfile(row["path"]) if os.name == "nt" else None
            except Exception as e:
                messagebox.showerror("打开失败", str(e))

    def open_in_explorer(self):
        row = self.current_row()
        if not row:
            return
        try:
            import subprocess
            if os.name == "nt":
                # CREATE_NO_WINDOW：不弹 cmd 黑窗，直接唤起资源管理器
                subprocess.Popen(
                    ["explorer", f"/select,{row['path']}"],
                    creationflags=0x08000000,
                )
            else:
                subprocess.Popen(["open", "-R", row["path"]])
        except Exception as e:
            messagebox.showerror("打开失败", str(e))

    def copy_selected(self):
        row = self.current_row()
        if not row:
            return
        text = f"{row['name']}\t{row['w']}×{row['h']}" if not row["error"] else f"{row['name']}\t读取失败"
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.status_var.set(f"已复制：{text}")

    def copy_name(self):
        row = self.current_row()
        if not row:
            return
        text = row["name"]
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.status_var.set(f"已复制名称：{text}")

    # ---------------- 关于
    def show_about(self):
        if getattr(self, "_about_win", None) is not None:
            try:
                if self._about_win.win.winfo_exists():
                    self._about_win.win.lift()
                    self._about_win.win.focus_set()
                    return
            except Exception:
                pass
        self._about_win = AboutWindow(self.root)

    # ---------------- 单图缩放
    def open_resizer(self):
        row = self.current_row()
        path = row["path"] if row and not row.get("error") else None
        ResizeWindow(self.root, path)

    # ---------------- 统计
    def refresh_stats(self):
        rows = [r for r in self.rows]
        ok = [r for r in rows if not r["error"] and r["w"] and r["h"]]
        total_size = sum(r["size"] for r in rows)
        groups = {}
        for r in ok:
            key = f"{r['w']}×{r['h']}"
            groups[key] = groups.get(key, 0) + 1
        top = sorted(groups.items(), key=lambda kv: (-kv[1], kv[0]))[:8]

        big = max(ok, key=lambda r: r["w"] * r["h"]) if ok else None
        small = min(ok, key=lambda r: r["w"] * r["h"]) if ok else None
        lines = [
            f"图片总数：{len(rows)}",
            f"读取成功：{len(ok)}    失败：{len(rows) - len(ok)}",
            f"合计大小：{human_size(total_size)}",
        ]
        if big:
            lines.append(f"最大：{big['w']}×{big['h']}（{big['name'][:18]}）")
            lines.append(f"最小：{small['w']}×{small['h']}（{small['name'][:18]}）")
        if ok:
            avg = sum(r["mp"] for r in ok) / len(ok)
            lines.append(f"平均像素：{avg:.2f} MP")
        if top:
            lines.append("")
            lines.append("分辨率分布：")
            for k, v in top:
                lines.append(f"  {k}  ·  {v} 张")
        self.stat_text.configure(state="normal")
        self.stat_text.delete("1.0", "end")
        self.stat_text.insert("1.0", "\n".join(lines))
        self.stat_text.configure(state="disabled")

    def show_summary(self):
        if not self.rows:
            messagebox.showinfo("分辨率汇总", "请先选择文件夹并完成扫描。")
            return
        if self._summary_win is not None:
            try:
                self._summary_win.deiconify()
                self._summary_win.lift()
                self._summary_win.focus_force()
                return
            except Exception:
                self._summary_win = None
        ok = [r for r in self.rows if not r["error"] and r["w"] and r["h"]]
        groups = {}
        for r in ok:
            groups.setdefault(f"{r['w']}×{r['h']}", []).append(r)
        win = tk.Toplevel(self.root)
        self._summary_win = win
        win.title("分辨率汇总")
        win.geometry("480x560")
        win.transient(self.root)

        tip = tk.Label(win, text="双击某个分辨率，主列表只显示该尺寸的图片",
                       fg="#5b6470", anchor="w")
        tip.pack(fill="x", padx=12, pady=(10, 0))

        tv = ttk.Treeview(win, columns=("res", "num", "ratio"), show="headings",
                          selectmode="browse")
        for c, t, wd in (("res", "分辨率", 170), ("num", "数量", 90), ("ratio", "占比", 100)):
            tv.heading(c, text=t)
            tv.column(c, width=wd, anchor="center")
        total = len(ok) or 1
        for res, items in sorted(groups.items(), key=lambda kv: -len(kv[1])):
            tv.insert("", "end", values=(res, len(items), f"{len(items) / total * 100:.1f}%"))
        tv.pack(fill="both", expand=True, padx=10, pady=(6, 4))

        def on_pick(_e=None):
            iid = tv.focus()
            if not iid:
                return
            vals = tv.item(iid, "values")
            if vals:
                self.filter_by_res(vals[0])
        tv.bind("<Double-1>", on_pick)
        tv.bind("<Return>", on_pick)

        tk.Label(win, text="提示：筛选后工具条上会出现「显示全部」按钮",
                 fg="#8a929c", anchor="w").pack(fill="x", padx=12, pady=(0, 10))

        def on_close():
            self._summary_win = None
            win.destroy()
        win.protocol("WM_DELETE_WINDOW", on_close)

    # ---------------- 导出
    def export_csv(self):
        if not self.rows:
            messagebox.showinfo("导出 CSV", "没有可导出的数据。")
            return
        default = f"图片分辨率_{datetime.now():%Y%m%d_%H%M}.csv"
        path = filedialog.asksaveasfilename(
            title="保存 CSV", defaultextension=".csv", initialfile=default,
            initialdir=self.folder or os.path.expanduser("~"),
            filetypes=[("CSV 文件", "*.csv"), ("所有文件", "*.*")],
        )
        if not path:
            return
        try:
            with open(path, "w", newline="", encoding="utf-8-sig") as f:
                wr = csv.writer(f)
                wr.writerow(["序号", "文件名", "相对路径", "宽度", "高度", "宽高比",
                             "像素总数", "百万像素", "格式", "色彩模式", "DPI",
                             "文件大小(字节)", "修改时间", "状态"])
                for r in self.view_rows:
                    wr.writerow([
                        r["idx"], r["name"], r["rel"], r["w"] or "", r["h"] or "",
                        r["ratio"], (r["w"] * r["h"]) if r["w"] else "", r["mp"],
                        r["fmt"], r["mode"], r["dpi"], r["size"], r["mtime"],
                        "失败：" + r["error"] if r["error"] else "正常",
                    ])
            self.status_var.set(f"已导出：{path}")
            if messagebox.askyesno("导出完成", f"已保存 {len(self.view_rows)} 行记录。\n\n{path}\n\n是否打开所在文件夹？"):
                import subprocess
                if os.name == "nt":
                    subprocess.Popen(["explorer", f"/select,{path}"], creationflags=0x08000000)
                else:
                    subprocess.Popen(["open", "-R", path])
        except Exception as e:
            messagebox.showerror("导出失败", str(e))


def selftest():
    """打包自检：跑一遍图像读写与预览合成链路，结果写到临时目录。

    用 `程序名.exe --selftest` 触发，可确认打包后的 Pillow 编码器、预览合成
    是否齐全（无控制台窗口，所以结果落盘）。
    """
    import tempfile
    out = os.path.join(tempfile.gettempdir(), "imgres_selftest.txt")
    lines = []
    try:
        from PIL import Image as _Image, ImageDraw as _ImageDraw, __version__ as _pv
        lines.append(f"Pillow {_pv}")
        src = _Image.new("RGBA", (120, 90), (30, 120, 200, 160))
        _ImageDraw.Draw(src).rectangle([10, 10, 60, 60], fill=(250, 200, 40, 255))
        tmp = tempfile.mkdtemp()
        for fmt, ext in (("PNG", "png"), ("JPEG", "jpg"), ("WEBP", "webp")):
            p = os.path.join(tmp, "a." + ext)
            src.convert("RGB").save(p, fmt)
            with _Image.open(p) as im:
                shot = im.convert("RGBA")
            for mode in ("transparent", "original", "mix", "alpha"):
                shot = apply_preview_mode(shot, mode, inplace=(mode != "alpha"))
            board = checker_board((60, 45), 12, (255, 255, 255), (223, 228, 234))
            board.paste(resize_preview(src, (60, 45)), (0, 0))
            lines.append(f"{fmt} OK {board.size}")
        try:
            import webbrowser as _wb
            _wb.get()                       # 能取到浏览器控制器即可，不真的打开
            lines.append("webbrowser OK")
        except Exception as e:
            lines.append(f"webbrowser FAIL {type(e).__name__}")
        lines.append("RESULT: OK")
    except Exception as e:
        lines.append(f"RESULT: FAIL {type(e).__name__}: {e}")
    try:
        with open(out, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
    except Exception:
        pass


def main():
    if "--selftest" in sys.argv:
        selftest()
        return
    try:
        # Windows 高分屏清晰度（必须在建窗之前）
        from ctypes import windll
        windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    root = tk.Tk()
    app = App(root)
    # 支持命令行/拖拽传入文件夹：程序启动即自动扫描
    if len(sys.argv) > 1 and os.path.isdir(sys.argv[1]):
        app.folder = os.path.normpath(sys.argv[1])
        app.path_var.set(app.folder)
        root.after(200, app.start_scan)
    root.mainloop()


if __name__ == "__main__":
    main()

