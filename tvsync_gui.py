"""电视同步小窗 —— 中文图形操作界面：一个磨砂玻璃质感的小遥控器（由 tvsync.py 的 main() 调用）。

窗口里的按键和命令行快捷键走同一条路：都是往 tvsync.CMDS 里投递命令，由同步循环执行。

磨砂效果的做法：在 Windows 10 2004+ / Windows 11 上给遥控器窗口启用 WDA_EXCLUDEFROMCAPTURE，
使其对截屏 API 自动透明（用户仍 100% 可见、不闪烁、不点穿，电脑投屏时也不挡电视画面），
由后台守护线程以 1/8 降采样 + 24 阶 smoothstep + GDI HALFTONE 平滑上采样实时渲染毛玻璃底图；
背景静止时自动降频并跳过无变化帧（近零 CPU 占用），旧系统不支持时自动回落为静态磨砂。
"""
import argparse
import ctypes
import json
import math
import os
import queue
import struct
import subprocess
import sys
import threading
import time
import traceback
import zlib
from itertools import accumulate

import tv_connector
import tvsync
import tvsync_cast
import tvsync_display

try:
    import tkinter as tk
    from tkinter import filedialog, font, messagebox, simpledialog
    HAVE_TK, TK_ERR = True, None
except Exception as e:  # 装的是不带 tcl/tk 的 Python
    HAVE_TK, TK_ERR = False, e

GUI_JSON = os.path.join(tvsync.APP_DATA_DIR, 'gui.json')  # 记住上次把遥控器放在哪
MAX_LOG_LINES = 500

HELP = (
    '使用方法\n'
    '  1. 投播：选电脑硬盘里的本地视频推送给电视播放，并在电脑开同步小窗后台自动对齐跟播。\n'
    '     播放期间再点「投播」、Ctrl+O 或点「上集 / 下集」可无缝换片；支持断点续播与自动连播下集。\n'
    '  2. 电视镜像：把电视自带 App、桌面、直播或外接信号源全画面实时镜像到电脑小窗（需先开 USB 调试）。\n'
    '     开启「电视镜像」后底部的「电视键▾」解锁可用，可在电脑上直接按返回/主页/方向确认遥控电视。\n'
    '  3. 电脑投屏：将电脑桌面与系统声音同步送到电视（支持免驱「完全复制」和「VDD 扩展屏」），停止时自动恢复单屏。\n'
    '     右键或长按 0.4 秒「电脑投屏」可快捷切换复制/扩展与声音设置。\n'
    '  4. 播控与音量：上排为快退 10 秒 / 暂停继续 / 快进 10 秒；下排为静音图标 / 音量− / 真实音量刻度 / 音量+。\n'
    '     右键或长按 0.4 秒「暂停/继续」或「关机」可设分钟倒计时 / 本集播完暂停或关机（亮琥珀/玫瑰红点）。\n'
    '  5. 后台自动对齐：默认后台全自动锁步对齐电视与小窗；如遇特定电视固定硬件声画偏差，可在「设置」里微调保存。\n'
    '  6. 电视顶部弹幕：点「弹幕」输入文字，电视播自带 App 或投屏时会在顶部平滑滚动显示。\n'
    '  7. 「关机」要点两下：第一下只是预备（按钮变红，3 秒内再点一下才真的关），电视待机后请用实体遥控器开机。\n'
)
VIDEO_TYPES = [('视频文件', '.mp4 .mkv .ts .m2ts .mts .avi .mov .m4v .flv .wmv .mpg .mpeg .webm .3gp'),
               ('所有文件', '*')]
DEFAULT_ARGS = dict(video=None, size='480x270', unmute=False, offset=None, tv=None, port=8200,
                    no_resume=False, no_auto_next=False, local_only=False, no_push=False,
                    debug=False, exit_after=0, console=False)

KEY = '#000000'  # 透明色：画成这个颜色的像素完全透明（只在遥控器四个圆角之外）
TEXT = '#FFFFFF'  # 主标题 / 主数值 / 选中态
TEXT_HEADING = '#E0E0E0'  # white 88%：常态模式行与区块标题
TEXT_CHROME = '#DBDBDB'  # white 86%：顶栏/底栏清透玻璃按钮文字
TEXT_PILL = '#BDBDBD'  # white 74%：未选中纯平胶囊文字
DIM, DIMMER = '#999999', '#757575'  # white 60% / white 46%
TEXT_MUTED = '#7D7D7D'  # IslandTextPalette.muted：禁用态中性文字
TEXT_CHROME_DIS = '#858585'  # 约 white 52%：禁用态清透玻璃按钮文字（保证透景底可读）
QUOTA_OK, QUOTA_WARN, QUOTA_CRIT = '#73F94C', '#FFCC00', '#FF453A'  # v3.2 三段语义风险色（Windows 默认）
STATUS_DONE = '#57D98F'  # v3.2 build.6 任务流「完成 / 锁步就绪」状态色
TRACK_COLOR = '#525252'  # 分段进度条余量段 white 32%
ACCENT = TEXT  # 正在进行的状态竖条回归单色白阶
RED, RED_LIGHT, RED_DIM = QUOTA_CRIT, '#FF6E66', TEXT_MUTED  # 「停止」文字：启用红 / 禁用中性灰
FAMILY = 'Microsoft YaHei UI'
RIM = (255, 255, 255)  # 液态玻璃边缘微折射高光基准


def _rgb(name):
    """'#RRGGBB' → (r, g, b)。"""
    return tuple(int(name[i:i + 2], 16) for i in (1, 3, 5))


def _flat_style(normal_fill, normal_edge, pressed_fill, pressed_edge, disabled_fill, disabled_edge,
                normal_top_hl=None, normal_bot_hl=None, pressed_top_hl=None, pressed_bot_hl=None,
                disabled_top_hl=None, disabled_bot_hl=None):
    """液态玻璃 / 纯平胶囊按键的三态配色 (填充 RGBA, 外边框 RGBA, 顶微高光 RGBA, 底微高光 RGBA)。"""
    return {
        'normal': (normal_fill, normal_edge, normal_top_hl, normal_bot_hl),
        'pressed': (pressed_fill, pressed_edge, pressed_top_hl, pressed_bot_hl),
        'disabled': (disabled_fill, disabled_edge, disabled_top_hl, disabled_bot_hl),
    }


STYLES = {
    # 纯平胶囊（.lg-pill）：常态 white 7% / hover white 16% / pressed white 20% / 无边框无微高光
    'plain': _flat_style((255, 255, 255, 18), None,
                         (255, 255, 255, 41), None,
                         (255, 255, 255, 10), None),
    # 播控格白阶玻璃卡（.lg-card）：常态 white 7.5% + 顶白 12% 底白 5% 微高光 / 按下 white 16%
    'pad': _flat_style((255, 255, 255, 19), None,
                       (255, 255, 255, 41), None,
                       (255, 255, 255, 10), None,
                       normal_top_hl=(255, 255, 255, 31), normal_bot_hl=(255, 255, 255, 13),
                       pressed_top_hl=(255, 255, 255, 56), pressed_bot_hl=(255, 255, 255, 22)),
    # 清透玻璃胶囊按钮（顶栏 / 工具栏 .lg-chrome-btn）：white 4% + 顶 22% / 底 18% 微高光
    'ghost': _flat_style((255, 255, 255, 10), None,
                         (255, 255, 255, 41), None,
                         (255, 255, 255, 6), None,
                         normal_top_hl=(255, 255, 255, 56), normal_bot_hl=(255, 255, 255, 46),
                         pressed_top_hl=(255, 255, 255, 72), pressed_bot_hl=(255, 255, 255, 46)),
    # 主暂停/继续胶囊：高阶白玻璃（white 22% + 顶 30% 微高光，单色克制不添饱和蓝块）
    'primary': _flat_style((255, 255, 255, 56), None,
                           (255, 255, 255, 72), None,
                           (255, 255, 255, 18), None,
                           normal_top_hl=(255, 255, 255, 76), normal_bot_hl=(255, 255, 255, 26),
                           pressed_top_hl=(255, 255, 255, 96), pressed_bot_hl=(255, 255, 255, 34)),
    # 静音激活态：语义危险红 #FF453A（无全周边框）
    'muted': _flat_style((0xFF, 0x45, 0x3A, 48), None,
                         (0xFF, 0x45, 0x3A, 74), None,
                         (0xFF, 0x45, 0x3A, 26), None,
                         normal_top_hl=(0xFF, 0x7A, 0x72, 120), normal_bot_hl=(0xFF, 0x45, 0x3A, 60),
                         pressed_top_hl=(0xFF, 0x8F, 0x88, 150), pressed_bot_hl=(0xFF, 0x45, 0x3A, 80)),
    # 性能模式激活态：语义预警黄 #FFCC00（克制半透明底，无全周边框）
    'perf': _flat_style((0xFF, 0xCC, 0x00, 28), None,
                        (0xFF, 0xCC, 0x00, 48), None,
                        (0xFF, 0xCC, 0x00, 18), None,
                        normal_top_hl=(0xFF, 0xD9, 0x4D, 80), normal_bot_hl=(0xFF, 0xCC, 0x00, 40),
                        pressed_top_hl=(0xFF, 0xE2, 0x70, 110), pressed_bot_hl=(0xFF, 0xCC, 0x00, 55)),
    # 关机两下确认：高警危险红 #FF453A
    'danger': _flat_style((0xFF, 0x45, 0x3A, 128), None,
                          (0xFF, 0x45, 0x3A, 165), None,
                          (0xFF, 0x45, 0x3A, 72), None,
                          normal_top_hl=(0xFF, 0x9E, 0x99, 200), normal_bot_hl=(0xFF, 0x45, 0x3A, 120)),
}


def show_error(title, text):
    """没有任何窗口时也能弹出的错误提示。"""
    try:
        ctypes.windll.user32.MessageBoxW(0, text, title, 0x10)
    except Exception:
        pass


def _no_gui(err):
    """图形界面起不来：说明原因，并改用命令行方式。"""
    show_error('无法打开操作窗口', '图形界面无法启动（%s）。\n将改用命令行方式继续。\n\n'
               '要彻底修复，请重新安装 Python 并勾选 tcl/tk。' % err)
    py = os.path.join(os.path.dirname(sys.executable), 'python.exe')
    subprocess.Popen([py, '-X', 'utf8', tvsync.__file__, *sys.argv[1:], '--console'])


# ---------- 画图：纯 Python 生成带透明通道的小图（按键底图、磨砂底图） ----------

def _png(w, h, rows):
    """把若干 RGBA 行编码成 PNG；Tk 能直接读带透明通道的 PNG。"""
    def chunk(tag, data):
        return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', zlib.crc32(tag + data) & 0xffffffff)

    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 6, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(b''.join(b'\x00' + r for r in rows), 6)) + chunk(b'IEND', b''))


def shape_png(w, h, r, top, bottom):
    """圆角矩形（半径等于高度的一半就是胶囊或圆形），上下渐变，顶上一道细高光，边缘抗锯齿。"""
    w, h, r = max(int(w), 2), max(int(h), 2), max(float(r), 0.5)
    clear = b'\x00\x00\x00\x00'
    rows = []
    for y in range(h):
        t = y / max(h - 1, 1)
        c = [round(a + (b - a) * t) for a, b in zip(top, bottom)]
        qy = abs(y + 0.5 - h / 2) - (h / 2 - r)          # 离"直边部分"有多远（0 表示还在直边里）
        ext = r if qy <= 0 else (r * r - qy * qy) ** 0.5  # 圆弧在这一行向左右延伸多少
        half = w / 2 - r + ext                             # 这一行图形从中心向两侧延伸到哪
        xa, xb = w / 2 - half, w / 2 + half
        if xa >= xb:
            rows.append(clear * w)
            continue
        if y < h / 2 and (qy > r - 1.6 or y + 0.5 < 1.8):  # 只高亮最顶边缘一圈，不跨过矩形内部
            c = [min(v + 22, 255) for v in c]
        li, ri = int(xa), int(xb)
        full = bytes((c[0], c[1], c[2], 255))
        rows.append(clear * li
                    + bytes((c[0], c[1], c[2], round(255 * (li + 1 - xa))))
                    + full * max(ri - li - 1, 0)
                    + (bytes((c[0], c[1], c[2], round(255 * (xb - ri)))) if ri < w else b'')
                    + clear * max(w - ri - 1, 0))
    return _png(w, h, rows)


_gdi, _user = ctypes.windll.gdi32, ctypes.windll.user32
WDA_NONE = 0x00000000
WDA_EXCLUDEFROMCAPTURE = 0x00000011
GA_ROOT = 2

_user.GetDC.restype, _user.ReleaseDC.restype = ctypes.c_void_p, ctypes.c_int
_user.GetDC.argtypes, _user.ReleaseDC.argtypes = [ctypes.c_void_p], [ctypes.c_void_p, ctypes.c_void_p]
_user.SetWindowDisplayAffinity.argtypes = [ctypes.c_void_p, ctypes.c_uint]
_user.SetWindowDisplayAffinity.restype = ctypes.c_int
_user.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
_user.GetAncestor.restype = ctypes.c_void_p
_gdi.CreateCompatibleDC.restype = ctypes.c_void_p
_gdi.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
_gdi.CreateDIBSection.restype = ctypes.c_void_p
_gdi.CreateDIBSection.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p),
                                  ctypes.c_void_p, ctypes.c_uint]
_gdi.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
_gdi.SetStretchBltMode.argtypes = [ctypes.c_void_p, ctypes.c_int]
_gdi.StretchBlt.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p,
                            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
_gdi.DeleteObject.argtypes = _gdi.DeleteDC.argtypes = [ctypes.c_void_p]


def set_capture_excluded(root, enabled=True):
    """设置顶层窗口对屏幕抓取 API 透明（WDA_EXCLUDEFROMCAPTURE），实现无闪烁实时毛玻璃。"""
    try:
        hwnd = _user.GetAncestor(root.winfo_id(), GA_ROOT) or root.winfo_id()
        return bool(_user.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE if enabled else WDA_NONE))
    except Exception:
        return False


class _BMIH(ctypes.Structure):
    _fields_ = [('biSize', ctypes.c_uint32), ('biWidth', ctypes.c_int32), ('biHeight', ctypes.c_int32),
                ('biPlanes', ctypes.c_uint16), ('biBitCount', ctypes.c_uint16), ('biCompression', ctypes.c_uint32),
                ('biSizeImage', ctypes.c_uint32), ('biXPelsPerMeter', ctypes.c_int32), ('biYPelsPerMeter', ctypes.c_int32),
                ('biClrUsed', ctypes.c_uint32), ('biClrImportant', ctypes.c_uint32)]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [('bmiHeader', _BMIH), ('bmiColors', ctypes.c_uint32 * 3)]


FROST_PAD = 24  # 磨砂底图比遥控器大一圈，免得边缘处的模糊发黑
FROST_SCALE = 8  # 1/8 降采样 + 2 遍半径 2 盒式模糊 + HALFTONE 平滑上采样，兼顾丝滑与实时性能


