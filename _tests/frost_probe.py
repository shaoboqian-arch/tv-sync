"""磨砂效果原型：验证三种做法在这台电脑上的实际观感（需配一个彩色背景窗，然后截屏对比）。

    python frost_probe.py <variant> <out.png>
    variant: key      只用"透明色"挖空 + 亚克力模糊
             alpha    整窗半透明 + 亚克力模糊
             both     整窗半透明 + 透明色挖圆角 + 亚克力模糊
"""
import ctypes
import os
import struct
import sys
import time
import zlib

import tkinter as tk

ctypes.windll.shcore.SetProcessDpiAwareness(1)
variant, out = sys.argv[1], sys.argv[2]
KEY = '#000000'
X, Y, W, H = 600, 300, 380, 420

# 彩色背景窗：盖住将被截屏的区域，这样截屏里只会看到它和原型窗
bg = tk.Tk()
bg.overrideredirect(True)
bg.geometry('%dx%d+%d+%d' % (W + 200, H + 200, X - 100, Y - 100))
colors = ['#e74c3c', '#f1c40f', '#2ecc71', '#3498db', '#9b59b6', '#e67e22', '#1abc9c', '#e84393']
for i in range(40):
    tk.Label(bg, bg=colors[i % len(colors)], text='彩色背景 ABCDEFG 1234567890 ▏测试磨砂效果 ▏' * 3,
             fg='white', font=('Microsoft YaHei UI', 14), anchor='w').pack(fill='x', expand=True)
bg.update()

root = tk.Tk()
root.overrideredirect(True)
root.geometry('%dx%d+%d+%d' % (W, H, X, Y))
root.config(bg=KEY)
root.attributes('-topmost', True)
cv = tk.Canvas(root, width=W, height=H, bg=KEY, highlightthickness=0)
cv.pack()
cv.create_rectangle(20, 20, W - 20, H - 20, fill='#202024', outline='')
cv.create_text(W / 2, H / 2, text='原型：' + variant + '\n磨砂效果测试', fill='white', font=('Microsoft YaHei UI', 16, 'bold'))
root.update_idletasks()
hwnd = ctypes.windll.user32.GetParent(root.winfo_id())


class AccentPolicy(ctypes.Structure):
    _fields_ = [('AccentState', ctypes.c_uint), ('AccentFlags', ctypes.c_uint), ('GradientColor', ctypes.c_uint),
                ('AnimationId', ctypes.c_uint)]


class Wca(ctypes.Structure):
    _fields_ = [('Attribute', ctypes.c_int), ('Data', ctypes.POINTER(AccentPolicy)), ('SizeOfData', ctypes.c_int)]


def acrylic(h, tint):
    policy = AccentPolicy(4, 0, tint, 0)  # 4 = ACCENT_ENABLE_ACRYLICBLURBEHIND
    data = Wca(19, ctypes.pointer(policy), ctypes.sizeof(policy))
    ok = ctypes.windll.user32.SetWindowCompositionAttribute(ctypes.c_void_p(h), ctypes.byref(data))
    return ok


GWL_EXSTYLE, WS_EX_LAYERED = -20, 0x00080000
user = ctypes.windll.user32
if variant == 'key':
    root.attributes('-transparentcolor', KEY)
    root.update()
    print('acrylic ok:', acrylic(hwnd, 0xD9141414))
elif variant == 'alpha':
    root.attributes('-alpha', 0.8)
    root.update()
    print('acrylic ok:', acrylic(hwnd, 0xD9141414))
elif variant == 'both':
    root.attributes('-transparentcolor', KEY)  # 先让 Tk 把窗口设成"分层窗口"
    root.update()
    style = user.GetWindowLongW(hwnd, GWL_EXSTYLE)
    user.SetWindowLongW(hwnd, GWL_EXSTYLE, style & ~WS_EX_LAYERED)  # 清掉再设，才允许第二次设置属性
    user.SetWindowLongW(hwnd, GWL_EXSTYLE, style | WS_EX_LAYERED)
    LWA_COLORKEY, LWA_ALPHA = 1, 2
    ok = user.SetLayeredWindowAttributes(hwnd, 0, 204, LWA_COLORKEY | LWA_ALPHA)  # 80% 不透明 + 透明色
    print('both flags ok:', ok, 'last error:', ctypes.GetLastError())
    root.update()
    print('acrylic ok:', acrylic(hwnd, 0xD9141414))
root.update()
time.sleep(1.5)

# 截屏这块区域（背景窗完全盖住了它）
gdi32 = ctypes.windll.gdi32
hdc = user.GetDC(0)
mdc = gdi32.CreateCompatibleDC(hdc)
bmp = gdi32.CreateCompatibleBitmap(hdc, W + 120, H + 120)
gdi32.SelectObject(mdc, bmp)
gdi32.BitBlt(mdc, 0, 0, W + 120, H + 120, hdc, X - 60, Y - 60, 0x00CC0020)  # SRCCOPY


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [('biSize', ctypes.c_uint32), ('biWidth', ctypes.c_int32), ('biHeight', ctypes.c_int32),
                ('biPlanes', ctypes.c_uint16), ('biBitCount', ctypes.c_uint16), ('biCompression', ctypes.c_uint32),
                ('biSizeImage', ctypes.c_uint32), ('biXPelsPerMeter', ctypes.c_int32), ('biYPelsPerMeter', ctypes.c_int32),
                ('biClrUsed', ctypes.c_uint32), ('biClrImportant', ctypes.c_uint32)]


w, h = W + 120, H + 120
buf = ctypes.create_string_buffer(w * h * 4)
bi = BITMAPINFOHEADER(ctypes.sizeof(BITMAPINFOHEADER), w, -h, 1, 32, 0, 0, 0, 0, 0, 0)
gdi32.GetDIBits(mdc, bmp, 0, h, buf, ctypes.byref(bi), 0)
raw = bytearray(buf.raw)
# BGRA -> RGBA
for i in range(0, len(raw), 4):
    raw[i], raw[i + 2] = raw[i + 2], raw[i]
rows = [b'\x00' + bytes(raw[y * w * 4:(y + 1) * w * 4]) for y in range(h)]


def chunk(t, d):
    return struct.pack('>I', len(d)) + t + d + struct.pack('>I', zlib.crc32(t + d) & 0xffffffff)


png = (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 6, 0, 0, 0))
       + chunk(b'IDAT', zlib.compress(b''.join(rows), 6)) + chunk(b'IEND', b''))
open(out, 'wb').write(png)
print('saved', out, os.path.getsize(out), 'bytes')
root.destroy()
bg.destroy()