class _LiveFrost:
    """复用型实时液态毛玻璃渲染器：后台线程调用 capture_ppm()，零 Tk 依赖、零冗余重绘。"""

    def __init__(self, scale=FROST_SCALE, blur_radius=2, blur_passes=2, pad=FROST_PAD,
                 degree=0.45, floor=0.18, sat=1.50):
        self.scale = max(int(scale), 1)
        self.blur_radius = max(int(blur_radius), 1)
        self.blur_passes = max(int(blur_passes), 1)
        self.pad = max(int(pad), 0)
        self.degree = float(degree)
        self.floor = float(floor)
        self.sat = float(sat)
        self._size = None
        self._last_buf = None
        self._last_geom = None
        self._dc_q = self._bmp_q = self._bits_q = None
        self._dc_d = self._bmp_d = self._bits_d = None
        self._qw = self._qh = self._q_stride = self._d_stride = 0
        self._crop = (0, 0, 1, 1)
        self._row_lut = []
        self._header = b''

    def _free_buffers(self):
        for dc, bmp in ((self._dc_q, self._bmp_q), (self._dc_d, self._bmp_d)):
            if dc is not None:
                _gdi.DeleteDC(dc)
            if bmp is not None:
                _gdi.DeleteObject(bmp)
        self._dc_q = self._bmp_q = self._bits_q = None
        self._dc_d = self._bmp_d = self._bits_d = None
        self._size = None
        self._last_buf = None
        self._last_geom = None

    def _ensure_buffers(self, w, h):
        w, h = max(int(w), 2), max(int(h), 2)
        if self._size == (w, h) and self._dc_q is not None and self._dc_d is not None:
            return
        self._free_buffers()
        ew, eh = w + 2 * self.pad, h + 2 * self.pad
        qw, qh = max(ew // self.scale, 1), max(eh // self.scale, 1)
        sdc = _user.GetDC(None)
        try:
            dc_q = _gdi.CreateCompatibleDC(sdc)
            bi_q = _BITMAPINFO()
            bi_q.bmiHeader = _BMIH(ctypes.sizeof(_BMIH), qw, -qh, 1, 24, 0, 0, 0, 0, 0, 0)
            bits_q = ctypes.c_void_p()
            bmp_q = _gdi.CreateDIBSection(sdc, ctypes.byref(bi_q), 0, ctypes.byref(bits_q), None, 0)
            _gdi.SelectObject(dc_q, bmp_q)
            _gdi.SetStretchBltMode(dc_q, 4)  # HALFTONE

            dc_d = _gdi.CreateCompatibleDC(sdc)
            bi_d = _BITMAPINFO()
            bi_d.bmiHeader = _BMIH(ctypes.sizeof(_BMIH), w, -h, 1, 24, 0, 0, 0, 0, 0, 0)
            bits_d = ctypes.c_void_p()
            bmp_d = _gdi.CreateDIBSection(sdc, ctypes.byref(bi_d), 0, ctypes.byref(bits_d), None, 0)
            _gdi.SelectObject(dc_d, bmp_d)
            _gdi.SetStretchBltMode(dc_d, 4)  # HALFTONE
        finally:
            _user.ReleaseDC(None, sdc)

        self._dc_q, self._bmp_q, self._bits_q = dc_q, bmp_q, bits_q
        self._dc_d, self._bmp_d, self._bits_d = dc_d, bmp_d, bits_d
        self._qw, self._qh = qw, qh
        self._q_stride = (qw * 3 + 3) & ~3
        self._d_stride = (w * 3 + 3) & ~3
        pad_q = self.pad / max(eh, 1)
        win_frac = max(h / max(eh, 1), 1e-4)
        src_x = int(round(self.pad * qw / max(ew, 1)))
        src_y = int(round(self.pad * qh / max(eh, 1)))
        src_w = max(1, qw - 2 * src_x)
        src_h = max(1, qh - 2 * src_y)
        self._crop = (src_x, src_y, src_w, src_h)
        lut = []
        for row in range(qh):
            y_norm = ((row + 0.5) / qh - pad_q) / win_frac
            op = liquid_glass_shade_opacity(y_norm, degree=self.degree, floor=self.floor)
            lut.append((op, (1.0 - op) * 0.72, 3.0 * op))
        self._row_lut = lut
        self._header = ('P6\n%d %d\n255\n' % (w, h)).encode('ascii')
        self._size = (w, h)

    def capture_ppm(self, x, y, w, h, force=False):
        """抓取并生成精确 w×h 的 P6 PPM 字节流；画面与坐标未变且 force=False 时返回 None。"""
        w, h = max(int(w), 2), max(int(h), 2)
        geom = (int(x), int(y), w, h)
        self._ensure_buffers(w, h)
        qw, qh, qs = self._qw, self._qh, self._q_stride
        ew, eh = w + 2 * self.pad, h + 2 * self.pad
        sdc = _user.GetDC(None)
        try:
            _gdi.StretchBlt(self._dc_q, 0, 0, qw, qh, sdc, int(x) - self.pad, int(y) - self.pad, ew, eh, 0x00CC0020)
            _gdi.GdiFlush()
            buf = ctypes.string_at(self._bits_q, qs * qh)
        finally:
            _user.ReleaseDC(None, sdc)

        if not force and buf == self._last_buf and geom == self._last_geom:
            return None
        self._last_buf = buf
        self._last_geom = geom

        # 屏幕 DIB 为 BGR，按 R/G/B 顺序提取并直接用 RGB 写回做 HALFTONE 上采样（线性插值与通道顺序无关，免回转）
        planes = [
            _blur(bytearray(b''.join(buf[row * qs + c:row * qs + qw * 3:3] for row in range(qh))),
                  qw, qh, self.blur_radius, passes=self.blur_passes)
            for c in (2, 1, 0)
        ]
        p_r, p_g, p_b = planes
        sat = self.sat
        out = bytearray(qs * qh)
        solid_black = b'\x03\x03\x03' * qw
        for row, (op, gain, bv) in enumerate(self._row_lut):
            off = row * qs
            if op >= 0.999:
                out[off:off + qw * 3] = solid_black
                continue
            base = row * qw
            for col in range(qw):
                r = p_r[base + col]
                g = p_g[base + col]
                b = p_b[base + col]
                luma = 0.299 * r + 0.587 * g + 0.114 * b
                sr = luma + (r - luma) * sat
                sg = luma + (g - luma) * sat
                sb = luma + (b - luma) * sat
                sr = 0.0 if sr < 0.0 else (255.0 if sr > 255.0 else sr)
                sg = 0.0 if sg < 0.0 else (255.0 if sg > 255.0 else sg)
                sb = 0.0 if sb < 0.0 else (255.0 if sb > 255.0 else sb)
                k = off + col * 3
                out[k] = min(255, int(bv + sr * gain + 0.5))
                out[k + 1] = min(255, int(bv + sg * gain + 0.5))
                out[k + 2] = min(255, int(bv + sb * gain + 0.5))

        ctypes.memmove(self._bits_q, bytes(out), len(out))
        sx, sy, sw, sh = self._crop
        _gdi.StretchBlt(self._dc_d, 0, 0, w, h, self._dc_q, sx, sy, sw, sh, 0x00CC0020)
        _gdi.GdiFlush()
        ds = self._d_stride
        raw_d = ctypes.string_at(self._bits_d, ds * h)
        if ds == w * 3:
            return self._header + raw_d
        return self._header + b''.join(raw_d[r * ds:r * ds + w * 3] for r in range(h))

    def close(self):
        self._free_buffers()


def frost_photo(root, x, y, w, h):
    """一次性抓取屏幕并生成精确 w×h 的 v3.2 液态玻璃底图 PhotoImage（向后兼容）。"""
    eng = _LiveFrost()
    try:
        ppm = eng.capture_ppm(x, y, w, h, force=True)
    finally:
        eng.close()
    return tk.PhotoImage(master=root, data=ppm, format='ppm')


def _blur(plane, w, h, r, passes=2):
    """单通道位图的方框模糊：横向、纵向各扫一遍，重复几次就很接近高斯模糊。"""
    for _ in range(passes):
        out = bytearray(w * h)
        for y in range(h):  # 横向：用前缀和，每个像素只是两个数相减
            pre = [0]
            pre.extend(accumulate(plane[y * w:(y + 1) * w]))  # 长度 w+1，下标 0..w
            out[y * w:(y + 1) * w] = bytes(
                (pre[min(i + r + 1, w)] - pre[max(i - r, 0)]) // (min(i + r + 1, w) - max(i - r, 0))
                for i in range(w))
        plane, out = out, bytearray(w * h)
        for x in range(w):  # 纵向
            pre = [0]
            pre.extend(accumulate(plane[x::w]))
            out[x::w] = bytes(
                (pre[min(i + r + 1, h)] - pre[max(i - r, 0)]) // (min(i + r + 1, h) - max(i - r, 0))
                for i in range(h))
        plane = out
    return plane


def liquid_glass_shade_stops(degree=0.45, floor=0.18):
    """《用量统计面板 · 设计语言拆解》v3.2（公式真源 v0.9.9-build.4）：27 个色标节点（含 24 阶 smoothstep）。"""
    d = min(max(float(degree), 0.2), 0.8)
    fl = min(max(float(floor), 0.0), 0.55)
    u = (0.8 - d) / 0.6
    black_end = 0.06 + (u ** 1.35) * 0.64
    fade_end = 0.68 + u * 0.30
    exp = 2.0 - u * 0.6
    stops = [(0.0, 1.0), (black_end, 1.0)]
    span = max(fade_end - black_end, 1e-6)
    for k in range(1, 25):
        t = k / 24.0
        s = t * t * (3.0 - 2.0 * t)
        op = fl + (1.0 - fl) * ((1.0 - s) ** exp)
        stops.append((black_end + t * span, op))
    stops.append((1.0, fl))
    return stops


def liquid_glass_shade_opacity(y_norm, degree=0.45, floor=0.18):
    """《用量统计面板 · 设计语言拆解》v3.2：24 阶色标分段线性插值，平滑过渡无横纹。"""
    y = min(max(float(y_norm), 0.0), 1.0)
    stops = liquid_glass_shade_stops(degree=degree, floor=floor)
    if y <= stops[0][0]:
        return stops[0][1]
    for (p0, o0), (p1, o1) in zip(stops, stops[1:]):
        if y <= p1:
            t = (y - p0) / max(p1 - p0, 1e-9)
            return o0 + (o1 - o0) * t
    return stops[-1][1]


def mask_png(w, h, radius):
    """全尺寸液态玻璃蒙版：圆角外全透明，垂直侧边 zero border，仅顶/底圆角弧段保留极轻光学折射。"""
    rows = []
    for y in range(h):
        qy = abs(y + 0.5 - h / 2) - (h / 2 - radius)
        ext = radius if qy <= 0 else max(radius * radius - qy * qy, 0.0) ** 0.5
        half = w / 2 - radius + ext
        xa, xb = max(w / 2 - half, 0.0), min(w / 2 + half, float(w))
        li, ri = int(xa), int(xb)
        # 顶缘弧段 white 22% -> 0，垂直侧边严格为 0，底缘弧段 0 -> white 12%
        if y < radius:
            rim_a = round(56 * (1.0 - y / max(radius, 1)))
        elif y >= h - radius:
            rim_a = round(31 * (1.0 - (h - 1 - y) / max(radius, 1)))
        else:
            rim_a = 0
        edge_l = bytes((RIM[0], RIM[1], RIM[2], round(rim_a * min(li + 1 - xa, 1.0))))
        if ri <= li:
            row = (b'\x00\x00\x00\xff' * li
                   + bytes((RIM[0], RIM[1], RIM[2], round(rim_a * max(xb - xa, 0.0))))
                   + b'\x00\x00\x00\xff' * (w - li - 1))
        else:
            row = (b'\x00\x00\x00\xff' * li
                   + edge_l
                   + b'\x00\x00\x00\x00' * (ri - li - 1)
                   + (bytes((RIM[0], RIM[1], RIM[2], round(rim_a * (xb - ri)))) if ri < w else b'')
                   + b'\x00\x00\x00\xff' * (w - ri - 1 if ri < w else 0))
        assert len(row) == w * 4, (len(row), w * 4, xa, xb)
        rows.append(bytes(row))
    return _png(w, h, rows)


# ---------- 画图：列表（带透明度的平色块、细线）和小图标 ----------

def _corners(w, y, h, rt, rb):
    """上圆角 rt、下圆角 rb 的矩形，在第 y 行（像素中心 y+0.5）的左右边界。"""
    cy = y + 0.5
    if rt > 0 and cy < rt:
        dx = rt - max(rt * rt - (rt - cy) ** 2, 0.0) ** 0.5
    elif rb > 0 and cy > h - rb:
        dx = rb - max(rb * rb - (cy - (h - rb)) ** 2, 0.0) ** 0.5
    else:
        dx = 0.0
    return dx, w - dx


def _blend_rgba(base, over):
    """将 over RGBA 覆盖到底色 base RGBA 上。"""
    if over is None:
        return base
    br, bg, bb, ba = base
    or_, og, ob, oa = over
    t = oa / 255.0
    return (
        min(255, int(round(br * (1.0 - t) + or_ * t))),
        min(255, int(round(bg * (1.0 - t) + og * t))),
        min(255, int(round(bb * (1.0 - t) + ob * t))),
        min(255, max(ba, oa)),
    )


def _surface_rows(w, h, rt, rb, fill, edge=None, top_hl=None, bot_hl=None):
    """圆角色块的每一行。支持可选 edge（外圈细边）与顶/底 inset 微高光 top_hl / bot_hl。"""
    clear, rows = b'\x00\x00\x00\x00', []
    for y in range(h):
        xa, xb = _corners(w, y, h, rt, rb)
        li, ri = int(xa), int(xb)
        re_, rc = (ri, xb - ri) if xb > ri else (ri - 1, 1.0)
        row_fill = fill
        if y == 0 and top_hl is not None:
            row_fill = _blend_rgba(row_fill, top_hl)
        elif y == h - 1 and bot_hl is not None:
            row_fill = _blend_rgba(row_fill, bot_hl)
        c = edge or row_fill
        rows.append(clear * li
                    + bytes((c[0], c[1], c[2], round(c[3] * (li + 1 - xa))))
                    + bytes(row_fill) * max(re_ - li - 1, 0)
                    + (bytes((c[0], c[1], c[2], round(c[3] * rc))) if re_ > li else b'')
                    + clear * max(w - re_ - 1, 0))
    return rows


def surface_png(w, h, rt, rb, fill, edge=None, top_hl=None, bot_hl=None):
    """带透明度的圆角色块（上、下圆角半径可以不同），支持顶/底微高光（border: 0）。"""
    w, h = max(int(w), 2), max(int(h), 2)
    return _png(w, h, _surface_rows(w, h, rt, rb, fill, edge, top_hl=top_hl, bot_hl=bot_hl))


def group_png(w, h, r, row_h, fill, edge, sep_x0, sep_x1, sep, top_hl=None, bot_hl=None):
    """分组列表的底：v3.1 白阶玻璃卡（可设极淡分隔线，默认无内分割线）。"""
    rows = _surface_rows(w, h, r, r, fill, edge, top_hl=top_hl, bot_hl=bot_hl)
    if sep and len(sep) == 4 and sep[3] > 0:
        for y in range(row_h - 1, h - 1, row_h):
            row = bytearray(rows[y])
            for x in range(sep_x0, min(sep_x1, len(row) // 4)):
                row[4 * x:4 * x + 4] = bytes(sep)
            rows[y] = bytes(row)
    return _png(w, h, rows)


def _seg(x, y, ax, ay, bx, by, half):
    """点到线段 ax,ay–bx,by 的距离，减去线宽的一半（一根两头圆的线）。"""
    vx, vy = bx - ax, by - ay
    t = max(0.0, min(1.0, ((x - ax) * vx + (y - ay) * vy) / (vx * vx + vy * vy)))
    return ((x - ax - t * vx) ** 2 + (y - ay - t * vy) ** 2) ** 0.5 - half


def _box(x, y, cx, cy, hw, hh, r):
    """点到圆角矩形边缘的有向距离（在里面为负）。"""
    qx, qy = abs(x - cx) - (hw - r), abs(y - cy) - (hh - r)
    return (max(qx, 0.0) ** 2 + max(qy, 0.0) ** 2) ** 0.5 + min(max(qx, qy), 0.0) - r


def _tri(x, y, a, b, c):
    """点到三角形的精确有向距离（内部为负，外部为到三条边线段的最近正距离，绝不拖出延伸线）。"""
    area = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
    pts = (a, b, c) if area >= 0 else (a, c, b)
    es = [((q[0] - p[0]) * (y - p[1]) - (q[1] - p[1]) * (x - p[0]))
          / max(math.hypot(q[0] - p[0], q[1] - p[1]), 1e-6) for p, q in ((pts[0], pts[1]), (pts[1], pts[2]), (pts[2], pts[0]))]
    if min(es) >= 0:
        return -min(es)
    return min(_seg(x, y, p[0], p[1], q[0], q[1], 0.0) for p, q in ((pts[0], pts[1]), (pts[1], pts[2]), (pts[2], pts[0])))


def _arc(x, y, cx, cy, rad, a0, a1, half):
    """点到圆心 (cx, cy)、半径 rad、从 a0 到 a1 度（顺时针，屏幕坐标系）圆弧的有向距离。"""
    dx, dy = x - cx, y - cy
    span = (a1 - a0) % 360.0 or 360.0
    ang = (math.degrees(math.atan2(dy, dx)) - a0) % 360.0
    if ang <= span:
        return abs(math.hypot(dx, dy) - rad) - half
    r0, r1 = math.radians(a0), math.radians(a1)
    d0 = math.hypot(x - (cx + rad * math.cos(r0)), y - (cy + rad * math.sin(r0)))
    d1 = math.hypot(x - (cx + rad * math.cos(r1)), y - (cy + rad * math.sin(r1)))
    return min(d0, d1) - half


def _speaker(x, y, half):
    """空心线框小喇叭轮廓（扁平轻盈线性图标风格）。"""
    shape = min(
        _box(x, y, 4.0, 9.0, 1.7, 2.2, 0.5),
        _tri(x, y, (4.3, 6.8), (8.9, 4.0), (8.9, 14.0)),
        _tri(x, y, (4.3, 6.8), (8.9, 14.0), (4.3, 11.2)),
    )
    return abs(shape) - half * 0.78


def _icon_sdf(kind, x, y, half):
    """在 18×18 的逻辑方框里（原点在左上）用线和形拼出矢量图标，返回有向距离。"""
    if kind == 'play':  # 一台电视，屏幕里一个播放三角
        return min(abs(_box(x, y, 9, 7.6, 8.5, 6.1, 2)) - half,
                   _tri(x, y, (7.5, 4.7), (12.7, 7.6), (7.5, 10.5)), _seg(x, y, 5.5, 16.2, 12.5, 16.2, half))
    if kind == 'follow':  # 一来一回的两个箭头
        return min(_seg(x, y, 3.0, 6.3, 11.0, 6.3, half), _tri(x, y, (10.6, 3.9), (15.0, 6.3), (10.6, 8.7)),
                   _seg(x, y, 15.0, 11.7, 7.0, 11.7, half), _tri(x, y, (7.4, 9.3), (3.0, 11.7), (7.4, 14.1)))
    if kind == 'cast':  # 显示器外框 + 右上投送箭头
        return min(abs(_box(x, y, 9, 8.0, 8.2, 5.8, 1.8)) - half,
                   _seg(x, y, 5.5, 16.0, 12.5, 16.0, half),
                   _seg(x, y, 6.2, 10.2, 11.4, 5.6, half),
                   _tri(x, y, (12.6, 4.7), (9.2, 5.0), (11.6, 8.0)))
    if kind == 'seek_back':  # 逆时针回退环箭头（大半径留空放 10）
        return min(_arc(x, y, 9.0, 9.5, 6.7, -125.0, 178.0, half * 0.8),
                   _tri(x, y, (2.5, 6.4), (4.6, 2.7), (6.4, 6.2)))
    if kind == 'seek_fwd':  # 顺时针快进环箭头（水平镜像）
        return _icon_sdf('seek_back', 18.0 - x, y, half)
    if kind == 'play_pause':  # 播放三角 + 双竖暂停条
        return min(_tri(x, y, (3.2, 4.4), (9.5, 9.0), (3.2, 13.6)),
                   _box(x, y, 12.1, 9.0, 1.05, 4.4, 0.45),
                   _box(x, y, 15.3, 9.0, 1.05, 4.4, 0.45))
    if kind == 'vol_up':  # 空心喇叭 + 加号
        return min(_speaker(x, y, half),
                   _seg(x, y, 11.4, 9.0, 15.8, 9.0, half * 0.85),
                   _seg(x, y, 13.6, 6.8, 13.6, 11.2, half * 0.85))
    if kind == 'vol_down':  # 空心喇叭 + 减号
        return min(_speaker(x, y, half),
                   _seg(x, y, 11.4, 9.0, 15.8, 9.0, half * 0.85))
    if kind == 'vol_on':  # 空心喇叭 + 双声波
        return min(_speaker(x, y, half),
                   _arc(x, y, 9.2, 9.0, 3.1, -45.0, 45.0, half * 0.8),
                   _arc(x, y, 9.2, 9.0, 5.4, -50.0, 50.0, half * 0.8))
    if kind == 'vol_mute':  # 空心喇叭 + 叉号
        return min(_speaker(x, y, half),
                   _seg(x, y, 11.5, 6.9, 15.6, 11.1, half * 0.85),
                   _seg(x, y, 15.6, 6.9, 11.5, 11.1, half * 0.85))
    # mirror：一块屏幕的轮廓，左下角叠着一个小窗口
    frame, small = _box(x, y, 9, 8.5, 8.5, 6.5, 2), _box(x, y, 6.3, 10.3, 4.3, 3.3, 1)
    return min(max(abs(frame) - half, -(small - 1.2)), small)  # 小窗口周围让轮廓断开 1.2，免得粘在一起


def icon_png(kind, px, rgb, box=18.0):
    """把逻辑方框里的图标画成 px×px 的小图，边缘 1 像素抗锯齿。"""
    k, rows = px / box, []
    for j in range(px):
        row = bytearray()
        for i in range(px):
            cov = min(max(0.5 - _icon_sdf(kind, (i + 0.5) / k, (j + 0.5) / k, 0.75), 0.0), 1.0)  # 线宽 1.5
            row += bytes(rgb) + bytes((round(255 * cov),))
        rows.append(bytes(row))
    return _png(px, px, rows)


class _Tooltip:
    """深色玻璃态鼠标悬浮说明浮窗，紧贴遥控器侧面弹出；支持禁用态提示为什么不可用。"""

    def __init__(self, app):
        self.app = app
        self._after_id = None
        self.win = None
        self._title_lbl = self._desc_lbl = self._stat_lbl = None

    def schedule(self, spec, anchor_y, anchor_h):
        self.cancel()
        if spec is None or getattr(self.app, '_closing', False):
            return
        try:
            self._after_id = self.app.root.after(280, lambda: self.show(spec, anchor_y, anchor_h))
        except Exception:
            pass

    def cancel(self):
        if self._after_id is not None:
            try:
                self.app.root.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None

    def show(self, spec, anchor_y, anchor_h):
        self._after_id = None
        if getattr(self.app, 'dragging', False) or getattr(self.app, '_closing', False):
            return
        try:
            if callable(spec):
                title, desc, status = spec()
            else:
                t, d, st = spec
                title, desc = t, d
                status = st() if callable(st) else st
            if self.win is None or not self.win.winfo_exists():
                w = self.win = tk.Toplevel(self.app.root)
                w.withdraw()
                w.overrideredirect(True)
                w.attributes('-topmost', True)
                w.configure(bg='#3B3B3B')
                inner = tk.Frame(w, bg='#2B2B2B', padx=self.app.u(11), pady=self.app.u(8))
                inner.pack(padx=1, pady=1, fill='both', expand=True)
                wrap_w = self.app.u(214)
                self._title_lbl = tk.Label(inner, bg='#2B2B2B', fg='#FFFFFF', font=self.app.f(11, True),
                                           anchor='w', justify='left', wraplength=wrap_w)
                self._title_lbl.pack(fill='x')
                self._desc_lbl = tk.Label(inner, bg='#2B2B2B', fg='#B3B3B3', font=self.app.f(10),
                                          anchor='w', justify='left', wraplength=wrap_w)
                self._desc_lbl.pack(fill='x', pady=(self.app.u(4), 0))
                self._stat_lbl = tk.Label(inner, bg='#2B2B2B', fg=QUOTA_OK, font=self.app.f(9.5),
                                          anchor='w', justify='left', wraplength=wrap_w)
                self._stat_lbl.pack(fill='x', pady=(self.app.u(5), 0))
            self._title_lbl.config(text=title)
            self._desc_lbl.config(text=desc)
            if status:
                self._stat_lbl.config(text=status)
                if not self._stat_lbl.winfo_manager():
                    self._stat_lbl.pack(fill='x', pady=(self.app.u(5), 0))
            else:
                self._stat_lbl.pack_forget()
            self.win.update_idletasks()
            tw, th = self.win.winfo_reqwidth(), self.win.winfo_reqheight()
            rx, ry = self.app.root.winfo_rootx(), self.app.root.winfo_rooty()
            vx, vy, vw, vh = _virtual_screen_bounds(self.app.root)
            gap = self.app.u(10)
            x = rx + self.app.W + gap
            if x + tw > vx + vw - 8:
                x = rx - tw - gap
            x = max(vx + 8, min(vx + vw - tw - 8, x))
            y = ry + round(anchor_y + anchor_h / 2 - th / 2)
            y = max(vy + 8, min(vy + vh - th - 8, y))
            self.win.geometry('+%d+%d' % (x, y))
            self.win.deiconify()
        except Exception:
            pass

    def hide(self):
        self.cancel()
        if self.win is not None:
            try:
                if self.win.winfo_exists():
                    self.win.withdraw()
            except Exception:
                pass

    def destroy(self):
        self.cancel()
        if self.win is not None:
            try:
                if self.win.winfo_exists():
                    self.win.destroy()
            except Exception:
                pass
            self.win = None


class GuiStream:
    """代替标准输出：换行结尾的行是消息（进消息记录），回车结尾的行是状态行（进状态栏）。"""

    def __init__(self, sink):
        self.sink, self.buf, self.lock = sink, '', threading.Lock()

    def write(self, text):
        with self.lock:
            self.buf += text
            while True:
                i_cr, i_nl = self.buf.find('\r'), self.buf.find('\n')
                if i_cr < 0 and i_nl < 0:
                    break
                if 0 <= i_cr and (i_nl < 0 or i_cr < i_nl):
                    line, self.buf = self.buf[:i_cr], self.buf[i_cr + 1:]
                    if line.strip():
                        self.sink.put(('status', line.rstrip()))
                else:
                    line, self.buf = self.buf[:i_nl], self.buf[i_nl + 1:]
                    if line.strip():
                        self.sink.put(('log', line.rstrip()))

    def drain(self):
        """取出还没发出去的内容（比如最后一条状态行）。"""
        with self.lock:
            rest, self.buf = self.buf, ''
        return [rest.rstrip()] if rest.strip() else []

    def flush(self):
        pass

    def isatty(self):
        return False


class _Field:
    """画布上的一段文字。逻辑代码只调用 .set(text)，和原来用的字符串变量接口一致。"""

    def __init__(self, update):
        self._update = update

    def set(self, text):
        self._update(text)


class Key:
    """遥控器上的一个按键：支持纯文字、矢量图标、角标指示点、定时长按与悬浮说明。"""

    def __init__(self, app, x, y, w, h, r, text, command, style='plain', fnt=None, images=None, fills=None,
                 on_menu=None, icon_images=None, sub_text=None, sub_font=None, tooltip=None,
                 allow_menu_disabled=False, dot_color=None):
        self.app, self.command, self.text, self.on_menu = app, command, text, on_menu
        self.enabled, self.hover, self.style = True, False, style
        self.x, self.y, self.w, self.h, self.r = x, y, w, h, r
        self.fills = fills or {}
        self.icon_images = icon_images
        self.sub_text = sub_text
        self.tooltip = tooltip
        self.allow_menu_disabled = allow_menu_disabled
        self._dot_visible = False
        self._visible = True
        self._hold_id = None
        self._long_fired = False
        c, tag = app.cv, 'k%d' % id(self)
        if images is not None:
            self.images = images
        else:
            self.images = {st: tk.PhotoImage(data=surface_png(w, h, r, r, *spec), format='png')
                           for st, spec in STYLES[style].items()}
        self.iid = c.create_image(x, y, anchor='nw', image=self.images['normal'], tags=(tag,))
        self.icon_iid = None
        self.tid = None
        if icon_images is not None:
            self.icon_iid = c.create_image(x + w / 2, y + h / 2, image=icon_images['normal'], tags=(tag,))
            if sub_text is not None:
                self.tid = c.create_text(x + w / 2, y + h / 2 + app.u(0.5), text=sub_text, fill=TEXT,
                                         font=sub_font or app.f(7.5, True), justify='center', tags=(tag,))
        else:
            self.tid = c.create_text(x + w / 2, y + h / 2, text=text, fill=TEXT, font=fnt or app.f(11.5),
                                     justify='center', tags=(tag,))
        self.dot_iid = None
        if dot_color is not None:
            dsz = app.u(7)
            dx, dy = x + w - dsz - app.u(4), y + app.u(4)
            self.dot_iid = c.create_oval(dx, dy, dx + dsz, dy + dsz, fill=dot_color, outline='#1E2028',
                                         width=1, state='hidden', tags=(tag,))
        self._cbs = (self._down, self._up, self._enter, self._leave, self._right_click, self._fire_hold)
        c.tag_bind(tag, '<ButtonPress-1>', self._down)
        c.tag_bind(tag, '<ButtonRelease-1>', self._up)
        c.tag_bind(tag, '<Enter>', self._enter)
        c.tag_bind(tag, '<Leave>', self._leave)
        if on_menu is not None:
            c.tag_bind(tag, '<Button-3>', self._right_click)

    def _cancel_hold(self):
        if self._hold_id is not None:
            try:
                self.app.root.after_cancel(self._hold_id)
            except Exception:
                pass
            self._hold_id = None

    def _fire_hold(self, e):
        self._hold_id = None
        if (self.enabled or self.allow_menu_disabled) and not self.app.dragging and self.on_menu:
            self._long_fired = True
            self.app.tooltip.hide()
            if self.enabled:
                self._show('pressed' if self.hover else 'normal')
            self.on_menu(e)

    def _right_click(self, e):
        if (self.enabled or self.allow_menu_disabled) and self.on_menu:
            self._cancel_hold()
            self.app.tooltip.hide()
            self.on_menu(e)
            return 'break'

    def _show(self, state):
        self.app.cv.itemconfig(self.iid, image=self.images[state])
        if self.icon_iid is not None and self.icon_images is not None:
            self.app.cv.itemconfig(self.icon_iid, image=self.icon_images[state])
        if self.tid is not None:
            if state in self.fills:
                self.app.cv.itemconfig(self.tid, fill=self.fills[state])
            elif self.style == 'ghost':
                fg = TEXT_CHROME_DIS if state == 'disabled' else (TEXT if state == 'pressed' else TEXT_CHROME)
                self.app.cv.itemconfig(self.tid, fill=fg)
            elif self.style == 'plain':
                fg = DIMMER if state == 'disabled' else (TEXT if state == 'pressed' else TEXT_PILL)
                self.app.cv.itemconfig(self.tid, fill=fg)
            else:
                self.app.cv.itemconfig(self.tid, fill=DIMMER if state == 'disabled' else TEXT)

    def _down(self, e):
        self.app.tooltip.hide()
        if self.enabled:
            self._show('pressed')
        if self.on_menu is not None and (self.enabled or self.allow_menu_disabled):
            self._cancel_hold()
            self._long_fired = False
            self._hold_id = self.app.root.after(400, lambda ev=e: self._fire_hold(ev))

    def _up(self, _e):
        self._cancel_hold()
        if not self.enabled:
            self._long_fired = False
            return
        self._show('pressed' if self.hover else 'normal')
        if self._long_fired:
            self._long_fired = False
            return
        if not self.app.dragging and self.command:  # 是在拖动遥控器，不是在点按键
            self.command()

    def _enter(self, _e):
        self.hover = True
        if self.enabled:
            self._show('pressed')
        if self.tooltip is not None and self._visible:
            self.app.tooltip.schedule(self.tooltip, self.y, self.h)

    def _leave(self, _e):
        self._cancel_hold()
        self.hover = False
        self.app.tooltip.hide()
        if self.enabled:
            self._show('normal')

    def state(self, spec=None):
        if spec is None:
            return 'normal' if self.enabled else 'disabled'
        self.enabled = '!disabled' in spec
        self._show('normal' if self.enabled else 'disabled')

    def set_dot(self, visible):
        self._dot_visible = bool(visible)
        if self.dot_iid is not None:
            self.app.cv.itemconfig(self.dot_iid, state='normal' if (self._dot_visible and self._visible) else 'hidden')

    def config(self, text=None, style=None, icon_images=None):
        style_changed = False
        if style is not None and style != self.style and self.fills.get('normal') is None:  # 换一种外观，比如「关机」预备时变红或「静音」变玫瑰红
            self.style = style
            self.images = {st: tk.PhotoImage(data=surface_png(self.w, self.h, self.r, self.r, *spec), format='png')
                           for st, spec in STYLES[style].items()}
            style_changed = True
        if icon_images is not None:
            self.icon_images = icon_images
            style_changed = True
        if style_changed:
            self._show(('pressed' if self.hover else 'normal') if self.enabled else 'disabled')
        if text is not None:
            self.text = text
            if self.tid is not None and self.sub_text is None:
                self.app.cv.itemconfig(self.tid, text=text)

    def cget(self, what):
        return self.text if what == 'text' else None

    def invoke(self):
        if self.enabled and self.command:
            self.command()

    def set_visible(self, visible):
        self._visible = bool(visible)
        st = 'normal' if visible else 'hidden'
        self.app.cv.itemconfig(self.iid, state=st)
        if self.icon_iid is not None:
            self.app.cv.itemconfig(self.icon_iid, state=st)
        if self.tid is not None:
            self.app.cv.itemconfig(self.tid, state=st)
        if self.dot_iid is not None:
            self.app.cv.itemconfig(self.dot_iid, state='normal' if (visible and self._dot_visible) else 'hidden')


class Row:
    """分组列表里的一行：小图标徽章 + 标题（可选右侧胶囊徽章；支持单行极简与悬浮说明）。"""

    def __init__(self, app, overlays, icons, x, y, w, rh, pad, title, note, icon, command,
                 top_pad=None, note_gap=None, on_menu=None, badge=None, tooltip=None, tile_imgs=None):
        self.app, self.command, self.text, self.on_menu = app, command, title, on_menu
        self.enabled, self.active, self.hover, self.pressing = True, False, False, False
        self.overlays, self.icon, self.icons, self.tile_imgs = overlays, icon, icons, tile_imgs
        self.tooltip = tooltip
        self.y, self.rh = y, rh
        self._hold_id = self._hold_fired = None
        c, tag, u = app.cv, 'r%d' % id(self), app.u
        self.iid = c.create_image(x, y, anchor='nw', image=overlays[0], tags=(tag,))
        self.tile_iid = None
        if tile_imgs is not None:
            tsz = u(30)
            self.tile_iid = c.create_image(x + pad, y + (rh - tsz) / 2, anchor='nw', image=tile_imgs['normal'], tags=(tag,))
            icon_x = x + pad + (tsz - u(18)) / 2
            text_x = x + pad + tsz + u(10)
        else:
            icon_x = x + pad
            text_x = x + u(40)
        self.icon_iid = c.create_image(icon_x, y + (rh - u(18)) / 2, anchor='nw', image=icons['dim'][icon], tags=(tag,))
        if note:
            tp = u(8) if top_pad is None else top_pad
            ng = u(2) if note_gap is None else note_gap
            self.tid = c.create_text(text_x, y + tp, anchor='nw', text=title, fill=TEXT, font=app.f(13), tags=(tag,))
            self.nid = c.create_text(text_x, y + tp + app.f(13).metrics('linespace') + ng, anchor='nw', fill=DIM,
                                     font=app.f(10.5), tags=(tag,))
            c.itemconfig(self.nid, text=app._fit(note, app.f(10.5), w - (text_x - x) - pad))
        else:
            self.tid = c.create_text(text_x, y + rh / 2, anchor='w', text=title, fill=TEXT, font=app.f(12.5), tags=(tag,))
            self.nid = None
        self.badge_bg_iid = self.badge_tid = self._badge_img = None
        if badge is not None:
            bw, bh = u(38), u(20)
            bx, by = x + w - pad - bw, y + (rh - bh) / 2
            self._badge_img = tk.PhotoImage(data=surface_png(bw, bh, bh / 2, bh / 2, (255, 255, 255, 18)), format='png')
            self.badge_bg_iid = c.create_image(bx, by, anchor='nw', image=self._badge_img, tags=(tag,))
            self.badge_tid = c.create_text(bx + bw / 2, by + bh / 2, text=badge, fill=DIM, font=app.f(9.5), tags=(tag,))
        self._cbs = (self._down, self._up, self._enter, self._leave, self._right_click)  # Tk 对回调只持弱引用，自己留一份
        c.tag_bind(tag, '<ButtonPress-1>', self._down)
        c.tag_bind(tag, '<ButtonRelease-1>', self._up)
        c.tag_bind(tag, '<Enter>', self._enter)
        c.tag_bind(tag, '<Leave>', self._leave)
        if on_menu is not None:
            c.tag_bind(tag, '<Button-3>', self._right_click)

    def _show(self):
        # 有事情在进行时：其他几行退到后面去；正在进行的那一行亮出来，但它也点不动，所以不给悬停/按下的反馈
        dim, live = not self.enabled and not self.active, self.enabled
        if dim:
            level = 0
        elif self.active:
            level = (34 if self.pressing else 22 if self.hover else 12) if live else 12
        else:
            level = (32 if self.pressing else 20 if self.hover else 0) if live else 0
        c = self.app.cv
        c.itemconfig(self.iid, image=self.overlays[level])
        if self.tile_iid is not None and self.tile_imgs is not None:
            tk_key = 'active' if self.active else 'dim' if dim else 'hover' if (live and self.hover) else 'normal'
            c.itemconfig(self.tile_iid, image=self.tile_imgs[tk_key])
        c.itemconfig(self.icon_iid, image=self.icons['accent' if self.active else 'dimmer' if dim
                                                   else 'text' if live and self.hover else 'dim'][self.icon])
        c.itemconfig(self.tid, fill=DIMMER if dim else (TEXT if (self.active or (live and self.hover)) else TEXT_HEADING))
        if self.nid is not None:
            c.itemconfig(self.nid, fill=DIMMER if dim else DIM)
        if self.badge_tid is not None:
            c.itemconfig(self.badge_tid, fill=DIMMER if dim else (TEXT if self.active else TEXT_PILL))

    def set_badge(self, text):
        if self.badge_tid is not None:
            self.app.cv.itemconfig(self.badge_tid, text=text)

    def _cancel_hold(self):
        if self._hold_id is not None:
            try:
                self.app.root.after_cancel(self._hold_id)
            except Exception:
                pass
            self._hold_id = None

    def _fire_hold(self, e):
        self._hold_id = None
        if self.on_menu is not None and not self.app.dragging:
            self._hold_fired = True
            self.pressing = False
            self._show()
            self.app.tooltip.hide()
            self.on_menu(e)

    def _right_click(self, e):
        if self.on_menu is not None:
            self._cancel_hold()
            self.app.tooltip.hide()
            self.on_menu(e)
            return 'break'

    def _down(self, e):
        self.app.tooltip.hide()
        if self.enabled:
            self.pressing = True
            self._hold_fired = False
            self._show()
            if self.on_menu is not None:
                self._cancel_hold()
                self._hold_id = self.app.root.after(400, lambda ev=e: self._fire_hold(ev))

    def _up(self, _e):
        self._cancel_hold()
        if self._hold_fired:
            self._hold_fired = False
            return
        if not self.enabled:
            return
        self.pressing = False
        self._show()
        if not self.app.dragging and self.command:  # 是在拖动遥控器，不是在点这一行
            self.command()

    def _enter(self, _e):
        if self.enabled:
            self.hover = True
            self._show()
        if self.tooltip is not None:
            self.app.tooltip.schedule(self.tooltip, self.y, self.rh)

    def _leave(self, _e):
        self._cancel_hold()
        self.hover = self.pressing = False
        self.app.tooltip.hide()
        self._show()

    def state(self, spec=None):
        if spec is None:
            return 'normal' if self.enabled else 'disabled'
        self.enabled = '!disabled' in spec
        self._show()

    def set_active(self, flag):
        self.active = flag
        self._show()

    def cget(self, what):
        return self.text if what == 'text' else None

    def invoke(self):
        if self.enabled and self.command:
            self.command()


class App:
    def __init__(self, root, base_args=None, video=None):
        self.root = root
        self.q = queue.Queue()
        self.stream = GuiStream(self.q)
        sys.stdout = sys.stderr = self.stream
        self.base = dict(vars(base_args)) if base_args else dict(DEFAULT_ARGS)
        self.worker = None
        self.active = False
        self.muted = True
        self._tv_muted = False
        self._closing = False
        self._waited = 0.0
        self.controls, self.sources, self.log_lines = [], [], []
        self.mirroring = False  # 是否正在镜像电视屏幕
        self.mirror = None      # 镜像工具（scrcpy）的进程
        self.mirror_stop = False  # 点过"停止"：镜像进程一报上来就收掉
        self.mirror_tv = None   # 镜像时管的那台电视（读真实音量、发音量/静音按键用）
        self.casting = False    # 是否正在把电脑画面+声音投到电视（复制屏 / 扩展屏）
        self.cast_session = None
        self.cast_tv = None
        self.cast_stop = False
        self.power_armed = False  # 「关机」被点了一下、正等着第二下确认
        self.powered_off = False  # 已经向电视发出过关机指令
        self._power_at, self._power_timer = 0.0, None
        self.adb_used = False   # 是否启动过调试工具的后台服务（退出时要收掉）
        self._vol, self._on = None, False
        self.dragging, self._drag = False, None
        self.log_win = self.log_text = None
        self.settings_win = self.banner_win = self.connect_win = self.cast_win = None
        self._settings_scan_cb = self._settings_probe_cb = self._banner_cb = None
        self._conn_scan_cb = self._conn_probe_cb = None
        self._pending_video = None
        self.nav_open = False
        self.nav_keys = []
        self.pause_timer_at = None
        self.pause_after_ep = False
        self.power_timer_at = None
        self.power_after_ep = False
        self._power_warned = False
        self._raw_status = ''
        self._fonts, self._imgs = {}, {}  # 图片要自己留一份引用，Tk 只持弱引用，否则会被回收成空白
        self.active_row = None   # 分组列表里正在进行的那一行（0 投播 / 1 电视镜像 / 2 电脑投屏）
        self._stop_evt = threading.Event()
        self._live_frost = False
        self._frost_lock = threading.Lock()
        self._frost_geom = None
        self._frost_pending = None
        self._frost_dirty = threading.Event()
        self._frost_after_id = None
        self._frost_thread = None
        self._frost_flush_cb = self._flush_live_frost
        self._mirror_keys = tvsync.KeyDispatcher()
        root.withdraw()                    # 先不显示：要等磨砂底图做好
        root.title('电视遥控')
        root.overrideredirect(True)        # 不要系统的标题栏和边框
        root.attributes('-topmost', True)  # 小遥控器浮在最上面
        root.attributes('-transparentcolor', KEY)
        self.s = root.winfo_fpixels('1i') / 96
        self.u = lambda v: round(v * self.s)  # 逻辑像素 → 实际像素
        self.tooltip = _Tooltip(self)
        self._build()
        self._bind_keys()
        self._place()
        root.protocol('WM_DELETE_WINDOW', self.close)
        threading.Thread(target=self._volume_loop, daemon=True).start()
        # Tk 只弱引用"方法"型的回调，必须自己留一个引用，否则下一次触发时会报"命令名无效"
        self._poll_cb, self._wait_cb, self._power_cb = self.poll, self._wait_end, self._disarm_power
        self._poll_id = self.root.after(150, self._poll_cb)
        if video:  # 把视频拖到启动图标上：直接开始推送
            self.root.after(200, lambda: self.start(video))

    # ---------- 界面 ----------
    def f(self, size, bold=False):
        """按"逻辑像素 × 缩放"取字体（负数表示用像素而不是磅，高分屏上才清晰）。"""
        key = (size, bold)
        if key not in self._fonts:
            self._fonts[key] = font.Font(root=self.root, family=FAMILY, size=-round(size * self.s),
                                         weight='bold' if bold else 'normal')
        return self._fonts[key]

    def _fit(self, text, fnt, maxw):
        """一行放不下就在末尾加省略号。"""
        if fnt.measure(text) <= maxw:
            return text
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if fnt.measure(text[:mid] + '…') <= maxw:
                lo = mid
            else:
                hi = mid - 1
        return text[:lo] + '…'

    def _wrap(self, text, fnt, maxw, lines=2):
        """逐字折行，最多 lines 行，放不下加省略号。"""
        out, cur = [], ''
        for ch in text:
            if cur and fnt.measure(cur + ch) > maxw:
                out.append(cur)
                cur = ch
                if len(out) == lines:
                    return '\n'.join(out[:-1] + [self._fit(out[-1] + text[len(''.join(out)):], fnt, maxw)])
            else:
                cur += ch
        return '\n'.join(out + [cur])

    def _key(self, x, y, w, h, r, text, command, style, fnt=None, session=True, **kw):
        k = Key(self, x, y, w, h, r, text, command, style, fnt, **kw)
        (self.controls if session else self.sources).append(k)
        return k

    def _deck_icon_set(self, kind, px, disabled_rgb=None):
        return {
            'normal': tk.PhotoImage(data=icon_png(kind, px, _rgb(TEXT)), format='png'),
            'pressed': tk.PhotoImage(data=icon_png(kind, px, (255, 255, 255)), format='png'),
            'disabled': tk.PhotoImage(data=icon_png(kind, px, disabled_rgb or _rgb(DIMMER)), format='png'),
        }

    def _build(self):
        s, u, W = self.s, (lambda v: round(v * s)), None
        W = u(300)
        side, inner = u(18), u(300) - u(36)
        self.W, self.radius = W, u(18)  # v3.1 Windows 浮窗统一圆角 --r-window: 18px
        self.inner = inner
        cv = self.cv = tk.Canvas(self.root, highlightthickness=0, bg=KEY)
        cv.pack()
        # 底图先各占一个位置（液态玻璃底图在最底层，蒙版紧挨着它），布局算完后再换成真正的图
        tiny = tk.PhotoImage(data=surface_png(4, 4, 2, 2, (3, 3, 3, 255)), format='png')
        self.frost = self.mask = tiny
        self.frost_iid = cv.create_image(0, 0, anchor='nw', image=tiny)
        self.mask_iid = cv.create_image(0, 0, anchor='nw', image=tiny)
        self.mode, self.status, self.vol = _Field(self._set_mode), _Field(self._set_status), _Field(self._set_vol)
        self._mode_text = self._status_text = self._vol_text = None

        y = u(12)
        cv.create_text(side, y, anchor='nw', text='电视遥控', fill=TEXT, font=self.f(15, True), tags=('body',))
        row = u(24)
        self.close_key = Key(self, W - side - row, y - u(1), row, row, row / 2, '×', self.close, 'ghost', self.f(12))
        self.help_key = Key(self, self.close_key.x - u(4) - u(38), y - u(1), u(38), row, row / 2, '说明',
                            self.open_log, 'ghost', self.f(10.5))
        tip_power = (
            '电视关机（两下防误触 / 定时关机）',
            '左键连按两下发送电源待机指令；右键或长按 0.4 秒可设定倒计时 / 本集播完后自动关机。',
            lambda: (self._timer_summary() if (self.power_timer_at is not None or self.power_after_ep)
                     else '未设定时关机 · 右键/长按可设')
        )
        self.power_key = Key(self, self.help_key.x - u(4) - u(50), y - u(1), u(50), row, row / 2, '关机',
                             self.power_press, 'ghost', self.f(10.5), on_menu=self._show_power_menu,
                             tooltip=tip_power, allow_menu_disabled=True, dot_color=QUOTA_CRIT)
        self.connect_btn = Key(self, self.power_key.x - u(4) - u(44), y - u(1), u(44), row, row / 2, '连接',
                               self.open_connector, 'ghost', self.f(10.5))
        y += self.f(15, True).metrics('linespace') + u(8)

        # 状态：第一行（粗体）是在做什么，第二行（细体）是进度/就绪说明
        self.mode_f, self.status_f = self.f(12.5, True), self.f(10.5)
        self.mode_tid = cv.create_text(side, y, anchor='nw', fill=TEXT, font=self.mode_f, justify='left', tags=('body',))
        y += self.mode_f.metrics('linespace') * 2 + u(2)
        self.status_tid = cv.create_text(side, y, anchor='nw', fill=DIM, font=self.status_f, tags=('body',))
        y += self.status_f.metrics('linespace') + u(6)

        # 按需显示的纯平语义定时胶囊条（设了定时才展开这 28px）
        self._timer_bar_open = False
        self._timer_bar_h = u(28)
        self._timer_bar_y = y
        pill_h = u(22)
        pill_w = (inner - u(6)) // 2
        self._timer_pill_w = pill_w
        self._imgs['pill_pause'] = tk.PhotoImage(
            data=surface_png(pill_w, pill_h, pill_h / 2, pill_h / 2, (0xFF, 0xCC, 0x00, 26)),
            format='png',
        )
        self._imgs['pill_power'] = tk.PhotoImage(
            data=surface_png(pill_w, pill_h, pill_h / 2, pill_h / 2, (0xFF, 0x45, 0x3A, 26)),
            format='png',
        )
        self._pause_pill = (
            cv.create_image(side, y, anchor='nw', image=self._imgs['pill_pause'], state='hidden', tags=('ptimer',)),
            cv.create_text(side + u(10), y + pill_h / 2, anchor='w', fill=QUOTA_WARN, font=self.f(9.5), text='',
                           state='hidden', tags=('ptimer_lbl',)),
            cv.create_text(side + pill_w - u(9), y + pill_h / 2, anchor='e', fill=QUOTA_WARN, font=self.f(10.5, True),
                           text='×', state='hidden', tags=('ptimer_cls',)),
        )
        px2 = side + pill_w + u(6)
        self._power_pill = (
            cv.create_image(px2, y, anchor='nw', image=self._imgs['pill_power'], state='hidden', tags=('wtimer',)),
            cv.create_text(px2 + u(10), y + pill_h / 2, anchor='w', fill=QUOTA_CRIT, font=self.f(9.5), text='',
                           state='hidden', tags=('wtimer_lbl',)),
            cv.create_text(px2 + pill_w - u(9), y + pill_h / 2, anchor='e', fill=QUOTA_CRIT, font=self.f(10.5, True),
                           text='×', state='hidden', tags=('wtimer_cls',)),
        )
        cv.tag_bind('ptimer_lbl', '<ButtonRelease-1>', lambda e: None if self.dragging else self._show_pause_menu(e))
        cv.tag_bind('ptimer_cls', '<ButtonRelease-1>', lambda _e: None if self.dragging else self.cancel_pause_timer())
        cv.tag_bind('wtimer_lbl', '<ButtonRelease-1>', lambda e: None if self.dragging else self._show_power_menu(e))
        cv.tag_bind('wtimer_cls', '<ButtonRelease-1>', lambda _e: None if self.dragging else self.cancel_power_timer())
        self._below_timer_start_iid = cv.find_all()[-1] + 1
        y += u(2)

        # 现代极简播控舱：上排 快退10秒 / 暂停继续 / 快进10秒；下排 静音 / 音量− / 6px 分段进度条 / 音量＋
        gap = u(7)
        h1, h2 = u(46), u(38)
        w_seek = u(54)
        w_pause = inner - w_seek * 2 - gap * 2
        ico_sz = u(19)
        self._deck_icons = {
            'seek_back': self._deck_icon_set('seek_back', ico_sz),
            'seek_fwd': self._deck_icon_set('seek_fwd', ico_sz),
            'play_pause': self._deck_icon_set('play_pause', u(20), disabled_rgb=_rgb(DIMMER)),
            'vol_up': self._deck_icon_set('vol_up', u(18)),
            'vol_down': self._deck_icon_set('vol_down', u(18)),
        }
        self._mute_icons = {
            'normal': self._deck_icon_set('vol_on', u(18)),
            'muted': self._deck_icon_set('vol_mute', u(18)),
        }

        tip_back = (
            '快退 10 秒',
            '让电视与电脑同步小窗一起回退 10 秒，小窗自动等待电视缓冲后锁步续播。',
            lambda: '播放视频中可用（方向键 ←）' if (self.active and not self.mirroring) else '仅在「投播」期间可用'
        )
        tip_pause = (
            '暂停 / 继续（带定时）',
            '切换播放或暂停；右键或长按 0.4 秒可设定分钟倒计时 / 本集播完后自动暂停（右上亮琥珀点）。',
            lambda: self._timer_summary() or ('运行中（空格键）' if self.active else '空闲 · 右键/长按可设睡前定时暂停')
        )
        tip_fwd = (
            '快进 10 秒',
            '让电视与电脑同步小窗一起快进 10 秒，跳过片头或冗余片段。',
            lambda: '播放视频中可用（方向键 →）' if (self.active and not self.mirroring) else '仅在「投播」期间可用'
        )
        tip_mute = (
            '电视静音 / 取消静音',
            '一键切换电视静音状态；静音时图标自动切为带叉喇叭并亮语义红光。',
            lambda: ('未启动模式' if not self._on else ('当前：已静音（再点一下取消）' if self._tv_muted
                     else '当前：声音开启（音量 %s）' % (self._vol if self._vol is not None else '—')))
        )
        tip_vdown = (
            '电视音量减（−5）',
            '通过电视原生按键服务调低音量；音量为 0 时自动灰显防误触。',
            lambda: '音量 %s（方向键 ↓）' % (self._vol if self._vol is not None else '—') if self._on else '启动任一模式后可用'
        )
        tip_vup = (
            '电视音量加（+5）',
            '通过电视原生按键服务调高音量，全模式下都可用（按一次恢复静音）。',
            lambda: '音量 %s（方向键 ↑）' % (self._vol if self._vol is not None else '—') if self._on else '启动任一模式后可用'
        )

        self.seek_back_key = Key(self, side, y, w_seek, h1, u(14), '10 秒 ←', lambda: self.send('LEFT'),
                                 style='pad', icon_images=self._deck_icons['seek_back'], sub_text='10',
                                 sub_font=self.f(7.0, True), tooltip=tip_back)
        self.pause_key = Key(self, side + w_seek + gap, y, w_pause, h1, u(14), '暂停\n继续',
                             lambda: self.send(' '), style='primary',
                             icon_images=self._deck_icons['play_pause'], on_menu=self._show_pause_menu,
                             tooltip=tip_pause, allow_menu_disabled=True, dot_color=QUOTA_WARN)
        self.seek_fwd_key = Key(self, side + w_seek + gap + w_pause + gap, y, w_seek, h1, u(14), '→ 10 秒',
                                lambda: self.send('RIGHT'), style='pad',
                                icon_images=self._deck_icons['seek_fwd'], sub_text='10',
                                sub_font=self.f(7.0, True), tooltip=tip_fwd)

        y2 = y + h1 + gap
        w_btn = u(44)
        w_meter = inner - w_btn * 3 - gap * 3
        self.mute_key = Key(self, side, y2, w_btn, h2, u(12), '静音', lambda: self.send('M'),
                            style='pad', icon_images=self._mute_icons['normal'], tooltip=tip_mute)
        self.vol_down_key = Key(self, side + w_btn + gap, y2, w_btn, h2, u(12), '音量\n－',
                                lambda: self.send('DOWN'), style='pad',
                                icon_images=self._deck_icons['vol_down'], tooltip=tip_vdown)
        mx = side + (w_btn + gap) * 2
        self._imgs['vol_capsule'] = tk.PhotoImage(
            data=surface_png(w_meter, h2, u(12), u(12), (255, 255, 255, 19),
                             top_hl=(255, 255, 255, 31), bot_hl=(255, 255, 255, 13)),
            format='png',
        )
        cv.create_image(mx, y2, anchor='nw', image=self._imgs['vol_capsule'], tags=('body',))
        bar_x0, bar_x1 = mx + u(10), mx + w_meter - u(38)
        bar_y = y2 + h2 / 2
        bar_h = max(4, u(6))
        bar_w = max(u(16), bar_x1 - bar_x0)
        self._vol_bar_geom = (bar_x0, bar_y, bar_w)
        self._vol_bar_h = bar_h
        self._vol_bar_cache = None
        self._vol_track_img = tk.PhotoImage(
            data=surface_png(bar_w, bar_h, bar_h / 2, bar_h / 2, (255, 255, 255, 46)),
            format='png',
        )
        self._vol_rest_img = self._vol_fill_img = None
        self._vol_track_iid = cv.create_image(bar_x0, bar_y - bar_h / 2, anchor='nw',
                                              image=self._vol_track_img, tags=('body',))
        self._vol_rest_iid = cv.create_image(bar_x0, bar_y - bar_h / 2, anchor='nw',
                                             image=self._vol_track_img, state='hidden', tags=('body',))
        self._vol_fill_iid = cv.create_image(bar_x0, bar_y - bar_h / 2, anchor='nw',
                                             image=self._vol_track_img, state='hidden', tags=('body',))
        self.vol_tid = cv.create_text(mx + w_meter - u(9), bar_y, anchor='e', fill=TEXT,
                                      font=self.f(11.5, True), text='—', tags=('body',))
        self.vol_up_key = Key(self, mx + w_meter + gap, y2, w_btn, h2, u(12), '音量\n＋',
                              lambda: self.send('UP'), style='pad',
                              icon_images=self._deck_icons['vol_up'], tooltip=tip_vup)
        self.controls = [self.pause_key, self.vol_up_key, self.vol_down_key,
                         self.seek_back_key, self.seek_fwd_key, self.mute_key]
        self.volume_keys = (self.vol_up_key, self.vol_down_key, self.mute_key)  # 镜像/投屏时也照常可用的三个键
        y = y2 + h2 + u(8)

        # 后台自动对齐状态 + 小窗声音开关
        row = u(26)
        dsz = u(6)
        self.sync_dot_iid = cv.create_oval(side, y + (row - dsz) / 2, side + dsz, y + (row + dsz) / 2,
                                           fill=TRACK_COLOR, width=0, tags=('body',))
        self.sync_badge_tid = cv.create_text(side + dsz + u(6), y + row / 2, anchor='w', fill=DIM,
                                             font=self.f(10.5), text='后台自动对齐', tags=('body',))
        kw2 = u(90)
        self.sound_btn = self._key(W - side - kw2, y, kw2, row, row / 2, '小窗声音：关', self.toggle_sound,
                                   'ghost', self.f(10.5))
        y += row + u(8)

        # 3 个极简模式入口：v3.1 白阶玻璃卡（white 7.5%、r=14、无内部分割线、仅亮度区分层级）
        rh = u(44)
        pad, gr = u(12), u(14)
        gw, gh = inner, rh * 3
        white = (255, 255, 255)
        self._imgs['group'] = tk.PhotoImage(
            data=group_png(gw, gh, gr, rh, (255, 255, 255, 19), None,
                           pad + u(40), gw - pad, (255, 255, 255, 0),
                           top_hl=(255, 255, 255, 31), bot_hl=(255, 255, 255, 13)),
            format='png',
        )
        cv.create_image(side, y, anchor='nw', image=self._imgs['group'], tags=('body',))
        self.icons = {name: {kind: tk.PhotoImage(data=icon_png(kind, u(18), _rgb(color)), format='png')
                             for kind in ('play', 'mirror', 'cast')}
                      for name, color in (('dim', DIM), ('text', TEXT), ('accent', ACCENT), ('dimmer', DIMMER))}
        tsz = u(30)
        self._tile_imgs = {
            'normal': tk.PhotoImage(data=surface_png(tsz, tsz, u(9), u(9), (255, 255, 255, 19),
                                                     top_hl=(255, 255, 255, 31), bot_hl=(255, 255, 255, 13)), format='png'),
            'hover': tk.PhotoImage(data=surface_png(tsz, tsz, u(9), u(9), (255, 255, 255, 41),
                                                    top_hl=(255, 255, 255, 64), bot_hl=(255, 255, 255, 22)), format='png'),
            'active': tk.PhotoImage(data=surface_png(tsz, tsz, u(9), u(9), (255, 255, 255, 56),
                                                     top_hl=(255, 255, 255, 76), bot_hl=(255, 255, 255, 26)), format='png'),
            'dim': tk.PhotoImage(data=surface_png(tsz, tsz, u(9), u(9), (255, 255, 255, 10)), format='png'),
        }
        self.list_top, self.row_h, self.side = y, rh, side

        cfg0 = tvsync.load_cfg()
        cast_badge = '扩展' if cfg0.get('cast_mode', 'duplicate') == 'extend' else '复制'
        tip_play = (
            '投播（选电脑本地视频）',
            '选取电脑硬盘里的视频推送给电视无损播放，并在电脑开同步小窗后台自动对齐跟播；支持同目录上/下集切换与断点续播。',
            lambda: '正在播放，点此可直接无缝换片' if self.active_row == 0 else (
                '需先停止当前模式' if self._on else '空闲就绪 · 点击选取视频文件')
        )
        tip_mirror = (
            '电视镜像（电视画面 → 电脑小窗）',
            '把电视桌面、自带 App、直播或机顶盒画面实时镜像到电脑小窗（需开启 USB 调试）。开启后将解锁底部「电视键▾」。',
            lambda: '镜像中 · 底部「电视键▾」已解锁' if self.active_row == 1 else (
                '需先停止当前模式' if self._on else '空闲就绪 · 开启后可解锁底部「电视键」')
        )
        tip_cast = (
            '电脑投屏（电脑画面 + 声音 → 电视）',
            '将电脑桌面画面与系统声音实时送到电视；支持免驱「完全复制」与「VDD 扩展屏」（停止时自动恢复单屏）。右键可快捷切换模式。',
            lambda: '投屏进行中' if self.active_row == 2 else (
                '需先停止当前模式' if self._on else '右键或长按 0.4 秒可快捷切复制 / 扩展屏')
        )

        items = (
            ('投播', 'play', self.choose_video, None, None, tip_play),
            ('电视镜像', 'mirror', self.start_mirror, None, None, tip_mirror),
            ('电脑投屏', 'cast', self.open_cast_panel, self._show_cast_menu, cast_badge, tip_cast),
        )
        alpha_map = {0: 0, 12: 56, 20: 41, 22: 56, 32: 51, 34: 64}
        for i, (title, kind, cmd, menu_cb, badge_txt, tip_spec) in enumerate(items):
            hh = rh
            overlays = {lvl: tk.PhotoImage(data=surface_png(gw, hh, gr if i == 0 else 0,
                                                            gr if i == len(items) - 1 else 0, white + (a,)),
                                           format='png') for lvl, a in alpha_map.items()}
            self.sources.append(Row(self, overlays, self.icons, side, y + i * rh, gw, rh, pad, title, None, kind, cmd,
                                    on_menu=menu_cb, badge=badge_txt, tooltip=tip_spec, tile_imgs=self._tile_imgs))
        self.cast_row = self.sources[2]
        pb_w, pb_h = u(40), u(20)
        pb_x = side + gw - pad - u(38) - u(5) - pb_w
        pb_y = self.cast_row.y + (rh - pb_h) / 2
        tip_perf = (
            '性能模式（1080p60 / 4K60 HEVC 开关）',
            '开启后自动优先使用 DXGI 零拷贝抓屏 + GPU 硬件编码（NVENC/QSV/AMF），把画质与帧率拉满；若电视/显卡不支持会自动回落兼容方案。',
            lambda: ('已开启：%s' % tvsync_cast.CAST_PRESETS.get(
                tvsync.load_cfg().get('cast_preset', 'smooth'), {}).get('label', '性能 (1080p60)'))
            if self._is_cast_perf() else '未开启 · 点击一键切到「性能 (1080p60)」'
        )
        self.perf_btn = Key(self, pb_x, pb_y, pb_w, pb_h, pb_h / 2, '性能',
                            self.toggle_cast_perf, 'ghost', self.f(9.5), tooltip=tip_perf)
        self._sync_perf_btn()
        self._imgs['bar'] = tk.PhotoImage(data=shape_png(u(3), u(18), u(1.5), _rgb(ACCENT), _rgb(ACCENT)), format='png')
        self.bar_iid = cv.create_image(side + u(5), y, anchor='nw', image=self._imgs['bar'], state='hidden')
        y += gh + u(7)

        # 停止：白阶玻璃全胶囊（border: 0 + 微高光）、启用危险红 / 禁用中性灰
        sh = u(30)
        stop_imgs = {
            'normal': tk.PhotoImage(data=surface_png(inner, sh, sh / 2, sh / 2, (255, 255, 255, 19),
                                                     top_hl=(255, 255, 255, 31), bot_hl=(255, 255, 255, 13)), format='png'),
            'pressed': tk.PhotoImage(data=surface_png(inner, sh, sh / 2, sh / 2, (255, 255, 255, 41),
                                                      top_hl=(255, 255, 255, 56), bot_hl=(255, 255, 255, 22)), format='png'),
            'disabled': tk.PhotoImage(data=surface_png(inner, sh, sh / 2, sh / 2, (255, 255, 255, 10)), format='png'),
        }
        self.stop_btn = Key(self, side, y, inner, sh, sh / 2, '■  停止并结束', self.stop, fnt=self.f(12),
                            images=stop_imgs, fills={'normal': RED, 'pressed': RED_LIGHT, 'disabled': RED_DIM})
        self.controls.append(self.stop_btn)
        y += sh + u(8)

        # 紧凑工具行：上集 / 下集 / 弹幕 / 电视键抽屉（仅电视镜像时解锁）/ 设置
        th, tgap = u(25), u(5)
        tw = (inner - tgap * 4) / 5
        tiny_f = self.f(9.5)
        tip_nav = (
            '电视键（系统遥控器）',
            '向电视发送返回、主页、菜单、信号源及方向确认键。仅在开启「电视镜像」能看到电视系统界面时解锁，避免看不到画面时盲操。',
            lambda: ('已解锁 · 点击%s系统遥控键' % ('收起' if self.nav_open else '展开')) if self.mirroring
                     else '当前已锁定 · 请先启动上方「电视镜像」再使用'
        )
        self.prev_btn = Key(self, side, y, tw, th, th / 2, '上集', lambda: self.step_episode(-1), 'ghost', tiny_f)
        self.next_btn = Key(self, side + tw + tgap, y, tw, th, th / 2, '下集', lambda: self.step_episode(1),
                            'ghost', tiny_f)
        self.banner_btn = Key(self, side + (tw + tgap) * 2, y, tw, th, th / 2, '弹幕', self.open_banner,
                              'ghost', tiny_f)
        self.nav_btn = Key(self, side + (tw + tgap) * 3, y, tw, th, th / 2, '电视键▾', self.toggle_nav_panel,
                           'ghost', tiny_f, tooltip=tip_nav)
        self.settings_btn = Key(self, side + (tw + tgap) * 4, y, tw, th, th / 2, '设置', self.open_settings,
                                'ghost', tiny_f)
        y += th + u(8)

        # 可折叠电视系统导航键抽屉（默认收起）
        self.nav_y = y
        nw4 = (inner - tgap * 3) / 4
        nh = u(24)
        for idx, (label, act) in enumerate((('返回', 'BACK'), ('主页', 'HOME'), ('菜单', 'MENU'), ('信号源', 'SOURCE'))):
            nk = Key(self, side + idx * (nw4 + tgap), y, nw4, nh, nh / 2, label,
                     lambda a=act: self.send_tv_nav(a), 'plain', tiny_f)
            nk.set_visible(False)
            self.nav_keys.append(nk)
        y_dir = y + nh + u(6)
        nd, ng = u(42), u(5)
        dcx = W / 2
        for kx, ky, label, act in ((dcx, y_dir, '↑', 'UP'),
                                   (dcx - nd - ng, y_dir + u(26), '←', 'LEFT'),
                                   (dcx, y_dir + u(26), '确定', 'OK'),
                                   (dcx + nd + ng, y_dir + u(26), '→', 'RIGHT'),
                                   (dcx, y_dir + u(52), '↓', 'DOWN')):
            nk = Key(self, kx - nd / 2, ky, nd, u(23), u(11.5), label,
                     lambda a=act: self.send_tv_nav(a), 'pad', tiny_f)
            nk.set_visible(False)
            self.nav_keys.append(nk)
        nav_bottom = y_dir + u(52) + u(23) + u(8)

        # 最下面一行：最新一条消息，点一下打开完整的说明和消息记录
        self.msg_f = self.f(10)
        self._footer_y_collapsed = y
        self._footer_y_expanded = nav_bottom
        self.msg_tid = cv.create_text(side, y, anchor='nw', fill=DIMMER, font=self.msg_f, tags=('footer',))
        self.all_msg_tid = cv.create_text(W - side, y, anchor='ne', fill=DIM, font=self.msg_f, text='全部消息 ›',
                                          tags=('footer',))
        cv.tag_bind('footer', '<ButtonRelease-1>', lambda _e: self.open_log())
        tail_h = self.msg_f.metrics('linespace') + u(12)
        self.H_collapsed = self._footer_y_collapsed + tail_h
        self.H_expanded = self._footer_y_expanded + tail_h
        self.H = self.H_collapsed
        cv.config(width=W, height=self.H)
        # 兜底底图：v3.1 经典深色实体底色 #030303（减少透明度或抓屏失败回落）
        self.frost = tk.PhotoImage(data=surface_png(W, self.H, self.radius, self.radius, (3, 3, 3, 255)),
                                   format='png')
        cv.itemconfig(self.frost_iid, image=self.frost)
        # 蒙版：圆角外透明，四周一圈细线（见 mask_png）
        self.mask = tk.PhotoImage(data=mask_png(W, self.H, self.radius), format='png')
        cv.itemconfig(self.mask_iid, image=self.mask)
        cv.bind('<ButtonPress-1>', self._drag_press, add='+')
        cv.bind('<B1-Motion>', self._drag_motion)
        cv.bind('<ButtonRelease-1>', self._drag_release, add='+')
        self._drag_cbs = (self._drag_press, self._drag_motion, self._drag_release)
        self._frost_cb = self._refresh_frost
        self._set_mode('还没有开始：在下面选一件事。')
        self._set_status('')
        self._log('— 遥控器已就绪。')
        self._busy(False)

    def _drag_press(self, e):  # 按住遥控器任何地方拖动，都能把它挪位置
        self.tooltip.hide()
        self._drag = (e.x_root - self.root.winfo_rootx(), e.y_root - self.root.winfo_rooty())
        self.dragging = False

    def _drag_motion(self, e):
        if not self._drag:
            return
        nx, ny = e.x_root - self._drag[0], e.y_root - self._drag[1]
        if not self.dragging and (abs(nx - self.root.winfo_rootx()) < 4 and abs(ny - self.root.winfo_rooty()) < 4):
            return
        self.dragging = True
        self.root.geometry('+%d+%d' % (nx, ny))
        if self._live_frost:
            with self._frost_lock:
                self._frost_geom = (nx, ny, self.W, self.H)
            self._frost_dirty.set()

    def _drag_release(self, _e):
        moved, self._drag = self.dragging, None
        self.dragging = False
        if moved:
            x, y = self.root.winfo_rootx(), self.root.winfo_rooty()
            if self._live_frost:
                with self._frost_lock:
                    self._frost_geom = (x, y, self.W, self.H)
                self._frost_dirty.set()
                try:
                    tvsync.atomic_write_json(GUI_JSON, {'x': x, 'y': y})
                except OSError:
                    pass
            else:
                self.root.after(60, self._frost_cb)  # 旧系统回落：等窗口落到新位置再静态重抓

    def _set_mode(self, text):
        if text == self._mode_text:
            return
        self._mode_text = text
        self.cv.itemconfig(self.mode_tid, text=self._wrap(text, self.mode_f, self.inner))

    def _set_status(self, text):
        if text == self._status_text:
            return
        self._status_text = text
        self.cv.itemconfig(self.status_tid, text=self._fit(text, self.status_f, self.inner))

    def _set_vol(self, text):
        if text == self._vol_text:
            return
        self._vol_text = text
        self.cv.itemconfig(self.vol_tid, text=text)

    def _place(self):  # 小窗固定在屏幕左上 (40,60)、480x270；遥控器放在它右边，放不下就放下面
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        bounds = _virtual_screen_bounds(self.root)
        x, y = (544, 60) if 544 + self.W <= sw else (40, 350)
        try:
            with open(GUI_JSON, encoding='utf-8') as f:
                saved = json.load(f)
            sx, sy = int(saved['x']), int(saved['y'])
            if _valid_window_pos(sx, sy, self.W, self.H, bounds):
                x, y = sx, sy
        except Exception:
            pass
        self.root.geometry('%dx%d+%d+%d' % (self.W, self.H, x, y))
        self.root.update_idletasks()
        self._live_frost = set_capture_excluded(self.root, True)
        self._refresh_frost(x, y)  # 窗口这时还藏着，先同步渲染第一帧底图
        self.root.deiconify()
        if self._live_frost:
            self._start_live_frost()

    def _start_live_frost(self):
        if self._frost_thread is not None and self._frost_thread.is_alive():
            return
        self._frost_thread = threading.Thread(target=self._live_frost_loop, daemon=True)
        self._frost_thread.start()
        if self._frost_after_id is None:
            self._frost_after_id = self.root.after(33, self._frost_flush_cb)

    def _live_frost_loop(self):
        """后台守护线程：自适应节拍抓取背后真实画面（变化/拖动 30fps，静止 8Hz 轻量 diff）。"""
        engine = _LiveFrost()
        last_change = time.monotonic()
        last_size = None
        try:
            while not self._stop_evt.is_set() and not self._closing:
                with self._frost_lock:
                    geom = self._frost_geom
                if geom is None:
                    self._frost_dirty.wait(0.1)
                    self._frost_dirty.clear()
                    continue
                x, y, w, h = geom
                force = (w, h) != last_size
                try:
                    ppm = engine.capture_ppm(x, y, w, h, force=force)
                except Exception:
                    ppm = None
                now = time.monotonic()
                if ppm is not None:
                    last_size = (w, h)
                    last_change = now
                    with self._frost_lock:
                        self._frost_pending = (geom, ppm)
                hot = self.dragging or (now - last_change) < 0.5
                self._frost_dirty.wait(0.033 if hot else 0.12)
                self._frost_dirty.clear()
        finally:
            engine.close()

    def _flush_live_frost(self):
        """Tk 主线程轻量消费后台生成的最新 PPM 毛玻璃帧。"""
        self._frost_after_id = None
        if self._closing or self._stop_evt.is_set():
            return
        with self._frost_lock:
            pending, self._frost_pending = self._frost_pending, None
        if pending is not None:
            (_x, _y, w, h), ppm = pending
            if (w, h) == (self.W, self.H):
                try:
                    photo = tk.PhotoImage(master=self.root, data=ppm, format='ppm')
                    self.frost = photo
                    self.cv.coords(self.frost_iid, 0, 0)
                    self.cv.itemconfig(self.frost_iid, image=photo)
                except Exception:
                    pass
        try:
            self._frost_after_id = self.root.after(33, self._frost_flush_cb)
        except Exception:
            pass

    def _refresh_frost(self, x=None, y=None):
        """刷新磨砂底图：支持 WDA_EXCLUDEFROMCAPTURE 时零闪烁直接抓，旧系统回落为藏窗重抓。"""
        if x is None:
            x, y = self.root.winfo_rootx(), self.root.winfo_rooty()
        with self._frost_lock:
            self._frost_geom = (int(x), int(y), self.W, self.H)
            self._frost_pending = None
        if self._live_frost:
            try:
                photo = frost_photo(self.root, x, y, self.W, self.H)
                self.frost = photo
                self.cv.coords(self.frost_iid, 0, 0)
                self.cv.itemconfig(self.frost_iid, image=photo)
                try:
                    tvsync.atomic_write_json(GUI_JSON, {'x': x, 'y': y})
                except OSError:
                    pass
            except Exception as e:
                self._log('— 磨砂底图生成失败（%s），改用纯色底。' % type(e).__name__)
            self._frost_dirty.set()
            return
        shown = self.root.state() != 'withdrawn'
        if shown:
            self.root.withdraw()
            self.root.update()
            time.sleep(0.04)
        try:
            photo = frost_photo(self.root, x, y, self.W, self.H)
            self.frost = photo
            self.cv.coords(self.frost_iid, 0, 0)
            self.cv.itemconfig(self.frost_iid, image=photo)
            try:
                tvsync.atomic_write_json(GUI_JSON, {'x': x, 'y': y})
            except OSError:
                pass
        except Exception as e:  # 抓屏失败不影响使用：用兜底的纯色底，并在消息里留一笔
            self._log('— 磨砂底图生成失败（%s），改用纯色底。' % type(e).__name__)
        finally:
            if shown:
                self.root.deiconify()
                self.root.update()

    def _bind_keys(self):  # 遥控器有焦点时，方向键和方括号键也管用（镜像时上下音量键照常可用）
        for key, cmd in (('<Left>', 'LEFT'), ('<Right>', 'RIGHT'), ('<Up>', 'UP'), ('<Down>', 'DOWN'),
                         ('<bracketleft>', '['), ('<bracketright>', ']'), ('<Key-0>', '0')):
            self.root.bind(key, lambda _e, c=cmd: self.send(c) if (
                self.active or (self.mirroring and c in ('UP', 'DOWN'))) else None)
        self.root.bind('<Control-o>', lambda _e: self.choose_video())

    def _log(self, line, tag=None):
        self.log_lines.append(line)
        if len(self.log_lines) > MAX_LOG_LINES:
            del self.log_lines[:-MAX_LOG_LINES]
        if line.strip():
            self.cv.itemconfig(self.msg_tid, text=self._fit(line.strip(), self.msg_f, self.inner - u(70, self.s)))
        if self.log_text is not None and self.log_text.winfo_exists():
            self.log_text.config(state='normal')
            self.log_text.insert('end', line + '\n')
            self.log_text.see('end')
            self.log_text.config(state='disabled')

    def open_log(self):
        """打开"使用说明与消息记录"窗口（已有就提到前面）。"""
        if self.log_win is not None and self.log_win.winfo_exists():
            self.log_win.lift()
            return
        win = self.log_win = tk.Toplevel(self.root)
        win.title('使用说明与消息记录  V' + tvsync.__version__)
        win.geometry('640x560')
        win.configure(bg='#0E0E10')
        scroll = tk.Scrollbar(win)
        scroll.pack(side='right', fill='y')
        text = self.log_text = tk.Text(win, wrap='word', state='disabled', relief='flat', bg='#0E0E10', fg='#FFFFFF',
                                       insertbackground='#FFFFFF', font=self.f(10.5), padx=14, pady=10,
                                       yscrollcommand=scroll.set)
        text.pack(side='left', fill='both', expand=True)
        scroll.config(command=text.yview)
        text.tag_configure('title', font=self.f(12.5, True), foreground='#FFFFFF', spacing1=6, spacing3=4)
        text.config(state='normal')
        text.insert('end', '使用方法\n', 'title')
        first = HELP.index('  1.')
        text.insert('end', HELP[first:])
        text.insert('end', '\n消息记录\n', 'title')
        for line in self.log_lines:
            text.insert('end', line + '\n')
        text.config(state='disabled')
        text.see('end')

    def _busy(self, on):
        self._on = on
        usable = on and not self.mirroring and not self.casting  # 镜像/电脑投屏时只留"停止"和电视音量/静音
        for b in self.controls:
            b.state(['!disabled'] if ((usable and b is not self.stop_btn) or (on and b in self.volume_keys))
                    else ['disabled'])
        self.stop_btn.state(['!disabled'] if on else ['disabled'])
        self.vol_down_key.state(['!disabled'] if self._vol_down_usable() else ['disabled'])
        if hasattr(self, 'nav_btn'):
            self.nav_btn.state(['!disabled'] if self.mirroring else ['disabled'])
            if self.nav_open and not self.mirroring:
                self.toggle_nav_panel(force_close=True)
        for i, b in enumerate(self.sources):  # 投播时允许直接点第一行无缝换片；其他行禁用
            allow_switch = on and self.active_row == 0 and i == 0
            b.state(['!disabled'] if (not on or allow_switch) else ['disabled'])
            b.set_active(on and i == self.active_row)
        if hasattr(self, 'perf_btn'):
            self.perf_btn.state(['disabled'] if on else ['!disabled'])
        self._show_bar()
        self._update_episode_btns()
        self.sound_btn.config(text='小窗声音：开' if not self.muted else '小窗声音：关')
        if hasattr(self, 'sync_dot_iid'):
            syncing = bool(on and self.active_row == 0)
            self.cv.itemconfig(self.sync_dot_iid, fill=STATUS_DONE if syncing else TRACK_COLOR)
            self.cv.itemconfig(self.sync_badge_tid, text='自动锁步中' if syncing else '后台自动对齐')
        self._render_vol_bar()

    def _update_episode_btns(self):
        video = tvsync.CURRENT.get('video') if (self.active and self.active_row == 0) else None
        prev_p = tvsync.neighbor_video(video, -1) if video else None
        next_p = tvsync.neighbor_video(video, 1) if video else None
        self.prev_btn.state(['!disabled'] if prev_p else ['disabled'])
        self.next_btn.state(['!disabled'] if next_p else ['disabled'])

    def step_episode(self, step):
        video = tvsync.CURRENT.get('video') if self.active else None
        target = tvsync.neighbor_video(video, step) if video else None
        if target:
            self.switch_video(target)

    def switch_video(self, path):
        """无缝换片：空闲时直接起播；运行中先优雅停当前会话/镜像/电脑投屏，收尾后自动起播新视频。"""
        if not path:
            return
        if not self.active and not self.mirroring and not getattr(self, 'casting', False):
            self._pending_video = None
            self.start(path)
            return
        self._pending_video = path
        self.mode.set('正在切换到「%s」…' % os.path.basename(path))
        self._log('— 准备切换到「%s」。' % os.path.basename(path))
        self.stop()

    def toggle_nav_panel(self, force_close=False):
        """展开或收起可折叠的电视系统导航键区（仅电视镜像开启时解锁）。"""
        if not force_close and not self.mirroring and not self.nav_open:
            return
        self.nav_open = False if force_close else (not self.nav_open)
        self.tooltip.hide()
        self.nav_btn.config(text='电视键▴' if self.nav_open else '电视键▾')
        for nk in self.nav_keys:
            nk.set_visible(self.nav_open)
        fy = self._footer_y_expanded if self.nav_open else self._footer_y_collapsed
        self.cv.coords(self.msg_tid, self.side, fy)
        self.cv.coords(self.all_msg_tid, self.W - self.side, fy)
        self.H = self.H_expanded if self.nav_open else self.H_collapsed
        self.cv.config(height=self.H)
        self.frost = tk.PhotoImage(data=surface_png(self.W, self.H, self.radius, self.radius, (3, 3, 3, 255)),
                                   format='png')
        self.cv.itemconfig(self.frost_iid, image=self.frost)
        self.mask = tk.PhotoImage(data=mask_png(self.W, self.H, self.radius), format='png')
        self.cv.itemconfig(self.mask_iid, image=self.mask)
        x, y = self.root.winfo_rootx(), self.root.winfo_rooty()
        self.root.geometry('%dx%d+%d+%d' % (self.W, self.H, x, y))
        self.root.update_idletasks()
        self._refresh_frost(x, y)

    def send_tv_nav(self, action):
        """发送电视系统导航键（走 7778/7779 按键服务，空闲或镜像时也能直接用）。"""
        key_name = tvsync.TV_NAV_KEYS.get(action)
        if not key_name:
            return

        def _do():
            try:
                tv = self._current_tv() or tvsync.CURRENT.get('tv')
                if tv is None:
                    args = argparse.Namespace(**self.base)
                    tv = tvsync.find_tv(args, tvsync.load_cfg(), tvsync.local_ip_for('223.5.5.5'))
                tv.press_key(key_name)
            except tvsync.UserError as e:
                self.q.put(('log', '电视按键：' + str(e)))
            except Exception as e:
                self.q.put(('log', '电视按键失败：%s' % e))

        self._mirror_keys.submit(_do)

    def open_settings(self):
        """打开设置窗口：多设备管理、手动电视 IP、镜像画质预设与自动连播/记忆开关。"""
        if self.settings_win is not None and self.settings_win.winfo_exists():
            self.settings_win.lift()
            return
        win = self.settings_win = tk.Toplevel(self.root)
        win.title('设置  V' + tvsync.__version__)
        win.geometry('520x620')
        win.configure(bg='#0E0E10')

        cfg = tvsync.load_cfg()
        bg, fg, dim, card, acc = '#0E0E10', '#FFFFFF', '#999999', '#1E1E21', '#FFFFFF'
        f_title = self.f(12, True)
        f_body = self.f(10.5)

        wrap = tk.Frame(win, bg=bg, padx=16, pady=12)
        wrap.pack(fill='both', expand=True)

        # ---- 1. 电视设备与手动 IP ----
        tk.Label(wrap, text='电视设备与连接兜底', bg=bg, fg=fg, font=f_title, anchor='w').pack(fill='x')
        dev_box = tk.Listbox(wrap, height=4, bg=card, fg=fg, selectbackground='#38383C', selectforeground='#FFFFFF',
                             relief='flat', highlightthickness=1, highlightbackground='#3B3B3B', font=f_body)
        dev_box.pack(fill='x', pady=(6, 6))
        devs_holder = {'list': []}

        def _refresh_devs():
            c = tvsync.load_cfg()
            devs_holder['list'] = tvsync.list_saved_devices(c)
            sel = (c.get('selected_tv') or '').strip()
            dev_box.delete(0, 'end')
            for idx, d in enumerate(devs_holder['list']):
                mark = '★ ' if sel and sel in (d['ip'], d['location']) else '   '
                dev_box.insert('end', '%s%s (%s)' % (mark, d['name'], d['ip']))
                if mark.startswith('★'):
                    dev_box.selection_set(idx)

        _refresh_devs()

        row_dev = tk.Frame(wrap, bg=bg)
        row_dev.pack(fill='x', pady=(0, 8))
        scan_status = tk.StringVar(value='')

        def _use_selected():
            sel_idx = dev_box.curselection()
            if not sel_idx:
                return
            d = devs_holder['list'][sel_idx[0]]
            c = tvsync.load_cfg()
            c['selected_tv'] = d['ip']
            c['tv_location'] = d['location']
            tvsync.save_cfg(c)
            _refresh_devs()
            scan_status.set('已设为默认电视：%s (%s)' % (d['name'], d['ip']))
            self._log('— 默认电视已切换为「%s」(%s)。' % (d['name'], d['ip']))

        def _scan_tvs():
            scan_status.set('正在扫描局域网里的电视…')

            def _job():
                try:
                    found = tvsync.discover_all_tvs()
                    c = tvsync.load_cfg()
                    for t in found:
                        tvsync.remember_device(c, t)
                    if found:
                        tvsync.save_cfg(c)
                    self.q.put(('settings_scan', len(found)))
                except Exception as e:
                    self.q.put(('settings_scan', '失败：%s' % e))

            threading.Thread(target=_job, daemon=True).start()

        tk.Button(row_dev, text='设为默认电视', command=_use_selected, bg=card, fg=fg, relief='flat',
                  padx=10, pady=4, font=f_body).pack(side='left')
        tk.Button(row_dev, text='重新扫描局域网', command=_scan_tvs, bg=card, fg=fg, relief='flat',
                  padx=10, pady=4, font=f_body).pack(side='left', padx=(8, 0))
        tk.Label(row_dev, textvariable=scan_status, bg=bg, fg=dim, font=f_body).pack(side='left', padx=(10, 0))

        row_ip = tk.Frame(wrap, bg=bg)
        row_ip.pack(fill='x', pady=(0, 12))
        tk.Label(row_ip, text='手动电视 IP：', bg=bg, fg=dim, font=f_body).pack(side='left')
        ip_var = tk.StringVar(value=cfg.get('manual_tv_ip', ''))
        tk.Entry(row_ip, textvariable=ip_var, width=22, bg=card, fg=fg, insertbackground=fg,
                 relief='flat', font=f_body).pack(side='left', padx=(4, 8), ipady=3)

        def _probe_ip():
            target = ip_var.get().strip()
            if not target:
                c = tvsync.load_cfg()
                c.pop('manual_tv_ip', None)
                tvsync.save_cfg(c)
                scan_status.set('已清空手动 IP')
                return
            scan_status.set('正在探测 %s …' % target)

            def _job():
                tv = tvsync.probe_tv_by_ip(target)
                if tv:
                    c = tvsync.load_cfg()
                    c['manual_tv_ip'] = target
                    c['selected_tv'] = tv.ip
                    tvsync.remember_device(c, tv)
                    tvsync.save_cfg(c)
                    self.q.put(('settings_probe', (True, '%s (%s)' % (tv.name, tv.ip))))
                else:
                    self.q.put(('settings_probe', (False, target)))

            threading.Thread(target=_job, daemon=True).start()

        tk.Button(row_ip, text='测试并保存', command=_probe_ip, bg=card, fg=fg, relief='flat',
                  padx=10, pady=4, font=f_body).pack(side='left')

        def _on_scan(val):
            if win.winfo_exists():
                _refresh_devs()
                scan_status.set('扫描完成，共发现 %d 台设备' % val if isinstance(val, int) else str(val))

        def _on_probe(res):
            if win.winfo_exists():
                ok, info = res
                _refresh_devs()
                scan_status.set('已连接并保存：%s' % info if ok else '未在该地址发现 DLNA 服务：%s' % info)

        self._settings_scan_cb = _on_scan
        self._settings_probe_cb = _on_probe

        # ---- 2. 屏幕镜像 ----
        tk.Label(wrap, text='屏幕镜像设置', bg=bg, fg=fg, font=f_title, anchor='w').pack(fill='x', pady=(4, 4))
        preset_var = tk.StringVar(value=cfg.get('mirror_preset', 'smooth'))
        row_pre = tk.Frame(wrap, bg=bg)
        row_pre.pack(fill='x', pady=(0, 4))
        tk.Label(row_pre, text='镜像画质：', bg=bg, fg=dim, font=f_body).pack(side='left')

        def _save_toggle(key, var):
            c = tvsync.load_cfg()
            c[key] = var.get()
            tvsync.save_cfg(c)

        for key_id in ('low', 'smooth', 'sharp'):
            label = tvsync.MIRROR_PRESETS[key_id]['label']
            tk.Radiobutton(row_pre, text=label, value=key_id, variable=preset_var,
                           command=lambda: _save_toggle('mirror_preset', preset_var),
                           bg=bg, fg=fg, selectcolor=card, activebackground=bg, activeforeground=fg,
                           font=f_body).pack(side='left', padx=(6, 4))

        rec_var = tk.BooleanVar(value=bool(cfg.get('mirror_reconnect', True)))
        tk.Checkbutton(wrap, text='镜像意外断线时自动重连（最多 3 次）', variable=rec_var,
                       command=lambda: _save_toggle('mirror_reconnect', rec_var),
                       bg=bg, fg=fg, selectcolor=card, activebackground=bg, activeforeground=fg,
                       anchor='w', font=f_body).pack(fill='x', pady=(0, 10))

        # ---- 3. 播放与记忆 ----
        tk.Label(wrap, text='播放与记忆', bg=bg, fg=fg, font=f_title, anchor='w').pack(fill='x', pady=(4, 4))
        auto_var = tk.BooleanVar(value=bool(cfg.get('auto_next', True)))
        res_var = tk.BooleanVar(value=bool(cfg.get('remember_resume', True)))
        win_var = tk.BooleanVar(value=bool(cfg.get('remember_window', True)))
        for txt, k, var in (('同目录播完自动连播下一集', 'auto_next', auto_var),
                            ('记住视频播放断点并自动续播', 'remember_resume', res_var),
                            ('记住同步小窗与镜像小窗的位置和尺寸', 'remember_window', win_var)):
            tk.Checkbutton(wrap, text=txt, variable=var,
                           command=lambda kk=k, vv=var: _save_toggle(kk, vv),
                           bg=bg, fg=fg, selectcolor=card, activebackground=bg, activeforeground=fg,
                           anchor='w', font=f_body).pack(fill='x')

        row_mem = tk.Frame(wrap, bg=bg)
        row_mem.pack(fill='x', pady=(10, 0))

        def _clear_resume():
            c = tvsync.load_cfg()
            tvsync.clear_resume(c, None)
            tvsync.save_cfg(c)
            scan_status.set('已清空全部续播断点')

        def _reset_windows():
            c = tvsync.load_cfg()
            c.pop('mpv_window', None)
            c.pop('mirror_window', None)
            tvsync.save_cfg(c)
            scan_status.set('已重置小窗位置和尺寸')

        tk.Button(row_mem, text='清空续播记录', command=_clear_resume, bg=card, fg=fg, relief='flat',
                  padx=10, pady=4, font=f_body).pack(side='left')
        tk.Button(row_mem, text='重置小窗位置', command=_reset_windows, bg=card, fg=fg, relief='flat',
                  padx=10, pady=4, font=f_body).pack(side='left', padx=(8, 0))

        # 后台对齐固定硬件偏差（低频调节）
        row_off = tk.Frame(wrap, bg=bg)
        row_off.pack(fill='x', pady=(8, 0))
        off_var = tk.StringVar(value='%+.1fs' % float(cfg.get('offset', 0.0) or 0.0))

        def _step_offset(delta):
            c = tvsync.load_cfg()
            cur = 0.0 if delta is None else round(float(c.get('offset', 0.0) or 0.0) + delta, 1)
            c['offset'] = cur
            tvsync.save_cfg(c)
            off_var.set('%+.1fs' % cur)
            if self.active:
                cmd = 'r' if delta is None else (']' if delta > 0 else '[')
                self.send(cmd)
            self._log('— [设置] 后台对齐固定偏差设为 %+.1fs。' % cur)

        tk.Label(row_off, text='后台对齐硬件偏差：', bg=bg, fg=dim, font=f_body).pack(side='left')
        tk.Button(row_off, text='−0.1s', command=lambda: _step_offset(-0.1), bg=card, fg=fg, relief='flat',
                  padx=8, pady=2, font=f_body).pack(side='left', padx=(4, 4))
        tk.Label(row_off, textvariable=off_var, bg=bg, fg=acc, font=self.f(10.5, True), width=7).pack(side='left')
        tk.Button(row_off, text='+0.1s', command=lambda: _step_offset(0.1), bg=card, fg=fg, relief='flat',
                  padx=8, pady=2, font=f_body).pack(side='left', padx=(4, 4))
        tk.Button(row_off, text='归零', command=lambda: _step_offset(None), bg=card, fg=fg, relief='flat',
                  padx=8, pady=2, font=f_body).pack(side='left', padx=(4, 0))

        # ---- 4. 当前定时任务 ----
        tk.Label(wrap, text='定时任务', bg=bg, fg=fg, font=f_title, anchor='w').pack(fill='x', pady=(12, 4))
        timer_lbl = tk.Label(wrap, text=self._timer_summary() or '当前没有激活的定时暂停或定时关机（右键/长按「暂停」或「关机」可设）',
                             bg=bg, fg=dim, font=f_body, anchor='w')
        timer_lbl.pack(fill='x')

        def _cancel_all_timers():
            self.cancel_pause_timer()
            self.cancel_power_timer()
            timer_lbl.config(text='已取消全部定时任务')

        row_tail = tk.Frame(wrap, bg=bg)
        row_tail.pack(fill='x', pady=(6, 0))
        tk.Button(row_tail, text='取消全部定时', command=_cancel_all_timers, bg=card, fg=fg, relief='flat',
                  padx=10, pady=4, font=f_body).pack(side='left')
        tk.Button(row_tail, text='打开电视连接中心…', command=self.open_connector, bg=card, fg=fg, relief='flat',
                  padx=10, pady=4, font=f_body).pack(side='left', padx=(8, 0))

        # ---- 5. 电脑投电视默认项 ----
        tk.Label(wrap, text='电脑投到电视默认设置', bg=bg, fg=fg, font=f_title, anchor='w').pack(fill='x', pady=(12, 4))
        cast_mode_var = tk.StringVar(value=cfg.get('cast_mode', 'duplicate'))
        row_cm = tk.Frame(wrap, bg=bg)
        row_cm.pack(fill='x')
        tk.Label(row_cm, text='默认模式：', bg=bg, fg=dim, font=f_body).pack(side='left')
        def _set_cast_mode_default():
            _save_toggle('cast_mode', cast_mode_var)
            if hasattr(self, 'cast_row'):
                self.cast_row.set_badge('扩展' if cast_mode_var.get() == 'extend' else '复制')

        for val_m, txt_m in (('duplicate', '完全复制'), ('extend', '扩展屏')):
            tk.Radiobutton(row_cm, text=txt_m, value=val_m, variable=cast_mode_var,
                           command=_set_cast_mode_default,
                           bg=bg, fg=fg, selectcolor=card, activebackground=bg, activeforeground=fg,
                           font=f_body).pack(side='left', padx=(6, 4))

        cast_pre_var = tk.StringVar(value=cfg.get('cast_preset', 'smooth'))
        row_cp = tk.Frame(wrap, bg=bg)
        row_cp.pack(fill='x', pady=(2, 2))
        tk.Label(row_cp, text='投屏画质：', bg=bg, fg=dim, font=f_body).pack(side='left', anchor='n', pady=(2, 0))
        box_cp = tk.Frame(row_cp, bg=bg)
        box_cp.pack(side='left', fill='x', expand=True)

        def _on_settings_cast_preset():
            val = cast_pre_var.get()
            c = tvsync.load_cfg()
            c['cast_preset'] = val
            c['cast_perf_preset' if tvsync_cast.is_performance_preset(val) else 'cast_std_preset'] = val
            tvsync.save_cfg(c)
            self._sync_perf_btn()

        self._build_cast_preset_radios(box_cp, cast_pre_var, bg, fg, dim, card, f_body, on_change=_on_settings_cast_preset)

        cast_aud_var = tk.BooleanVar(value=bool(cfg.get('cast_audio', True)))
        tk.Checkbutton(wrap, text='默认将电脑系统声音同步到电视', variable=cast_aud_var,
                       command=lambda: _save_toggle('cast_audio', cast_aud_var),
                       bg=bg, fg=fg, selectcolor=card, activebackground=bg, activeforeground=fg,
                       anchor='w', font=f_body).pack(fill='x')
        win.geometry('560x730')

    # ---------- 电视顶部滚动弹幕输入窗 ----------
    def open_banner(self):
        """打开独立的中文弹幕输入小窗（支持完整中文输入法），在电视顶部滚动显示。"""
        if self.banner_win is not None and self.banner_win.winfo_exists():
            self.banner_win.lift()
            return
        win = self.banner_win = tk.Toplevel(self.root)
        win.title('电视顶部滚动弹幕  V' + tvsync.__version__)
        win.geometry('500x380')
        win.configure(bg='#0E0E10')

        bg, fg, dim, card = '#0E0E10', '#FFFFFF', '#999999', '#1E1E21'
        f_title = self.f(12, True)
        f_body = self.f(10.5)
        cfg = tvsync.load_cfg()

        wrap = tk.Frame(win, bg=bg, padx=16, pady=12)
        wrap.pack(fill='both', expand=True)

        tk.Label(wrap, text='向电视顶部发送滚动弹幕（播自带 App / 投屏时均置顶显示）',
                 bg=bg, fg=fg, font=f_title, anchor='w').pack(fill='x', pady=(0, 8))

        text_var = tk.StringVar()
        entry = tk.Entry(wrap, textvariable=text_var, bg=card, fg=fg, insertbackground=fg,
                         relief='flat', font=self.f(12))
        entry.pack(fill='x', ipady=6, pady=(0, 8))
        entry.focus_set()

        dur_var = tk.IntVar(value=int(cfg.get('banner_duration', 30)))
        size_var = tk.IntVar(value=int(cfg.get('banner_size', 26)))
        speed_var = tk.StringVar(value=str(cfg.get('banner_speed', 'normal')))
        status_var = tk.StringVar(value='提示：首次发送会自动静默给电视装上约 20 KB 无图标弹幕组件（需开启 USB 调试）。')

        r1 = tk.Frame(wrap, bg=bg)
        r1.pack(fill='x', pady=2)
        tk.Label(r1, text='时长：', bg=bg, fg=dim, font=f_body).pack(side='left')
        for lbl, sec in (('常驻', 0), ('15 秒', 15), ('30 秒', 30), ('60 秒', 60)):
            tk.Radiobutton(r1, text=lbl, value=sec, variable=dur_var, bg=bg, fg=fg, selectcolor=card,
                           activebackground=bg, activeforeground=fg, font=f_body).pack(side='left', padx=4)

        r2 = tk.Frame(wrap, bg=bg)
        r2.pack(fill='x', pady=2)
        tk.Label(r2, text='字号：', bg=bg, fg=dim, font=f_body).pack(side='left')
        for lbl, key in (('小', 'small'), ('中', 'medium'), ('大', 'large')):
            tk.Radiobutton(r2, text=lbl, value=tvsync.BANNER_SIZES[key], variable=size_var, bg=bg, fg=fg,
                           selectcolor=card, activebackground=bg, activeforeground=fg,
                           font=f_body).pack(side='left', padx=4)
        tk.Label(r2, text='   速度：', bg=bg, fg=dim, font=f_body).pack(side='left')
        for k in ('slow', 'normal', 'fast'):
            tk.Radiobutton(r2, text=tvsync.BANNER_SPEEDS[k], value=k, variable=speed_var, bg=bg, fg=fg,
                           selectcolor=card, activebackground=bg, activeforeground=fg,
                           font=f_body).pack(side='left', padx=3)

        hist_frame = tk.Frame(wrap, bg=bg)
        hist_frame.pack(fill='x', pady=(8, 4))
        tk.Label(hist_frame, text='最近发送（点击重发）：', bg=bg, fg=dim, font=f_body, anchor='w').pack(fill='x')
        hist_btns = tk.Frame(hist_frame, bg=bg)
        hist_btns.pack(fill='x', pady=(4, 0))

        def _send_text(override=None):
            msg = (override if override is not None else text_var.get()).replace('\r', ' ').replace('\n', ' ').strip()
            if not msg:
                status_var.set('请输入要显示的文字内容。')
                return
            text_var.set(msg)
            dur, sz, spd = dur_var.get(), size_var.get(), speed_var.get()
            c = tvsync.load_cfg()
            c['banner_duration'], c['banner_size'], c['banner_speed'] = dur, sz, spd
            tvsync.add_banner_history(c, msg)
            tvsync.save_cfg(c)
            _rebuild_history()
            status_var.set('正在向电视发送弹幕…')

            def _job():
                try:
                    tv = self._current_tv() or tvsync.CURRENT.get('tv')
                    if tv is None:
                        args = argparse.Namespace(**self.base)
                        tv = tvsync.find_tv(args, tvsync.load_cfg(), tvsync.local_ip_for('223.5.5.5'))
                    tvsync.show_tv_banner(tv.ip, msg, duration=dur, font_size=sz, speed=spd)
                    self.q.put(('banner_done', (True, '已发送到电视顶部：%s' % msg)))
                except tvsync.UserError as e:
                    self.q.put(('banner_done', (False, str(e))))
                except Exception as e:
                    self.q.put(('banner_done', (False, str(e))))

            threading.Thread(target=_job, daemon=True).start()

        def _clear_banner():
            status_var.set('正在清除电视顶部弹幕…')

            def _job():
                try:
                    tv = self._current_tv() or tvsync.CURRENT.get('tv')
                    if tv is None:
                        args = argparse.Namespace(**self.base)
                        tv = tvsync.find_tv(args, tvsync.load_cfg(), tvsync.local_ip_for('223.5.5.5'))
                    tvsync.hide_tv_banner(tv.ip)
                    self.q.put(('banner_done', (True, '已清除电视顶部弹幕。')))
                except tvsync.UserError as e:
                    self.q.put(('banner_done', (False, str(e))))
                except Exception as e:
                    self.q.put(('banner_done', (False, str(e))))

            threading.Thread(target=_job, daemon=True).start()

        def _rebuild_history():
            for child in hist_btns.winfo_children():
                child.destroy()
            items = tvsync.load_cfg().get('banner_history') or []
            for idx, item in enumerate(items[:8]):
                short = item if len(item) <= 10 else item[:9] + '…'
                b = tk.Button(hist_btns, text=short, command=lambda m=item: _send_text(m),
                              bg=card, fg=fg, relief='flat', padx=8, pady=2, font=self.f(9.5))
                b.grid(row=idx // 4, column=idx % 4, padx=(0, 6), pady=3, sticky='w')

        _rebuild_history()

        btn_row = tk.Frame(wrap, bg=bg)
        btn_row.pack(fill='x', pady=(10, 6))
        tk.Button(btn_row, text='发送到电视顶部', command=_send_text, bg='#FFFFFF', fg='#000000', relief='flat',
                  padx=14, pady=5, font=f_body).pack(side='left')
        tk.Button(btn_row, text='清除电视弹幕', command=_clear_banner, bg=card, fg=fg, relief='flat',
                  padx=12, pady=5, font=f_body).pack(side='left', padx=(8, 0))

        tk.Label(wrap, textvariable=status_var, bg=bg, fg=dim, font=self.f(9.5), wraplength=460,
                 justify='left', anchor='w').pack(fill='x', pady=(4, 0))

        def _on_banner_done(res):
            ok, msg = res
            self._log('— ' + msg)
            if win.winfo_exists():
                status_var.set(msg)

        self._banner_cb = _on_banner_done
        entry.bind('<Return>', lambda _e: _send_text())
        win.bind('<Escape>', lambda _e: win.destroy())

    # ---------- 定时暂停 / 定时关机 ----------
    def _popup_menu(self, event, entries):
        self.tooltip.hide()
        m = tk.Menu(self.root, tearoff=0, bg='#2B2B2B', fg='#FFFFFF',
                    activebackground='#424242', activeforeground='#FFFFFF', font=self.f(10.5))
        for item in entries:
            if item is None:
                m.add_separator()
            else:
                label, cmd = item
                m.add_command(label=label, command=cmd)
        try:
            m.tk_popup(event.x_root, event.y_root)
        finally:
            m.grab_release()

    def _custom_timer_minutes(self, title, prompt):
        return simpledialog.askinteger(title, prompt, parent=self.root, minvalue=1, maxvalue=720)

    def _show_pause_menu(self, event):
        entries = [('立即暂停 / 继续', lambda: self.send(' ')), None]
        for mins in (10, 20, 30, 60):
            entries.append(('%d 分钟后暂停' % mins, lambda m=mins: self.set_pause_timer(minutes=m)))
        entries.append(('自定义分钟后暂停…', lambda: self._ask_pause_minutes()))
        if self.active and self.active_row == 0:
            entries.append(('播完当前集后暂停', lambda: self.set_pause_timer(after_ep=True)))
        if self.pause_timer_at is not None or self.pause_after_ep:
            entries.extend([None, ('取消定时暂停', self.cancel_pause_timer)])
        self._popup_menu(event, entries)

    def _ask_pause_minutes(self):
        mins = self._custom_timer_minutes('定时暂停', '请输入多少分钟后自动暂停（1–720 分钟）：')
        if mins:
            self.set_pause_timer(minutes=mins)

    def _show_power_menu(self, event):
        entries = [('立即关机（需二次确认）', self.power_press), None]
        for mins in (15, 30, 45, 60, 90):
            entries.append(('%d 分钟后关机' % mins, lambda m=mins: self.set_power_timer(minutes=m)))
        entries.append(('自定义分钟后关机…', lambda: self._ask_power_minutes()))
        if self.active and self.active_row == 0:
            entries.append(('播完当前集后关机', lambda: self.set_power_timer(after_ep=True)))
        if self.power_timer_at is not None or self.power_after_ep:
            entries.extend([None, ('取消定时关机', self.cancel_power_timer)])
        self._popup_menu(event, entries)

    def _ask_power_minutes(self):
        mins = self._custom_timer_minutes('定时关机', '请输入多少分钟后自动关电视（1–720 分钟）：')
        if mins:
            self.set_power_timer(minutes=mins)

    def set_pause_timer(self, minutes=None, after_ep=False):
        if after_ep:
            self.pause_timer_at = None
            self.pause_after_ep = True
            tvsync.CURRENT['after_ep'] = 'pause'
            self.power_after_ep = False
            self._log('— 已设定时：本集播完后暂停（同时取消本集播完关机）。')
        elif minutes is not None and minutes > 0:
            self.pause_after_ep = False
            if tvsync.CURRENT.get('after_ep') == 'pause':
                tvsync.CURRENT['after_ep'] = None
            self.pause_timer_at = time.monotonic() + float(minutes) * 60.0
            self._log('— 已设定时暂停：%d 分钟后自动暂停。' % int(minutes))
        self._render_status()

    def cancel_pause_timer(self):
        had = self.pause_timer_at is not None or self.pause_after_ep
        self.pause_timer_at = None
        self.pause_after_ep = False
        if tvsync.CURRENT.get('after_ep') == 'pause':
            tvsync.CURRENT['after_ep'] = None
        if had:
            self._log('— 已取消定时暂停。')
            self._render_status()

    def set_power_timer(self, minutes=None, after_ep=False):
        if after_ep:
            self.power_timer_at = None
            self.power_after_ep = True
            self._power_warned = False
            tvsync.CURRENT['after_ep'] = 'power'
            self.pause_after_ep = False
            self._log('— 已设定时：本集播完后自动关机。')
        elif minutes is not None and minutes > 0:
            self.power_after_ep = False
            if tvsync.CURRENT.get('after_ep') == 'power':
                tvsync.CURRENT['after_ep'] = None
            self.power_timer_at = time.monotonic() + float(minutes) * 60.0
            self._power_warned = False
            self._log('— 已设定时关机：%d 分钟后自动关闭电视。' % int(minutes))
        self._render_status()

    def cancel_power_timer(self):
        had = self.power_timer_at is not None or self.power_after_ep
        self.power_timer_at = None
        self.power_after_ep = False
        self._power_warned = False
        if tvsync.CURRENT.get('after_ep') == 'power':
            tvsync.CURRENT['after_ep'] = None
        if had:
            self._log('— 已取消定时关机。')
            self._render_status()

    def _fire_timed_pause(self):
        self._log('— 定时暂停时间到，正在暂停播放。')
        if self.active:
            self.send('PAUSE')
            return

        def _do():
            try:
                tv = self._current_tv() or tvsync.CURRENT.get('tv')
                if tv is None:
                    args = argparse.Namespace(**self.base)
                    tv = tvsync.find_tv(args, tvsync.load_cfg(), tvsync.local_ip_for('223.5.5.5'))
                ok, _, _ = tv.avt('Pause')
                if not ok:
                    tv.press_key('KEY_MEDIA_PAUSE')
            except Exception as e:
                self.q.put(('log', '定时暂停失败：%s' % e))

        self._mirror_keys.submit(_do)

    def _trigger_timed_power_off(self):
        self._log('— 定时关机时间到，正在关闭电视…')
        snap = (self.mirroring, self.mirror, self.worker)
        threading.Thread(target=self._power_off, args=snap, daemon=True).start()

    def _timer_summary(self, now=None):
        now = time.monotonic() if now is None else now
        parts = []
        if self.pause_timer_at is not None:
            parts.append('%s 后暂停' % tvsync.format_countdown(max(0.0, self.pause_timer_at - now)))
        elif self.pause_after_ep:
            parts.append('本集播完暂停')
        if self.power_timer_at is not None:
            parts.append('%s 后关机' % tvsync.format_countdown(max(0.0, self.power_timer_at - now)))
        elif self.power_after_ep:
            parts.append('本集播完关机')
        return ' · '.join(parts)

    def _tick_timers(self, now=None):
        now = time.monotonic() if now is None else now
        if self.pause_timer_at is not None and now >= self.pause_timer_at:
            self.pause_timer_at = None
            self._fire_timed_pause()
        if self.power_timer_at is not None:
            rem = self.power_timer_at - now
            if 0 < rem <= 30.0 and not self._power_warned:
                self._power_warned = True
                self._log('— 定时关机提醒：电视将在 %d 秒后自动关机。' % max(1, int(rem)))
            if rem <= 0:
                self.power_timer_at = None
                self._power_warned = False
                self._trigger_timed_power_off()

    def _update_timer_dots(self):
        if hasattr(self, 'pause_key'):
            self.pause_key.set_dot(self.pause_timer_at is not None or self.pause_after_ep)
        if hasattr(self, 'power_key'):
            self.power_key.set_dot(self.power_timer_at is not None or self.power_after_ep)

    def _set_timer_bar_open(self, want_open):
        want_open = bool(want_open)
        if want_open == getattr(self, '_timer_bar_open', False) or not hasattr(self, '_below_timer_start_iid'):
            return
        self._timer_bar_open = want_open
        dy = self._timer_bar_h if want_open else -self._timer_bar_h
        for iid in self.cv.find_all():
            if iid >= self._below_timer_start_iid:
                self.cv.move(iid, 0, dy)
        for w in (self.controls + self.sources + self.nav_keys +
                  [self.prev_btn, self.next_btn, self.banner_btn, self.nav_btn, self.settings_btn] +
                  ([self.perf_btn] if hasattr(self, 'perf_btn') else [])):
            w.y += dy
        self.list_top += dy
        self._footer_y_collapsed += dy
        self._footer_y_expanded += dy
        self.H_collapsed += dy
        self.H_expanded += dy
        gx, gy, gtw = self._vol_bar_geom
        self._vol_bar_geom = (gx, gy + dy, gtw)
        self.H = self.H_expanded if self.nav_open else self.H_collapsed
        self.cv.config(height=self.H)
        self.frost = tk.PhotoImage(
            data=surface_png(self.W, self.H, self.radius, self.radius, (3, 3, 3, 255)), format='png'
        )
        self.cv.itemconfig(self.frost_iid, image=self.frost)
        self.mask = tk.PhotoImage(data=mask_png(self.W, self.H, self.radius), format='png')
        self.cv.itemconfig(self.mask_iid, image=self.mask)
        x, y = self.root.winfo_rootx(), self.root.winfo_rooty()
        self.root.geometry('%dx%d+%d+%d' % (self.W, self.H, x, y))
        if self.root.state() != 'withdrawn':
            self.root.update_idletasks()
            self._refresh_frost(x, y)

    def _render_timer_pills(self, now=None):
        if not hasattr(self, '_pause_pill'):
            return
        now = time.monotonic() if now is None else now
        has_pau = self.pause_timer_at is not None or self.pause_after_ep
        has_pow = self.power_timer_at is not None or self.power_after_ep
        self._set_timer_bar_open(has_pau or has_pow)
        y = self._timer_bar_y
        ph = self.u(22)
        pw = self._timer_pill_w
        if has_pau:
            txt = '本集播完暂停' if self.pause_after_ep else '%s 后暂停' % tvsync.format_countdown(max(0.0, self.pause_timer_at - now))
            bg, lbl, cls = self._pause_pill
            self.cv.coords(bg, self.side, y)
            self.cv.coords(lbl, self.side + self.u(10), y + ph / 2)
            self.cv.coords(cls, self.side + pw - self.u(9), y + ph / 2)
            self.cv.itemconfig(lbl, text=self._fit(txt, self.f(9.5), pw - self.u(28)))
            for iid in self._pause_pill:
                self.cv.itemconfig(iid, state='normal')
        else:
            for iid in self._pause_pill:
                self.cv.itemconfig(iid, state='hidden')
        if has_pow:
            px = self.side + (pw + self.u(6) if has_pau else 0)
            txt = '本集播完关机' if self.power_after_ep else '%s 后关机' % tvsync.format_countdown(max(0.0, self.power_timer_at - now))
            bg, lbl, cls = self._power_pill
            self.cv.coords(bg, px, y)
            self.cv.coords(lbl, px + self.u(10), y + ph / 2)
            self.cv.coords(cls, px + pw - self.u(9), y + ph / 2)
            self.cv.itemconfig(lbl, text=self._fit(txt, self.f(9.5), pw - self.u(28)))
            for iid in self._power_pill:
                self.cv.itemconfig(iid, state='normal')
        else:
            for iid in self._power_pill:
                self.cv.itemconfig(iid, state='hidden')

    def _render_status(self, now=None):
        summary = self._timer_summary(now)
        if summary and self._raw_status:
            self.status.set('%s | %s' % (summary, self._raw_status))
        elif summary or self._raw_status:
            self.status.set(summary or self._raw_status)
        elif not getattr(self, '_on', False) and hasattr(self, 'status_tid'):
            self.status.set('就绪 · 右键/长按「暂停」或「关机」可定时')
        else:
            self.status.set('')
        if hasattr(self, 'status_tid'):
            self.cv.itemconfig(self.status_tid, fill=DIM)
        if hasattr(self, '_update_timer_dots'):
            self._update_timer_dots()
        if hasattr(self, '_render_timer_pills'):
            self._render_timer_pills(now)

    def _show_bar(self):
        """正在进行的那一行左侧的蓝色竖条。"""
        if self._on and self.active_row is not None and 0 <= self.active_row < len(self.sources):
            self.cv.coords(self.bar_iid, self.side + self.u(5),
                           self.list_top + self.active_row * self.row_h + (self.row_h - self.u(18)) / 2)
            self.cv.itemconfig(self.bar_iid, state='normal')
        else:
            self.cv.itemconfig(self.bar_iid, state='hidden')

    def _render_vol_bar(self):
        """渲染 6px 分段式音量进度条（已用段 #73F94C/#FF453A + 1px 间隔 + 余量段 #525252）。"""
        if not hasattr(self, '_vol_fill_iid'):
            return
        x0, y0, tw = self._vol_bar_geom
        bh = getattr(self, '_vol_bar_h', max(4, self.u(6)))
        by = y0 - bh / 2
        gap = max(1, self.u(1))
        seg_r = min(bh / 2, max(1.0, self.u(1.5)))
        if not self._on or self._vol is None:
            self.cv.itemconfig(self._vol_track_iid, state='normal')
            self.cv.itemconfig(self._vol_fill_iid, state='hidden')
            self.cv.itemconfig(self._vol_rest_iid, state='hidden')
            return
        pct = 0.0 if self._tv_muted else max(0.0, min(1.0, float(self._vol) / 100.0))
        fill_rgb = _rgb(QUOTA_CRIT if self._tv_muted else QUOTA_OK)
        fill_w = 0 if pct <= 0.0 else max(self.u(6), round(tw * pct))
        if fill_w >= tw - gap - self.u(4):
            fill_w = tw
        rest_w = max(0, tw - fill_w - (gap if fill_w > 0 else 0))
        cache_key = (tw, bh, fill_w, rest_w, fill_rgb)
        if getattr(self, '_vol_bar_cache', None) != cache_key:
            self._vol_bar_cache = cache_key
            if fill_w > 0:
                r_use = bh / 2 if rest_w == 0 else seg_r
                self._vol_fill_img = tk.PhotoImage(
                    data=surface_png(fill_w, bh, r_use, r_use, fill_rgb + (255,)),
                    format='png',
                )
            if rest_w > 0:
                r_use = bh / 2 if fill_w == 0 else seg_r
                self._vol_rest_img = tk.PhotoImage(
                    data=surface_png(rest_w, bh, r_use, r_use, _rgb(TRACK_COLOR) + (255,)),
                    format='png',
                )
        self.cv.itemconfig(self._vol_track_iid, state='hidden')
        if fill_w > 0:
            self.cv.coords(self._vol_fill_iid, x0, by)
            self.cv.itemconfig(self._vol_fill_iid, image=self._vol_fill_img, state='normal')
        else:
            self.cv.itemconfig(self._vol_fill_iid, state='hidden')
        if rest_w > 0:
            rx = x0 + (fill_w + gap if fill_w > 0 else 0)
            self.cv.coords(self._vol_rest_iid, rx, by)
            self.cv.itemconfig(self._vol_rest_iid, image=self._vol_rest_img, state='normal')
        else:
            self.cv.itemconfig(self._vol_rest_iid, state='hidden')

    def _set_tv_muted(self, muted):
        self._tv_muted = bool(muted)
        if hasattr(self, 'mute_key') and hasattr(self, '_mute_icons'):
            self.mute_key.config(
                text='取消静音' if self._tv_muted else '静音',
                style='muted' if (self._tv_muted and self._on) else 'pad',
                icon_images=self._mute_icons['muted' if self._tv_muted else 'normal'],
            )
        if self._on and self._tv_muted:
            self.vol.set('静音')
        else:
            self.vol.set('—' if (not self._on or self._vol is None) else str(self._vol))
        self._render_vol_bar()

    def _vol_down_usable(self):
        # 读不到真实音量时（调试口没开）_vol 为 None：音量－照常可用
        return self._on and ((not self.mirroring) or self._vol is not None) and (self._vol is None or self._vol > 0)

    def toggle_sound(self):
        if self.active:
            self.send('m')
        self.muted = not self.muted
        self.sound_btn.config(text='小窗声音：开' if not self.muted else '小窗声音：关')
        self._log('— 小窗声音：%s' % ('开' if not self.muted else '关'))

    def choose_video(self):
        path = filedialog.askopenfilename(parent=self.root, title='选择要在电视上播放的视频', filetypes=VIDEO_TYPES)
        if path:
            self.switch_video(path)

    def send(self, key):
        if self.active:
            tvsync.CMDS.put(key)
        elif (self.mirroring or self.casting) and key in ('UP', 'DOWN', 'M'):
            tv = self.cast_tv if self.casting else self.mirror_tv
            if tv is None:
                return
            # 镜像/电脑投屏时没有同步循环：经串行按键队列发给电视，避免连点并发乱序
            if key == 'M':
                self._mirror_keys.submit(tv.toggle_mute)
            else:
                up = key == 'UP'
                self._mirror_keys.submit(lambda t=tv, u=up: t.volume_step(u))

    def stop(self):
        if self.mirroring:
            self.stop_mirror()
        elif self.casting:
            self.stop_pc_cast()
        else:
            self.send('q')

    # ---------- 关机 ----------
    def power_press(self):
        """「关机」键。和电视自带的网页遥控器一样要点两下：第一下只是预备，3 秒内再点一下才真的关。

        电视待机后多半联系不上，这个软件没法把它重新打开，所以宁可多问一下，免得误触。
        """
        now = time.monotonic()
        if self.power_armed:
            if now - self._power_at < 0.4:  # 手滑连点两下：第二下不算确认，让它保持预备
                return
            self._disarm_power()
            self._log('— 正在关电视…')
            snap = (self.mirroring, self.mirror, self.worker, self.casting, self.cast_session)
            threading.Thread(target=self._power_off, args=snap, daemon=True).start()
            return
        self.power_armed, self._power_at = True, now
        self.power_key.config('确认关机', style='danger')
        self._log('再点一下「确认关机」才会关电视（3 秒内有效）。电视待机后要用实体遥控器开机。')
        self._power_timer = self.root.after(3000, self._power_cb)

    def _disarm_power(self):
        if self._power_timer is not None:
            self.root.after_cancel(self._power_timer)
            self._power_timer = None
        self.power_armed = False
        self.power_key.config('关机', style='ghost')

    def _power_tv(self):
        """关机要发给的那台电视：正在用的那台；空闲时就按配置或自动发现去找。"""
        tv = self._current_tv() or tvsync.CURRENT.get('tv')
        if tv is None:
            args = argparse.Namespace(**self.base)
            tv = tvsync.find_tv(args, tvsync.load_cfg(), tvsync.local_ip_for('223.5.5.5'))
        return tv

    def _power_off(self, mirroring=False, mirror_proc=None, worker=None, casting=False, cast_session=None):
        """真的关电视（后台线程）：先记住是哪台电视，把手头的镜像/电脑投屏和会话收掉，再发电源键。"""
        try:
            tv = self._power_tv()
            if mirroring and mirror_proc is not None:
                tvsync.close_mirror(mirror_proc)
            if casting and cast_session is not None:
                cast_session.stop()
            if worker is not None and worker.is_alive():
                tvsync.CMDS.put('q')  # 让会话自己收尾
                worker.join(timeout=5)
            self.q.put(('power_done', tv.press_key(tvsync.POWER_KEY)))
        except tvsync.UserError as e:
            self.q.put(('error', str(e)))
        except Exception:
            self.q.put(('error', traceback.format_exc()))

    # ---------- 镜像电视屏幕（全部画面） ----------
    def start_mirror(self):
        """经电视的安卓调试接口，把它屏幕上的全部画面镜像成一个小窗。需要电视先打开"USB 调试"。"""
        if self.active or self.mirroring or self.casting:
            return
        self.mirroring, self.mirror_stop, self.powered_off = True, False, False
        self.active_row = 1
        self._vol = None
        self._set_tv_muted(False)
        self._busy(True)
        self._raw_status = '声音由电视出；音量和静音键照常可用'
        self._render_status()
        self.mode.set('正在连接电视的调试接口…')
        self._log('— 开始镜像电视屏幕。')
        threading.Thread(target=self._mirror_worker, daemon=True).start()

    def _mirror_worker(self):
        proc = audio = None
        try:
            args = argparse.Namespace(**self.base)
            cfg = tvsync.load_cfg()
            tv = tvsync.find_tv(args, cfg, tvsync.local_ip_for('223.5.5.5'))
            tvsync.save_cfg(cfg)
            if not os.path.isfile(tvsync.SCRCPY):
                raise tvsync.UserError('找不到镜像工具：%s' % tvsync.SCRCPY)
            if not tvsync.debug_port_open(tv.ip):
                raise tvsync.UserError(tvsync.NOTE_DEBUG_CLOSED % (tv.ip, tvsync.ADB_PORT))
            self.q.put(('adb_used', ''))
            state, out = tvsync.adb_state(tv.ip)
            if state == 'unauthorized':
                raise tvsync.UserError(tvsync.NOTE_UNAUTHORIZED)
            if state != 'ok':
                raise tvsync.UserError(tvsync.NOTE_DEBUG_FAIL % out)

            audio = tv.audio = tvsync.AudioState(tv.ip)  # 镜像时也读电视的真实音量：遥控器上的音量/静音照常可用
            self.q.put(('mirror_tv', tv))

            attempt = 0
            while not self.mirror_stop and not self._stop_evt.is_set():
                cfg = tvsync.load_cfg()
                preset = cfg.get('mirror_preset', 'smooth')
                reconnect_on = bool(cfg.get('mirror_reconnect', True))
                win_size, win_pos = tvsync.load_window_geom(cfg, 'mirror_window', (480, 270))
                self.q.put(('mirror_ready', tv.name))
                proc = subprocess.Popen(tvsync.mirror_command(tv.ip, win_size, preset=preset, pos=win_pos),
                                        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        env=dict(os.environ, ADB=tvsync.ADB),  # 让 scrcpy 用同一个 adb
                                        creationflags=tvsync.NO_WINDOW)
                self.q.put(('mirror_proc', proc))
                had_disconnect = [False]
                threading.Thread(target=self._mirror_pump, args=(proc, had_disconnect), daemon=True).start()

                last_rect = None
                while proc.poll() is None:
                    if cfg.get('remember_window', True):
                        rc_win = tvsync.get_window_rect(proc.pid)
                        if rc_win:
                            last_rect = rc_win
                    if self.mirror_stop or self._stop_evt.is_set():
                        break
                    time.sleep(0.5)
                rc = proc.wait()
                if last_rect and cfg.get('remember_window', True):
                    if tvsync.save_window_geom(cfg, 'mirror_window', last_rect):
                        tvsync.save_cfg(cfg)

                if not _should_reconnect_mirror(rc, self.mirror_stop, had_disconnect[0], attempt,
                                                max_retries=3, enabled=reconnect_on):
                    break
                attempt += 1
                self.q.put(('status', '镜像连接中断，正在第 %d/3 次重连…' % attempt))
                self.q.put(('log', '— 镜像连接中断，%d 秒后第 %d/3 次重连…' % (attempt * 2, attempt)))
                deadline = time.monotonic() + attempt * 2
                while time.monotonic() < deadline and not self.mirror_stop and not self._stop_evt.is_set():
                    time.sleep(0.2)
                if self.mirror_stop or self._stop_evt.is_set():
                    break
                if not tvsync.debug_port_open(tv.ip) or tvsync.adb_state(tv.ip)[0] != 'ok':
                    raise tvsync.UserError('镜像断线重连失败，请确认电视处于开机且开启 USB 调试状态。')
        except tvsync.UserError as e:
            self.q.put(('error', str(e)))
        except Exception:
            self.q.put(('error', traceback.format_exc()))
        finally:
            if audio is not None:
                audio.close()
            if proc is not None and proc.poll() is None:  # 中途出了岔子：先把镜像收掉
                tvsync.close_mirror(proc)
            self.q.put(('mirror_done', ''))

    def _mirror_pump(self, proc, had_disconnect=None):
        """读镜像工具的输出，只为了把要紧的报错翻成中文给用户看，并标记意外断线。"""
        for raw in iter(proc.stdout.readline, b''):
            decoded = raw.decode('utf-8', 'replace')
            low = decoded.lower()
            if had_disconnect is not None and any(k in low for k in ('disconnected', 'offline', 'refused', 'error:')):
                had_disconnect[0] = True
            text = tvsync.explain_mirror(decoded)
            if text:
                self.q.put(('mirror_log', text))

    def stop_mirror(self):
        self.mirror_stop = True
        proc = self.mirror
        if proc is not None and proc.poll() is None:  # 请它自己关窗口，要等几秒，所以放到后台
            threading.Thread(target=tvsync.close_mirror, args=(proc,), daemon=True).start()
        # 进程还没报上来（窗口还没起来）就点了停止：等它报上来再收，见 drain 里的 mirror_proc

    def _mirror_idle(self):
        tv, self.mirror_tv = self.mirror_tv, None
        if tv is not None and tv.audio is not None:
            tv.audio.close()
        self.mirroring, self.mirror = False, None
        self.active_row = None
        self._vol = None
        self._set_tv_muted(False)
        self._busy(False)
        pending, self._pending_video = self._pending_video, None
        self._raw_status = ''
        if pending and not self._closing:
            self.start(pending)
            return
        if not self._closing:
            self.mode.set(tvsync.NOTE_POWER_DONE if self.powered_off else '已结束。可以重新选择下面的事。')
            self._log('— 镜像已结束。')
        self._render_status()

    # ---------- 电视信息连接中心（独立链接模块 UI） ----------
    def open_connector(self):
        """打开「电视连接中心」：同网段极速扫描、5 项体检、MAC 防漂移与 tvsync:// 连接码导入导出。"""
        if self.connect_win is not None and self.connect_win.winfo_exists():
            self.connect_win.lift()
            return
        win = self.connect_win = tk.Toplevel(self.root)
        win.title('电视连接中心  V' + tvsync.__version__)
        win.geometry('580x620')
        win.configure(bg='#0E0E10')
        bg, fg, dim, card, acc = '#0E0E10', '#FFFFFF', '#999999', '#1E1E21', '#FFFFFF'
        f_title = self.f(12, True)
        f_body = self.f(10.5)
        wrap = tk.Frame(win, bg=bg, padx=16, pady=12)
        wrap.pack(fill='both', expand=True)

        connector = tv_connector.TvConnector(adb_path=tvsync.ADB)
        holder = {'devices': [], 'selected': None}
        status_var = tk.StringVar(value='提示：可扫描同网段电视，或粘贴 IP / tvsync:// 快速连接码')

        def _load_saved_profiles():
            c = tvsync.load_cfg()
            profs = c.get('tv_profiles') if isinstance(c.get('tv_profiles'), dict) else {}
            devs = []
            for p in profs.values():
                if isinstance(p, dict) and p.get('ip'):
                    devs.append(tv_connector.TvDeviceInfo.from_dict(p))
            for d in tvsync.list_saved_devices(c):
                if not any(x.ip == d['ip'] for x in devs):
                    devs.append(tv_connector.TvDeviceInfo(ip=d['ip'], name=d['name'], dlna_location=d['location']))
            return devs

        # 当前连接 / 默认电视体检卡片
        tk.Label(wrap, text='当前电视档案与联机体检', bg=bg, fg=fg, font=f_title, anchor='w').pack(fill='x')
        diag_lbl = tk.Label(wrap, text='尚未选中电视，请从下方扫描或手动接入。', bg=card, fg=dim,
                            font=f_body, justify='left', anchor='w', padx=10, pady=8)
        diag_lbl.pack(fill='x', pady=(4, 6))

        def _render_diag(dev):
            holder['selected'] = dev
            if dev is None:
                diag_lbl.config(text='尚未选中电视，请从下方扫描或手动接入。')
                return
            lines = ['设备：%s   厂商/型号：%s %s   MAC：%s' % (
                dev.display_name(), dev.manufacturer or '-', dev.model or '-', dev.mac or '-'
            )]
            for item in connector.diagnose(dev):
                mark = '✓' if item['ok'] else '×'
                lines.append('  %s %s：%s' % (mark, item['label'], item['detail']))
            diag_lbl.config(text='\n'.join(lines))

        row_cur = tk.Frame(wrap, bg=bg)
        row_cur.pack(fill='x', pady=(0, 10))

        def _diagnose_selected():
            idx = dev_list.curselection()
            target = holder['devices'][idx[0]] if idx else holder['selected']
            if target is None:
                status_var.set('请先在列表中选中一台电视')
                return
            status_var.set('正在对 %s 做 5 项体检…' % target.ip)

            def _job():
                try:
                    dev, c = connector.connect(target, tvsync.load_cfg(), tvsync.save_cfg)
                    self.q.put(('conn_probe', (True, dev)))
                except Exception as e:
                    self.q.put(('conn_probe', (False, str(e))))

            threading.Thread(target=_job, daemon=True).start()

        def _copy_uri():
            dev = holder['selected']
            if dev is None and holder['devices']:
                idx = dev_list.curselection()
                dev = holder['devices'][idx[0]] if idx else holder['devices'][0]
            if dev is None:
                status_var.set('没有可导出的电视档案')
                return
            uri = dev.to_connect_uri()
            win.clipboard_clear()
            win.clipboard_append(uri)
            status_var.set('已复制快速连接码到剪贴板（长度 %d 字符）' % len(uri))

        tk.Button(row_cur, text='一键连接并体检', command=_diagnose_selected, bg=acc, fg='#111', relief='flat',
                  padx=10, pady=4, font=f_body).pack(side='left')
        tk.Button(row_cur, text='复制连接码 (tvsync://)', command=_copy_uri, bg=card, fg=fg, relief='flat',
                  padx=10, pady=4, font=f_body).pack(side='left', padx=(8, 0))

        # 同网段扫描列表
        tk.Label(wrap, text='同网段电视列表', bg=bg, fg=fg, font=f_title, anchor='w').pack(fill='x')
        dev_list = tk.Listbox(wrap, height=6, bg=card, fg=fg, selectbackground='#38383C', selectforeground='#FFFFFF',
                              relief='flat', highlightthickness=1, highlightbackground='#3B3B3B', font=f_body)
        dev_list.pack(fill='both', expand=True, pady=(4, 6))

        def _refresh_list(devs=None, select_ip=None):
            c = tvsync.load_cfg()
            sel_ip = (select_ip or c.get('selected_tv') or '').strip()
            if devs is None:
                devs = _load_saved_profiles()
            holder['devices'] = list(devs)
            dev_list.delete(0, 'end')
            chosen = None
            for i, d in enumerate(devs):
                caps = []
                if d.capabilities.get('dlna'):
                    caps.append('DLNA')
                if d.capabilities.get('key_service'):
                    caps.append('按键')
                if d.capabilities.get('adb_auth'):
                    caps.append('ADB就绪')
                elif d.capabilities.get('adb_open'):
                    caps.append('ADB待授权')
                mark = '★ ' if sel_ip and d.ip == sel_ip else '   '
                lat = (' %dms' % round(d.latency_ms)) if d.latency_ms is not None else ''
                dev_list.insert('end', '%s%s  [%s]%s' % (mark, d.display_name(), '/'.join(caps) or '基础', lat))
                if sel_ip and d.ip == sel_ip:
                    dev_list.selection_set(i)
                    chosen = d
            if chosen is None and devs:
                chosen = devs[0]
            _render_diag(chosen)

        def _on_select(_e):
            idx = dev_list.curselection()
            if idx:
                _render_diag(holder['devices'][idx[0]])

        dev_list.bind('<<ListboxSelect>>', _on_select)

        row_scan = tk.Frame(wrap, bg=bg)
        row_scan.pack(fill='x', pady=(0, 8))

        def _start_scan(deep=False):
            status_var.set('正在%s同网段电视…' % ('深度扫描(/24)' if deep else '极速扫描'))

            def _job():
                try:
                    known = _load_saved_profiles()
                    found = connector.scan_lan(deep=deep, enrich_adb=True, known_devices=known)
                    c = tvsync.load_cfg()
                    profs = dict(c.get('tv_profiles') or {}) if isinstance(c.get('tv_profiles'), dict) else {}
                    for d in found:
                        profs[d.ip] = d.to_dict()
                    if found:
                        c['tv_profiles'] = profs
                        tvsync.save_cfg(c)
                    self.q.put(('conn_scan', found))
                except Exception as e:
                    self.q.put(('conn_scan', str(e)))

            threading.Thread(target=_job, daemon=True).start()

        def _rename_selected():
            idx = dev_list.curselection()
            target = holder['devices'][idx[0]] if idx else holder['selected']
            if target is None:
                return
            val = simpledialog.askstring('设置电视备注名', '给 %s 起个好记的名字（如“客厅电视”）：' % target.ip,
                                         initialvalue=target.alias or target.name, parent=win)
            if val is None:
                return
            target.alias = val.strip()
            c = tvsync.load_cfg()
            profs = dict(c.get('tv_profiles') or {}) if isinstance(c.get('tv_profiles'), dict) else {}
            profs[target.ip] = target.to_dict()
            c['tv_profiles'] = profs
            tvsync.save_cfg(c)
            _refresh_list(holder['devices'], select_ip=target.ip)

        tk.Button(row_scan, text='极速扫描同网段', command=lambda: _start_scan(False), bg=card, fg=fg,
                  relief='flat', padx=10, pady=4, font=f_body).pack(side='left')
        tk.Button(row_scan, text='深度扫描 (/24)', command=lambda: _start_scan(True), bg=card, fg=fg,
                  relief='flat', padx=10, pady=4, font=f_body).pack(side='left', padx=(8, 0))
        tk.Button(row_scan, text='改备注', command=_rename_selected, bg=card, fg=fg,
                  relief='flat', padx=10, pady=4, font=f_body).pack(side='left', padx=(8, 0))

        # 快速导入 / 手动连接
        tk.Label(wrap, text='快速导入连接码或手动输入 IP', bg=bg, fg=fg, font=f_title, anchor='w').pack(fill='x')
        row_imp = tk.Frame(wrap, bg=bg)
        row_imp.pack(fill='x', pady=(4, 6))
        imp_var = tk.StringVar(value='')
        tk.Entry(row_imp, textvariable=imp_var, bg=card, fg=fg, insertbackground=fg,
                 relief='flat', font=f_body).pack(side='left', fill='x', expand=True, ipady=4, padx=(0, 8))

        def _import_and_connect():
            raw = imp_var.get().strip()
            if not raw:
                return
            status_var.set('正在解析并连接…')

            def _job():
                try:
                    dev, _c = connector.connect(raw, tvsync.load_cfg(), tvsync.save_cfg)
                    self.q.put(('conn_probe', (True, dev)))
                except Exception as e:
                    self.q.put(('conn_probe', (False, str(e))))

            threading.Thread(target=_job, daemon=True).start()

        tk.Button(row_imp, text='连接并设为默认', command=_import_and_connect, bg=acc, fg='#111',
                  relief='flat', padx=10, pady=4, font=f_body).pack(side='right')
        tk.Label(wrap, textvariable=status_var, bg=bg, fg=dim, font=f_body, anchor='w', wraplength=540).pack(fill='x')

        def _on_scan(val):
            if not win.winfo_exists():
                return
            if isinstance(val, list):
                _refresh_list(val)
                status_var.set('扫描完成：发现 %d 台同网段电视' % len(val))
            else:
                status_var.set('扫描失败：%s' % val)

        def _on_probe(res):
            if not win.winfo_exists():
                return
            ok, payload = res
            if ok:
                _refresh_list(select_ip=payload.ip)
                _render_diag(payload)
                status_var.set('已连接并设为默认电视：%s' % payload.display_name())
                self._log('— 已切换到电视「%s」。' % payload.display_name())
            else:
                status_var.set('连接失败：%s' % payload)

        self._conn_scan_cb = _on_scan
        self._conn_probe_cb = _on_probe
        _refresh_list()

    # ---------- 电脑投到电视（复制屏 / 扩展屏 + 系统声音） ----------
    @staticmethod
    def _is_cast_perf(cfg=None):
        c = cfg if isinstance(cfg, dict) else tvsync.load_cfg()
        return tvsync_cast.is_performance_preset(c.get('cast_preset', 'smooth'))

    def _sync_perf_btn(self):
        if not hasattr(self, 'perf_btn'):
            return
        on = self._is_cast_perf()
        self.perf_btn.config(text='性能', style='perf' if on else 'plain')

    def toggle_cast_perf(self):
        """主界面「性能」一键开关：在标准兼容画质与性能拉满档位之间快速切换。"""
        if self.active or self.mirroring or self.casting:
            return
        c = tvsync.load_cfg()
        cur = c.get('cast_preset', 'smooth')
        if tvsync_cast.is_performance_preset(cur):
            c['cast_perf_preset'] = cur
            nxt = c.get('cast_std_preset', 'sharp')
            if tvsync_cast.is_performance_preset(nxt) or nxt not in tvsync_cast.CAST_PRESETS:
                nxt = 'sharp'
        else:
            c['cast_std_preset'] = cur if cur in tvsync_cast.CAST_PRESETS else 'smooth'
            nxt = c.get('cast_perf_preset', 'perf')
            if not tvsync_cast.is_performance_preset(nxt) or nxt not in tvsync_cast.CAST_PRESETS:
                nxt = 'perf'
        c['cast_preset'] = nxt
        tvsync.save_cfg(c)
        self._sync_perf_btn()
        lbl = tvsync_cast.CAST_PRESETS.get(nxt, {}).get('label', nxt)
        self._log('— 电脑投屏%s：%s。' % ('已开启性能模式' if tvsync_cast.is_performance_preset(nxt) else '已切回标准模式', lbl))

    @staticmethod
    def _build_cast_preset_radios(parent, var, bg, fg, dim, card, font, on_change=None):
        """分标准与性能两行展示画质预设，保证宽窄窗口下都清晰不挤。"""
        std_keys = [k for k, v in tvsync_cast.CAST_PRESETS.items() if not v.get('performance')]
        perf_keys = [k for k, v in tvsync_cast.CAST_PRESETS.items() if v.get('performance')]
        for row_keys, prefix in ((std_keys, ''), (perf_keys, '⚡ ')):
            if not row_keys:
                continue
            rframe = tk.Frame(parent, bg=bg)
            rframe.pack(fill='x', pady=(0, 2))
            for k in row_keys:
                pinfo = tvsync_cast.CAST_PRESETS[k]
                kw = {'command': on_change} if on_change is not None else {}
                tk.Radiobutton(
                    rframe,
                    text=prefix + pinfo['label'],
                    value=k,
                    variable=var,
                    bg=bg,
                    fg=QUOTA_WARN if prefix else fg,
                    selectcolor=card,
                    activebackground=bg,
                    activeforeground=QUOTA_WARN if prefix else fg,
                    font=font,
                    **kw,
                ).pack(side='left', padx=(0, 10))

    def _show_cast_menu(self, event):
        if self.active or self.mirroring or self.casting:
            return
        cfg = tvsync.load_cfg()
        preset = cfg.get('cast_preset', 'smooth')
        audio = bool(cfg.get('cast_audio', True))
        perf_on = self._is_cast_perf(cfg)
        pre_label = tvsync_cast.CAST_PRESETS.get(preset, tvsync_cast.CAST_PRESETS['smooth'])['label']
        self._popup_menu(event, [
            ('立即完全复制到电视（%s）' % pre_label, lambda: self.start_pc_cast('duplicate', preset, audio)),
            ('立即作为电脑扩展屏（需双屏/VDD）', lambda: self.start_pc_cast('extend', preset, audio)),
            ('立即极限 4K60 HEVC 投屏', lambda: self.start_pc_cast(cfg.get('cast_mode', 'duplicate'), 'ultra', audio)),
            None,
            ('性能模式：%s（一键切换）' % ('开 · 1080p60/4K60' if perf_on else '关 · 点击开启'), self.toggle_cast_perf),
            ('切换声音同步（当前：%s）' % ('开' if audio else '关'), lambda: self._toggle_cast_audio()),
            ('检查 / 安装虚拟显示器驱动 (VDD)…', lambda: self._prompt_vdd_install()),
            ('打开参数设置面板…', self.open_cast_panel),
        ])

    def _toggle_cast_audio(self):
        c = tvsync.load_cfg()
        c['cast_audio'] = not bool(c.get('cast_audio', True))
        tvsync.save_cfg(c)
        self._log('— 电脑投屏声音默认已切换为：%s。' % ('开' if c['cast_audio'] else '关'))

    def open_cast_panel(self):
        """打开「电脑投到电视」模式选择面板：复制屏 / 扩展屏、画质、声音同步与 VDD 状态。"""
        if self.active or self.mirroring or self.casting:
            return
        if self.cast_win is not None and self.cast_win.winfo_exists():
            self.cast_win.lift()
            return
        win = self.cast_win = tk.Toplevel(self.root)
        win.title('电脑投到电视（复制屏 / 扩展屏）')
        win.geometry('500x460')
        win.configure(bg='#0E0E10')
        bg, fg, dim, card, acc = '#0E0E10', '#FFFFFF', '#999999', '#1E1E21', '#FFFFFF'
        f_title = self.f(12, True)
        f_body = self.f(10.5)

        cfg = tvsync.load_cfg()
        wrap = tk.Frame(win, bg=bg, padx=16, pady=12)
        wrap.pack(fill='both', expand=True)

        tk.Label(wrap, text='选择显示模式', bg=bg, fg=fg, font=f_title, anchor='w').pack(fill='x')
        mode_var = tk.StringVar(value=cfg.get('cast_mode', 'duplicate'))
        for val_m, txt_m in (
            ('duplicate', '完全复制（把电脑主屏幕同步到电视，免驱动即插即用）'),
            ('extend', '扩展屏（电视作为电脑第二块显示器，可独立拖窗口）'),
        ):
            tk.Radiobutton(wrap, text=txt_m, value=val_m, variable=mode_var,
                           bg=bg, fg=fg, selectcolor=card, activebackground=bg, activeforeground=fg,
                           anchor='w', font=f_body).pack(fill='x', pady=2)

        tk.Label(wrap, text='画面画质', bg=bg, fg=fg, font=f_title, anchor='w').pack(fill='x', pady=(10, 2))
        pre_var = tk.StringVar(value=cfg.get('cast_preset', 'smooth'))
        row_p = tk.Frame(wrap, bg=bg)
        row_p.pack(fill='x')
        self._build_cast_preset_radios(row_p, pre_var, bg, fg, dim, card, f_body)
        tk.Label(wrap, text='⚡ 性能/极限档自动优先 DXGI + GPU 硬编（NVENC / QSV / AMF），不支持时自动回落兼容路径。',
                 bg=bg, fg=dim, font=self.f(9.5), anchor='w', justify='left', wraplength=455).pack(fill='x', pady=(2, 2))

        aud_var = tk.BooleanVar(value=bool(cfg.get('cast_audio', True)))
        tk.Checkbutton(wrap, text='同步电脑系统声音到电视（保持电脑正常播放采集）', variable=aud_var,
                       bg=bg, fg=fg, selectcolor=card, activebackground=bg, activeforeground=fg,
                       anchor='w', font=f_body).pack(fill='x', pady=(8, 6))

        vdd = tvsync_display.detect_vdd_status()
        mons = tvsync_display.list_monitors()
        mon_txt = '当前检测到 %d 块显示器；%s' % (len(mons), vdd.hint)
        vdd_lbl = tk.Label(wrap, text=mon_txt, bg=card, fg=dim, font=f_body, justify='left',
                           anchor='w', padx=10, pady=8, wraplength=455)
        vdd_lbl.pack(fill='x', pady=(4, 10))

        row_btn = tk.Frame(wrap, bg=bg)
        row_btn.pack(fill='x', pady=(4, 0))

        def _go():
            m = mode_var.get()
            p = pre_var.get()
            a = bool(aud_var.get())
            c = tvsync.load_cfg()
            c['cast_mode'], c['cast_preset'], c['cast_audio'] = m, p, a
            c['cast_perf_preset' if tvsync_cast.is_performance_preset(p) else 'cast_std_preset'] = p
            tvsync.save_cfg(c)
            if hasattr(self, 'cast_row'):
                self.cast_row.set_badge('扩展' if m == 'extend' else '复制')
            self._sync_perf_btn()
            win.destroy()
            self.start_pc_cast(m, p, a)

        tk.Button(row_btn, text='开始投到电视', command=_go, bg=acc, fg='#111', relief='flat',
                  padx=14, pady=6, font=f_title).pack(side='left')
        if not vdd.installed:
            tk.Button(row_btn, text='安装虚拟显示器驱动 (VDD)',
                      command=lambda: self._prompt_vdd_install(vdd),
                      bg=card, fg=fg, relief='flat', padx=10, pady=6, font=f_body).pack(side='right')

    def _prompt_vdd_install(self, status=None):
        st = status or tvsync_display.detect_vdd_status()
        msg = (st.hint + '\n\n' + (
            '点击「是」将以管理员权限启动本地驱动安装程序。' if st.local_installer
            else '点击「是」将打开开源 Virtual Display Driver 官方下载页（安装后再使用扩展屏）。'
        ))
        if messagebox.askyesno('需要虚拟显示器驱动（扩展屏）', msg, parent=self.root):
            ok, info = tvsync_display.install_vdd_guided(st.local_installer or None)
            self._log('— ' + info)
            if not ok:
                messagebox.showerror('虚拟显示器驱动', info, parent=self.root)

    def start_pc_cast(self, mode=None, preset=None, audio=None):
        """把电脑画面与系统声音低延迟投送到电视（完全复制 / 扩展屏）。"""
        if self.active or self.mirroring or self.casting:
            return
        cfg = tvsync.load_cfg()
        m = (mode or cfg.get('cast_mode', 'duplicate')).strip().lower()
        p = preset or cfg.get('cast_preset', 'smooth')
        a = bool(cfg.get('cast_audio', True) if audio is None else audio)

        self.casting, self.cast_stop, self.powered_off = True, False, False
        self.active_row = 2
        self._vol = None
        self._set_tv_muted(False)
        if hasattr(self, 'cast_row'):
            self.cast_row.set_badge('扩展' if m == 'extend' else '复制')
        self._busy(True)
        mode_cn = '扩展屏' if m == 'extend' else '复制屏'
        self._raw_status = '正在准备电视接收端与采集通道…'
        self._render_status()
        self.mode.set('正在启动电脑%s投屏…' % mode_cn)
        self._log('— 开始把电脑以「%s」模式投到电视（声音%s）。' % (mode_cn, '开' if a else '关'))
        threading.Thread(target=self._cast_worker, args=(m, p, a), daemon=True).start()

    def _cast_worker(self, mode, preset, audio_enabled):
        sess = audio = None
        try:
            args = argparse.Namespace(**self.base)
            cfg = tvsync.load_cfg()
            tv = tvsync.find_tv(args, cfg, tvsync.local_ip_for('223.5.5.5'))
            tvsync.save_cfg(cfg)
            self.q.put(('adb_used', ''))
            audio = tv.audio = tvsync.AudioState(tv.ip)
            self.q.put(('cast_tv', tv))

            def on_stats(st):
                st = dict(st)
                st['tv_name'] = tv.name
                self.q.put(('cast_ready', st))

            sess = tvsync_cast.PcScreenCastSession(
                tv_ip=tv.ip,
                mode=mode,
                preset=preset,
                audio_enabled=audio_enabled,
                port=tvsync.SCREEN_PORT,
                ffmpeg_path=tvsync.FFMPEG,
                ensure_companion_fn=tvsync.ensure_tv_banner,
                start_receiver_fn=tvsync.start_tv_screen_receiver,
                stop_receiver_fn=tvsync.stop_tv_screen_receiver,
                adb_forward_fn=tvsync.adb_forward_port,
                adb_unforward_fn=tvsync.adb_remove_forward,
                on_log=lambda m: self.q.put(('log', '— ' + m)),
                on_stats=on_stats,
            )
            self.q.put(('cast_session', sess))
            sess.start()
            sess.wait()
        except tvsync_display.VddRequiredError as e:
            self.q.put(('cast_vdd_missing', e.status))
        except (tvsync.UserError, FileNotFoundError, OSError) as e:
            self.q.put(('error', str(e)))
        except Exception:
            self.q.put(('error', traceback.format_exc()))
        finally:
            if sess is not None:
                sess.stop()
            if audio is not None:
                audio.close()
            self.q.put(('cast_done', ''))

    def stop_pc_cast(self):
        self.cast_stop = True
        sess = self.cast_session
        if sess is not None:
            threading.Thread(target=sess.stop, daemon=True).start()

    def _cast_idle(self):
        tv, self.cast_tv = self.cast_tv, None
        if tv is not None and tv.audio is not None:
            tv.audio.close()
        self.casting, self.cast_session, self.cast_stop = False, None, False
        self.active_row = None
        self._vol = None
        self._set_tv_muted(False)
        self._busy(False)
        pending, self._pending_video = self._pending_video, None
        self._raw_status = ''
        if pending and not self._closing:
            self.start(pending)
            return
        if not self._closing:
            self.mode.set(tvsync.NOTE_POWER_DONE if self.powered_off else '已结束。可以重新选择下面的事。')
            self._log('— 电脑投屏已结束，显示拓扑已恢复。')
        self._render_status()

    # ---------- 会话 ----------
    def start(self, video):
        if self.active or self.mirroring or self.casting:
            return
        while True:  # 清掉上一次没处理完的命令
            try:
                tvsync.CMDS.get_nowait()
            except queue.Empty:
                break
        args = argparse.Namespace(**self.base)
        args.video, args.gui, args.debug, args.exit_after = video, True, False, 0
        args.unmute = not self.muted
        self.active, self._closing, self.powered_off = True, False, False
        self.active_row = 0 if video else None
        name = '' if not video else os.path.basename(video)
        self._raw_status = ''
        self._render_status()
        self._vol = None
        self._set_tv_muted(False)
        self.mode.set('正在连接电视…' if not video else '正在连接电视并推送「%s」…' % name)
        self._busy(True)
        self._log('— ' + ('开始跟随电视。' if not video else '开始播放「%s」。' % name))

        def run():
            try:
                tvsync.run_session(args, video)
            except tvsync.UserError as e:
                self.q.put(('error', str(e)))
            except Exception:
                self.q.put(('error', traceback.format_exc()))
            finally:
                self.q.put(('done', ''))

        self.worker = threading.Thread(target=run, daemon=True)
        self.worker.start()

    def _volume_loop(self):  # 保险：每 2 秒把电视的真实音量/静音报给界面（平时靠读数一变就推送）
        while not self._stop_evt.wait(2.0):
            state = self._real_volume()
            if state:
                self.q.put(('volume', state))

    def _current_tv(self):
        """此刻遥控器在管的那台电视：电脑投屏/镜像时是对应电视，否则是会话里的电视。"""
        if self.casting:
            return self.cast_tv
        return self.mirror_tv if self.mirroring else (tvsync.CURRENT.get('tv') if self.active else None)

    def _real_volume(self):
        """此刻电视真实的 (音量 或 None, 是否静音)；没在管电视时返回 None。"""
        tv = self._current_tv()
        try:
            return tv.volume_state() if tv is not None else None
        except Exception:
            return None

    def _hook_audio(self):
        """把"读数一变就通知界面"接到通道上（每台电视各接一次），按键后界面几乎立刻刷新。"""
        tv = self._current_tv()
        audio = tv.audio if tv is not None else None
        if audio is not None and audio.on_change is None:
            audio.on_change = lambda _state: self.q.put(('volume', tv.volume_state()))
            self.q.put(('volume', tv.volume_state()))  # 把现成的读数先报上去

    def poll(self):
        self.drain()
        self._poll_id = self.root.after(150, self._poll_cb)

    def drain(self):
        """处理后台线程发来的事件。"""
        try:
            while True:
                kind, val = self.q.get_nowait()
                if kind == 'log':
                    self._log(val)
                elif kind == 'status':
                    self._raw_status = val
                    self._render_status()
                elif kind == 'volume' and (self.active or self.mirroring or self.casting):
                    # (真实音量 或 None, 是否静音)。调试口没开时读不到真实音量，就显示 —，免得显示一个不对的数字。
                    # 会话已经结束才姗姗来迟的读数不要，不然会把"—"又盖成数字
                    self._vol, muted = val
                    self._set_tv_muted(bool(muted))
                    self.vol_down_key.state(['!disabled'] if self._vol_down_usable() else ['disabled'])
                elif kind == 'error':
                    self._log('出错：' + val)
                    messagebox.showerror('出错了', val if len(val) <= 400 else val[:400] + '\n…（完整信息请点"说明"）',
                                         parent=self.root)
                elif kind == 'done':
                    self._idle()
                elif kind == 'adb_used':
                    self.adb_used = True
                elif kind == 'mirror_ready':
                    self.mode.set('正在镜像「%s」的屏幕画面；关掉镜像小窗或点"停止"结束' % val)
                elif kind == 'mirror_proc':
                    self.mirror = val
                    if self.mirror_stop and val.poll() is None:  # 窗口还没起来就点了停止
                        threading.Thread(target=tvsync.close_mirror, args=(val,), daemon=True).start()
                elif kind == 'mirror_tv':
                    self.mirror_tv = val
                elif kind == 'mirror_log':
                    self._log('镜像：' + val)
                elif kind == 'mirror_done':
                    self._mirror_idle()
                elif kind == 'cast_tv':
                    self.cast_tv = val
                elif kind == 'cast_session':
                    self.cast_session = val
                    if self.cast_stop:
                        threading.Thread(target=val.stop, daemon=True).start()
                elif kind == 'cast_ready':
                    mode_cn = '扩展屏' if val.get('mode') == 'extend' else '复制屏'
                    self.mode.set('电脑%s已投到「%s」；点击「停止」自动恢复' % (mode_cn, val.get('tv_name', '电视')))
                    aud_txt = '声音开' if val.get('audio') else '仅画面'
                    enc_txt = val.get('encoder_label') or ''
                    parts = [mode_cn, '%dx%d' % (val.get('width', 1280), val.get('height', 720)),
                             '%dfps' % val.get('fps', 30)]
                    if enc_txt:
                        parts.append(enc_txt)
                    parts.append(aud_txt)
                    self._raw_status = ' · '.join(parts)
                    self._render_status()
                elif kind == 'cast_vdd_missing':
                    self._prompt_vdd_install(val)
                elif kind == 'cast_done':
                    self._cast_idle()
                elif kind == 'settings_scan' and self._settings_scan_cb:
                    self._settings_scan_cb(val)
                elif kind == 'settings_probe' and self._settings_probe_cb:
                    self._settings_probe_cb(val)
                elif kind == 'conn_scan' and self._conn_scan_cb:
                    self._conn_scan_cb(val)
                elif kind == 'conn_probe' and self._conn_probe_cb:
                    self._conn_probe_cb(val)
                elif kind == 'banner_done' and self._banner_cb:
                    self._banner_cb(val)
                elif kind == 'power_done':
                    if val:
                        self.powered_off = True
                        self._log('— ' + tvsync.NOTE_POWER_DONE)
                        if not self.active and not self.mirroring and not self.casting:
                            self.mode.set(tvsync.NOTE_POWER_DONE)
                    else:
                        messagebox.showerror('电视没有应答', tvsync.NOTE_POWER_FAIL, parent=self.root)
        except queue.Empty:
            pass
        self._tick_timers()
        if self._timer_summary():
            self._render_status()
        if self.active or self.mirroring or self.casting:
            self._hook_audio()
        tv, video = tvsync.CURRENT.get('tv'), tvsync.CURRENT.get('video')
        if self.active and tv is not None:
            self.mode.set('跟随模式：正在同步「%s」上播放的内容' % tv.name if not video else
                          '正在电视「%s」上播放：%s' % (tv.name, os.path.basename(video)))
            self._update_episode_btns()

    def _idle(self):
        self.active = False
        self.active_row = None
        self.pause_after_ep = False
        self.power_after_ep = False
        rest = self.stream.drain()  # 最后那条没发完的状态行
        self._raw_status = ''
        self._vol = None
        self._set_tv_muted(False)
        self._busy(False)
        ended_reason = tvsync.CURRENT.get('ended_reason')
        tvsync.CURRENT['ended_reason'] = None
        pending, self._pending_video = self._pending_video, None
        if pending and not self._closing:
            for line in rest:
                self._log(line)
            self.start(pending)
            return
        if not self._closing:
            for line in rest:
                self._log(line)
            if ended_reason == 'power_off':
                self._trigger_timed_power_off()
            self.mode.set(tvsync.NOTE_POWER_DONE if self.powered_off else '已结束。可以重新选择下面的事。')
            self._log('— 已结束。')
        self._render_status()

    # ---------- 关闭 ----------
    def close(self):
        self.stop_mirror()
        self.stop_pc_cast()
        if self.worker and self.worker.is_alive():
            self._closing, self._waited = True, 0.0
            self.send('q')  # 让会话自己收尾（推送模式下会停止电视）
            self._log('— 正在结束…')
            self.root.after(250, self._wait_cb)
        else:
            self._finish()

    def _wait_end(self):
        if not self.worker.is_alive():
            self._finish()
        elif self._waited >= 3.0:  # 等不及了：直接把小窗关掉，推送模式下再停止电视
            mpv, tv, video = tvsync.CURRENT.get('mpv'), tvsync.CURRENT.get('tv'), tvsync.CURRENT.get('video')
            if mpv:
                mpv.close()
            if tv and video:
                try:
                    tv.avt('Stop')
                except Exception:
                    pass
            self._finish()
        else:
            self._waited += 0.25
            self.root.after(250, self._wait_cb)

    def _finish(self):
        """关窗口之前：先把后台发来的事件处理完、界面回到空闲，再取消还没触发的定时器。"""
        self._stop_evt.set()
        self.drain()
        if self.active:
            self._idle()
        self.root.after_cancel(self._poll_id)
        if self._power_timer is not None:  # 「关机」还在等着第二下：不用等了
            self.root.after_cancel(self._power_timer)
        self._quit()

    def _quit(self):
        self._closing = True
        self._stop_evt.set()
        if hasattr(self, '_frost_dirty'):
            self._frost_dirty.set()
        if getattr(self, '_frost_after_id', None) is not None:
            try:
                self.root.after_cancel(self._frost_after_id)
            except Exception:
                pass
            self._frost_after_id = None
        if hasattr(self, 'tooltip'):
            self.tooltip.destroy()
        if self.cast_session is not None:
            try:
                self.cast_session.stop()
            except Exception:
                pass
        self._mirror_keys.close(drain=False, timeout=1.0)
        if self.adb_used or tvsync.adb_was_used():  # 仅断开本工具连过的电视，无其他设备时再收掉后台服务
            tvsync.adb_cleanup()
        self.root.destroy()


def _should_reconnect_mirror(returncode, manual_stop, had_disconnect_err, attempt, max_retries=3, enabled=True):
    """镜像进程结束时，是否应当自动重连（用户主动关窗或点停止绝不重连）。"""
    if not enabled or manual_stop or attempt >= max_retries:
        return False
    return bool(had_disconnect_err or returncode not in (0, None))


def _virtual_screen_bounds(root):
    """获取 Windows 虚拟桌面边界 (vx, vy, vw, vh)，兼容多屏及副屏负坐标。"""
    try:
        vx = int(_user.GetSystemMetrics(76))  # SM_XVIRTUALSCREEN
        vy = int(_user.GetSystemMetrics(77))  # SM_YVIRTUALSCREEN
        vw = int(_user.GetSystemMetrics(78))  # SM_CXVIRTUALSCREEN
        vh = int(_user.GetSystemMetrics(79))  # SM_CYVIRTUALSCREEN
        if vw > 0 and vh > 0:
            return vx, vy, vw, vh
    except Exception:
        pass
    return 0, 0, root.winfo_screenwidth(), root.winfo_screenheight()


def _valid_window_pos(x, y, w, h, bounds):
    """检查记忆的窗口位置是否仍在虚拟桌面可见范围 bounds=(vx, vy, vw, vh) 内。"""
    vx, vy, vw, vh = bounds
    return x + w > vx + 40 and x < vx + vw - 60 and y >= vy and y < vy + vh - 60


def u(v, s):
    """逻辑像素 → 实际像素（供模块级代码使用）。"""
    return round(v * s)


def run(args=None):
    """打开遥控器。args 是 tvsync.py 解析好的命令行参数（拖动视频到启动图标上时带着视频路径）。"""
    if not HAVE_TK:
        return _no_gui(TK_ERR)
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # 高分屏下文字才清晰
    except Exception:
        pass
    root = tk.Tk()
    App(root, base_args=args, video=args.video if args else None)
    root.mainloop()
