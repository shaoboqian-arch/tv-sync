#!/usr/bin/env python3
"""tvsync —— 电视（DLNA）播放视频，电脑上用 mpv 小窗同步跟播。

用法：把视频拖到「拖动视频到这里.bat」上，或运行
    python tvsync.py "D:\\片源\\电影.mkv" [--size 480x270] [--unmute]

原理：电脑临时起一个 HTTP 服务把视频文件提供给电视，电视自己解码播放（画质无损）；
电脑上的 mpv 小窗不断读取电视上报的播放进度并跟随，所以两边始终保持同步。
"""
__version__ = '1.5.3'  # 版本号：和 git 标签（v1.5.3）一一对应，发新版本时两处一起改

import argparse
import base64
import ctypes
import ipaddress
import json
import msvcrt
import os
import queue
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.sax.saxutils import escape, unescape

import tv_connector

HERE = tv_connector.bundle_dir()
APP_DATA_DIR = tv_connector.data_dir()
MPV = tv_connector.resolve_tool('mpv') or os.path.join(HERE, 'mpv', 'mpv.exe')
MPV_CONF = os.path.join(HERE, 'mpv-conf')  # 小窗的配置目录：里面是中文右键菜单 menu.conf
SCRCPY = tv_connector.resolve_tool('scrcpy') or os.path.join(HERE, 'scrcpy', 'scrcpy.exe')  # 安卓屏幕镜像工具（镜像电视的全部画面用）
SDK_ADB = os.path.expandvars(r'%LOCALAPPDATA%\Android\Sdk\platform-tools\adb.exe')  # 系统标准位置的 adb，优先用
ADB = tv_connector.resolve_tool('adb') or (SDK_ADB if os.path.isfile(SDK_ADB) else os.path.join(HERE, 'scrcpy', 'adb.exe'))
FFMPEG = tv_connector.resolve_tool('ffmpeg') or os.path.join(tv_connector.app_dir(), 'ffmpeg', 'ffmpeg.exe')
ADB_PORT = 5555  # 电视打开安卓"USB 调试"后监听的默认端口
AUDIO_QUERY = "dumpsys audio | grep -A4 -- '- STREAM_MUSIC:' | grep -E 'Muted|Current'"  # 读电视真实音量的调试命令
KEY_PORTS = (7778, 7779)  # 电视自带的按键服务（等同实体遥控器），不同机型端口不同
NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW：从没有控制台的程序启动命令行工具时，别弹出黑窗口
CFG_PATH = os.path.join(APP_DATA_DIR, 'tvsync.cfg.json')
LOG_PATH = os.path.join(APP_DATA_DIR, 'tvsync.log')
_LOG_MAX_BYTES = 512 * 1024
_LOG_LOCK = threading.Lock()
_ADB_LOCK = threading.Lock()
_ADB_TOUCHED = set()
_STOP = object()
PIPE = r'\\.\pipe\tvsync-mpv-%d' % os.getpid()
RATE = 12 * 1024 * 1024  # 提供给电视的最大速率（字节/秒），避免占满 Wi-Fi

AVT = 'urn:schemas-upnp-org:service:AVTransport:1'
RC = 'urn:schemas-upnp-org:service:RenderingControl:1'

CMDS = queue.Queue()  # 图形界面按钮投递的命令，名字与键盘按键一一对应
CURRENT = {'tv': None, 'mpv': None, 'video': None, 'after_ep': None, 'ended_reason': None}  # 当前会话状态（图形界面用）


class UserError(Exception):
    """给用户看的错误，原因已经用中文写明。"""

MIME = {
    '.mkv': 'video/x-matroska', '.mp4': 'video/mp4', '.m4v': 'video/m4v', '.mov': 'video/quicktime',
    '.ts': 'video/mp2ts', '.m2ts': 'video/m2ts', '.mts': 'video/mts', '.avi': 'video/x-msvideo',
    '.webm': 'video/webm', '.flv': 'video/x-flv', '.mpg': 'video/mpeg', '.mpeg': 'video/mpeg',
    '.wmv': 'video/x-ms-wmv', '.3gp': 'video/3gpp', '.dat': 'video/dat', '.vob': 'video/mpeg',
}

MSEARCH = ('M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\n'
           'MAN: "ssdp:discover"\r\nMX: 2\r\nST: %s\r\n\r\n')

# 跟随模式下的提示（控制台 / 小窗画面上叠加的一行）
NOTE_NONE = ('电视没有公布正在播放的内容。电视自带 App、机顶盒/直播的画面读不到，'
             '只有"投屏"到电视的内容才能同步。')
NOTE_LOCAL = '电视正在播放 U 盘或电视本机里的文件，电脑读不到这个文件，无法同步。'
NOTE_STREAM = '电脑打不开这个地址：可能带版权保护（DRM），或只允许电视访问。'
NOTE_WAIT = '等待电视开始播放…（只能跟上"投屏"到电视的内容）'
OSD_NONE = '电视没有公布正在播放的内容\n（电视 App、机顶盒的内容读不到）'
OSD_LOCAL = '电视在播 U 盘或本机文件\n电脑读不到，无法同步'
OSD_STREAM = '电脑打不开这个地址\n（可能有版权保护，或只允许电视访问）'
OSD_WAIT = '等待电视开始播放…\n只能跟上"投屏"到电视的内容'
OSD_ATTACH = '正在跟上电视播放的内容…'
OSD_STOP = '电视已停止，等待下一个内容…'
OSD_PUSH = '等待电视起播…'

# 屏幕镜像（需要电视先打开"USB 调试"）的提示
NOTE_DEBUG_CLOSED = ('连不上电视的调试接口（%s:%d）。\n\n'
                     '这台电视还没有打开"USB 调试"，而它是镜像电视全部画面的必经之路。\n'
                     '需要在电视上开启，不同型号的入口不一样，常见的有：\n'
                     '  · 设置 → 关于本机/系统信息 → 连按几次"版本号"，出现"开发者选项"后打开"USB 调试"（有的机型叫"网络调试"）；\n'
                     '  · 或设置里的隐藏菜单（要输密码）。\n'
                     '打不开的话，告诉我电视的具体型号。')
NOTE_UNAUTHORIZED = ('电视还没有授权这台电脑调试。\n\n'
                     '请看一下电视屏幕：如果弹出了"是否允许调试"的提示，用遥控器选"允许/确定"，再点一次镜像。')
NOTE_DEBUG_FAIL = '调试工具连不上电视，原始信息如下：\n%s'

# scrcpy / adb 的英文输出里，需要翻译给用户看的关键词
MIRROR_HINTS = [
    ('unauthorized', '电视还没有授权这台电脑调试：看电视屏幕上的提示，用遥控器选"允许"。'),
    ('offline', '调试接口离线：在电视上把"USB 调试"关掉再打开，然后重试。'),
    ('encoder', '这台电视不支持所需的视频编码功能，无法镜像画面。'),
    ('not found', '调试工具找不到这台电视：确认电视上的"USB 调试"仍然开着。'),
    ('refused', '电视的调试接口拒绝连接：电视上的"USB 调试"没有打开。'),
]

# 关机：等同按实体遥控器的电源键，电视进入待机
POWER_KEY = 'KEY_POWER'  # 电视按键服务里的电源键。名字来自电视自带应用里的键名表（KEY_POWER → 26），它的网页遥控器发的也是它
NOTE_POWER_FAIL = ('电视没有应答关机指令。\n\n'
                   '它可能已经关机（待机），或者网络断了。要开机请用实体遥控器。')
NOTE_POWER_DONE = '关机指令已发出：电视应该已经待机。要开机请用实体遥控器。'

# 屏幕镜像画质三档预设（流畅档与 V1.0/V1.1 默认参数一致）
MIRROR_PRESETS = {
    'low': {'label': '省流', 'max_size': 720, 'bit_rate': '1500K', 'max_fps': 24},
    'smooth': {'label': '流畅', 'max_size': 1024, 'bit_rate': '3M', 'max_fps': 30},
    'sharp': {'label': '清晰', 'max_size': 1440, 'bit_rate': '6M', 'max_fps': 30},
}

# 电视系统导航键（走 7778/7779 按键服务，镜像看电视自带 App 时尤其好用）
TV_NAV_KEYS = {
    'UP': 'KEY_UP',
    'DOWN': 'KEY_DOWN',
    'LEFT': 'KEY_LEFT',
    'RIGHT': 'KEY_RIGHT',
    'OK': 'KEY_OK',
    'BACK': 'KEY_RETURNS',
    'HOME': 'KEY_HOME',
    'MENU': 'KEY_MENU',
    'SOURCE': 'KEY_SOURCE',
}

# 手动输入电视 IP 兜底时探测的常见 DLNA 描述端口与路径
_DLNA_PROBE_PATHS = (
    (38400, '/MediaServer/rendererdevicedesc.xml'),
    (49152, '/description.xml'),
    (49153, '/description.xml'),
    (1234, '/description.xml'),
    (2869, '/upnphost/udhisapi.dll?content=uuid:0'),
)

# 电视伴侣微应用（无桌面图标，整合顶部弹幕 + 电脑画面/声音接收端，首次使用时经 ADB 自动安装与授权）
BANNER_PKG = 'com.tvsync.banner'
BANNER_SERVICE = 'com.tvsync.banner/.BannerService'
SCREEN_ACTIVITY = 'com.tvsync.banner/.ScreenActivity'
SCREEN_PORT = 19890
BANNER_APK = os.path.join(HERE, 'assets', 'tv-banner.apk')
BANNER_VERSION = 4
BANNER_SPEEDS = {'slow': '慢速', 'normal': '适中', 'fast': '快速'}
BANNER_SIZES = {'small': 20, 'medium': 26, 'large': 34}

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # 局域网请求不走代理
_SOAP_LOCK = threading.Lock()
_SOAP_TLS = threading.local()


def tag(xml, name):
    m = re.search(r'<%s[^>]*>(.*?)</%s>' % (name, name), xml or '', re.S)
    return m[1].strip() if m else ''


def hms(sec):
    sec = max(0, int(sec))
    return '%d:%02d:%02d' % (sec // 3600, sec % 3600 // 60, sec % 60)


def format_countdown(sec):
    """将倒计时秒数格式化为 MM:SS（不足一小时）或 H:MM:SS。"""
    sec = max(0, int(sec))
    if sec >= 3600:
        return '%d:%02d:%02d' % (sec // 3600, sec % 3600 // 60, sec % 60)
    return '%02d:%02d' % (sec // 60, sec % 60)


STATE_CN = {'PLAYING': '播放中', 'PAUSED_PLAYBACK': '已暂停', 'STOPPED': '已停止',
            'NO_MEDIA_PRESENT': '没有在播放的内容', 'TRANSITIONING': '缓冲中'}


def state_cn(state):
    return STATE_CN.get(state, state or '连接中…')


def didl_title(meta):
    """从 SOAP 响应里（被转义了两层的）DIDL-Lite 元数据中取出标题。"""
    m = re.search(r'<dc:title[^>]*>(.*?)</dc:title>', unescape(meta or ''), re.S)
    return unescape(m[1].strip(), {'&quot;': '"', '&apos;': "'"}) if m else ''


def attachable(uri):
    """电脑能自己打开的地址：网络流。U 盘/电视本机里的文件路径打不开。"""
    return bool(uri) and uri.lower().startswith(
        ('http://', 'https://', 'rtsp://', 'rtmp://', 'rtp://', 'udp://', 'mms://', 'rtmpt://', 'rtmps://'))


def parse_hms(s):
    m = re.match(r'^(\d+):(\d{1,2}):(\d{1,2})(?:\.(\d+))?$', (s or '').strip())
    if not m:
        return None
    return int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3]) + (float('0.' + m[4]) if m[4] else 0)


def setup_console():
    try:
        ctypes.windll.kernel32.SetConsoleOutputCP(65001)
        ctypes.windll.kernel32.SetConsoleCP(65001)
    except Exception:
        pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass


def read_key():
    try:
        return CMDS.get_nowait()  # 图形界面的按钮
    except queue.Empty:
        pass
    try:
        if not msvcrt.kbhit():
            return None
        ch = msvcrt.getwch()
    except OSError:  # 标准输入不是控制台（例如被管道重定向）
        return None
    if ch in ('\x00', '\xe0'):
        ch = {'H': 'UP', 'P': 'DOWN', 'K': 'LEFT', 'M': 'RIGHT'}.get(msvcrt.getwch().upper(), '')
    return ch


def diag_log(msg):
    """线程安全地写入有界滚动诊断日志（超过 512 KB 滚动到 .1 备份）。"""
    line = '[%s] %s\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), msg)
    with _LOG_LOCK:
        try:
            if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) >= _LOG_MAX_BYTES:
                bak = LOG_PATH + '.1'
                try:
                    os.replace(LOG_PATH, bak)
                except OSError:
                    pass
            with open(LOG_PATH, 'a', encoding='utf-8') as f:
                f.write(line)
        except OSError:
            pass


def atomic_write_json(path, data):
    """原子写入 JSON：同目录写临时文件 -> flush + fsync -> os.replace。"""
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = '%s.%d.%d.tmp' % (path, os.getpid(), threading.get_ident())
    try:
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp, path)
    except OSError:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise


def load_cfg():
    try:
        with open(CFG_PATH, encoding='utf-8') as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_cfg(cfg):
    try:
        atomic_write_json(CFG_PATH, cfg)
    except OSError:
        pass


# ---------- 追剧片单、断点续播与小窗位置记忆 ----------

def natural_sort_key(text):
    """自然排序键：数字段按整数排，保证 EP2 < EP10、第2集 < 第10集。"""
    return [int(p) if p.isdigit() else p.lower() for p in re.split(r'(\d+)', text or '')]


def list_sibling_videos(video_path):
    """列出同目录下所有受支持的视频文件（按自然序排列）。"""
    if not video_path:
        return []
    folder = os.path.dirname(os.path.abspath(video_path))
    if not os.path.isdir(folder):
        return []
    out = []
    try:
        for name in os.listdir(folder):
            full = os.path.join(folder, name)
            if os.path.isfile(full) and os.path.splitext(name)[1].lower() in MIME:
                out.append(full)
    except OSError:
        return []
    out.sort(key=lambda p: natural_sort_key(os.path.basename(p)))
    return out


def neighbor_video(video_path, step=1):
    """返回同目录中相对当前视频偏移 step（-1 上一集 / +1 下一集）的文件路径；越界返回 None。"""
    if not video_path:
        return None
    cur = os.path.normcase(os.path.abspath(video_path))
    items = list_sibling_videos(video_path)
    for i, item in enumerate(items):
        if os.path.normcase(os.path.abspath(item)) == cur:
            j = i + step
            return items[j] if 0 <= j < len(items) else None
    return None


def _resume_key(video_path):
    return os.path.normcase(os.path.abspath(video_path))


def get_resume_pos(cfg, video_path):
    """读取视频的上次播放断点（秒）。不足 5 秒或临近片尾 15 秒内返回 None。"""
    if not video_path or not isinstance(cfg, dict) or not cfg.get('remember_resume', True):
        return None
    res = cfg.get('resume')
    if not isinstance(res, dict):
        return None
    item = res.get(_resume_key(video_path))
    if not isinstance(item, dict):
        return None
    try:
        pos = float(item.get('pos', 0))
        dur = float(item.get('dur', 0) or 0)
    except (TypeError, ValueError):
        return None
    if pos < 5.0 or (dur > 0 and pos >= dur - 15.0):
        return None
    return pos


def update_resume_pos(cfg, video_path, pos, dur=None):
    """更新视频播放断点（超过 100 条淘汰最旧条目，播完近片尾自动清除）。"""
    if not video_path or pos is None or not isinstance(cfg, dict):
        return False
    try:
        pos_f = float(pos)
        dur_f = float(dur or 0)
    except (TypeError, ValueError):
        return False
    res = cfg.get('resume')
    if not isinstance(res, dict):
        res = cfg['resume'] = {}
    key = _resume_key(video_path)
    if dur_f > 0 and pos_f >= dur_f - 15.0:
        return res.pop(key, None) is not None
    if pos_f < 5.0:
        return False
    res[key] = {'pos': round(pos_f, 1), 'dur': round(dur_f, 1), 'updated': int(time.time())}
    if len(res) > 100:
        ordered = sorted(res.items(), key=lambda kv: (kv[1].get('updated', 0) if isinstance(kv[1], dict) else 0))
        for old_k, _ in ordered[:len(res) - 100]:
            res.pop(old_k, None)
    return True


def clear_resume(cfg, video_path=None):
    """清除指定视频或全部视频的续播断点记录。"""
    if not isinstance(cfg, dict):
        return
    if video_path is None:
        cfg['resume'] = {}
    else:
        res = cfg.get('resume')
        if isinstance(res, dict):
            res.pop(_resume_key(video_path), None)


class _RECT(ctypes.Structure):
    _fields_ = [('left', ctypes.c_long), ('top', ctypes.c_long),
                ('right', ctypes.c_long), ('bottom', ctypes.c_long)]


def get_window_rect(pid):
    """获取指定进程首个有效可见窗口的 (x, y, w, h)；找不到返回 None。"""
    if not pid:
        return None
    user32 = ctypes.windll.user32
    found = []
    callback = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)

    def visit(hwnd, _lparam):
        owner = ctypes.c_ulong()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(hwnd):
            rc = _RECT()
            if user32.GetWindowRect(hwnd, ctypes.byref(rc)):
                w, h = rc.right - rc.left, rc.bottom - rc.top
                if w >= 120 and h >= 80:
                    found.append((int(rc.left), int(rc.top), int(w), int(h)))
                    return 0
        return 1

    try:
        user32.EnumWindows(callback(visit), None)
    except Exception:
        return None
    return found[0] if found else None


def load_window_geom(cfg, key, default_size, default_pos=(40, 60)):
    """读取记忆的小窗尺寸与位置，返回 ((w, h), (x, y))。"""
    if not isinstance(cfg, dict) or not cfg.get('remember_window', True):
        return tuple(default_size), tuple(default_pos)
    item = cfg.get(key)
    if not isinstance(item, dict):
        return tuple(default_size), tuple(default_pos)
    try:
        x, y = int(item['x']), int(item['y'])
        w, h = int(item['w']), int(item['h'])
    except (KeyError, TypeError, ValueError):
        return tuple(default_size), tuple(default_pos)
    if not (160 <= w <= 3840 and 90 <= h <= 2160 and -4000 <= x <= 8000 and -2000 <= y <= 4000):
        return tuple(default_size), tuple(default_pos)
    return (w, h), (x, y)


def save_window_geom(cfg, key, rect):
    """把有效的小窗 (x, y, w, h) 存入配置字典。"""
    if not isinstance(cfg, dict) or not rect or len(rect) != 4:
        return False
    try:
        x, y, w, h = int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3])
    except (TypeError, ValueError):
        return False
    if not (160 <= w <= 3840 and 90 <= h <= 2160 and -4000 <= x <= 8000 and -2000 <= y <= 4000):
        return False
    cfg[key] = {'x': x, 'y': y, 'w': w, 'h': h}
    return True


# ---------- 网络 ----------

_RFC1918_NETS = (
    ipaddress.IPv4Network('192.168.0.0/16'),
    ipaddress.IPv4Network('10.0.0.0/8'),
    ipaddress.IPv4Network('172.16.0.0/12'),
)
_EXCLUDED_NETS = (
    ipaddress.IPv4Network('127.0.0.0/8'),
    ipaddress.IPv4Network('169.254.0.0/16'),
    ipaddress.IPv4Network('198.18.0.0/15'),  # Clash / 代理 TUN 常用 fake-ip 网段
    ipaddress.IPv4Network('100.64.0.0/10'),  # CGNAT / Tailscale 等虚拟隧道网段
)


def is_private_lan_ip(ip):
    """是否为标准的 RFC1918 局域网私有 IPv4（排除回环、链路本地及代理 TUN 网段）。"""
    try:
        addr = ipaddress.IPv4Address(ip)
    except ValueError:
        return False
    if any(addr in net for net in _EXCLUDED_NETS):
        return False
    return any(addr in net for net in _RFC1918_NETS)


def _udp_probe_ip(peer):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((peer, 9))
        return s.getsockname()[0]
    finally:
        s.close()


def lan_ipv4_candidates(preferred=None):
    """收集本机可用于局域网发现的 IPv4 候选列表，优先 RFC1918 私网，过滤虚拟 TUN 网卡。"""
    raw = []
    if preferred:
        raw.append(preferred)
    try:
        raw.append(_udp_probe_ip('223.5.5.5'))
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            raw.append(info[4][0])
    except OSError:
        pass

    uniq = []
    for ip in raw:
        if not ip or ip == '0.0.0.0':
            continue
        try:
            addr = ipaddress.IPv4Address(ip)
        except ValueError:
            continue
        if addr.is_loopback or addr.is_link_local:
            continue
        if ip not in uniq:
            uniq.append(ip)

    private = [ip for ip in uniq if is_private_lan_ip(ip)]
    if private:
        return private
    other = [ip for ip in uniq if not any(ipaddress.IPv4Address(ip) in n for n in _EXCLUDED_NETS)]
    return other or uniq


def local_ip_for(peer):
    """本机访问 peer 时使用的 IPv4（不发包）；离线或无默认路由时安全回退。"""
    try:
        return _udp_probe_ip(peer)
    except OSError:
        cands = lan_ipv4_candidates()
        return cands[0] if cands else '127.0.0.1'


def fetch(url, timeout=3):
    with _OPENER.open(url, timeout=timeout) as r:
        return r.read(400000).decode('utf-8', 'replace')


def soap(url, service, action, args='', timeout=None):
    """调用 UPnP 动作。返回 (成功, 响应正文或错误描述, 请求中点的时刻)。"""
    if timeout is None:
        timeout = getattr(_SOAP_TLS, 'timeout', 4)
    body = ('<?xml version="1.0" encoding="utf-8"?>'
            '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
            '<s:Body><u:%s xmlns:u="%s">%s</u:%s></s:Body></s:Envelope>' % (action, service, args, action))
    req = urllib.request.Request(url, data=body.encode('utf-8'), headers={
        'Content-Type': 'text/xml; charset="utf-8"', 'SOAPAction': '"%s#%s"' % (service, action),
        'Connection': 'close'}, method='POST')
    t0 = time.monotonic()
    with _SOAP_LOCK:
        try:
            with _OPENER.open(req, timeout=timeout) as r:
                return True, r.read().decode('utf-8', 'replace'), t0 + (time.monotonic() - t0) / 2
        except urllib.error.HTTPError as e:
            desc = tag(e.read().decode('utf-8', 'replace'), 'errorDescription') or 'HTTP %d' % e.code
            return False, desc, time.monotonic()
        except Exception as e:
            return False, type(e).__name__, time.monotonic()


class TV:
    def __init__(self, name, ip, location, avt_url, rc_url):
        self.name, self.ip, self.location = name, ip, location
        self.avt_url, self.rc_url = avt_url, rc_url
        self.real_muted = False  # 读不到真实静音状态时（调试口没开），自己记着
        self.audio = None        # AudioState：调试口可用时读电视的真实音量和静音

    def avt(self, action, args='', timeout=None):
        return soap(self.avt_url, AVT, action, '<InstanceID>0</InstanceID>' + args, timeout=timeout)

    def seek(self, sec):
        return self.avt('Seek', '<Unit>REL_TIME</Unit><Target>%s</Target>' % hms(sec))

    def press_key(self, key, times=1):
        """给电视发"按键"，等同按实体遥控器（KEY_MUTE、KEY_VOLUMEUP …），一次按 times 下。

        走电视自带的按键服务（7778 端口，部分机型 7779）。投屏接口的音量和静音在这台电视上是另一套账：
        数字会变、电视却照常出声，所以音量和静音都必须走这里。注意这个接口对任何键名都回 200，
        返回 True 只代表请求发出去了，不代表电视执行了。
        """
        ok = False
        for _ in range(times):
            for port in KEY_PORTS:
                try:
                    req = urllib.request.Request('http://%s:%d/%s..controller' % (self.ip, port, key),
                                                 data=b'', method='POST')
                    with _OPENER.open(req, timeout=4) as r:
                        ok = r.status == 200
                        break
                except Exception:
                    continue
            time.sleep(0.2)
        return ok

    def toggle_mute(self):
        """按一下电视的静音键（切换）。返回按下之后电视是否静音：读得到真实状态时以它为准，否则自己记。"""
        was = self.volume_state()[1]
        self.press_key('KEY_MUTE')
        state = self.audio.after_press(1.5) if self.audio else None
        self.real_muted = state[1] if state else not was
        return self.real_muted

    def volume_step(self, up):
        """音量加/减 5 格（每按一下变 1 格）。和普通遥控器一样：调大音量会自动取消静音。"""
        self.press_key('KEY_VOLUMEUP' if up else 'KEY_VOLUMEDOWN', 5)
        if up:
            self.real_muted = False
        if self.audio:
            self.audio.wake()  # 让界面上的数字马上刷新

    def volume_state(self):
        """电视真实的 (音量, 是否静音)。读不到真实音量时音量为 None。"""
        live = self.audio.latest() if self.audio else None
        if live:
            self.real_muted = live[1]
            return live
        return None, self.real_muted


class AudioState:
    """通过调试口读电视真实的音量和静音状态。

    电视的真实音量由它自己的服务管理，投屏接口报的数字与之无关（会出现"显示 0 却还在响"），
    所以要读真实状态只能走调试口。调试口不可用时 latest() 返回 None，界面退回到"只按键、不显示数字"。

    每秒读一次；刚按过音量/静音键时可以叫它马上重读（wake / after_press），界面不用干等。
    读数一变就调用 on_change，界面靠它立刻刷新，不需要自己来回轮询。
    """

    def __init__(self, ip):
        self.ip, self.serial = ip, '%s:%d' % (ip, ADB_PORT)
        self.lock, self.value, self.reads = threading.Lock(), None, 0
        self.stop_evt, self.wake_evt = threading.Event(), threading.Event()
        self.reading = False
        self.on_change = None  # 读数变化时的回调：on_change((音量, 是否静音) 或 None)
        self.events = []  # 诊断用：什么时候读不到、什么时候恢复
        self.odd = []     # 诊断用：没认出来的输出行（正常情况下是空的）
        threading.Thread(target=self._loop, daemon=True).start()

    def _read(self):
        """读一次电视的音乐声道（"default" 那一项才是电视的真实音量）。读不到返回 None。"""
        _mark_adb_touched(self.serial)
        try:
            r = subprocess.run([ADB, '-s', self.serial, 'shell', AUDIO_QUERY], stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=6, creationflags=NO_WINDOW)
        except (OSError, subprocess.TimeoutExpired):
            return None
        muted = volume = None
        for raw in r.stdout.decode('utf-8', 'replace').splitlines():
            line = raw.strip()
            if line.startswith('Muted:'):
                muted = line.endswith('true')
            elif line.startswith('Current:'):
                m = re.search(r'\(default\):\s*(\d+)', line)
                if m:
                    volume = int(m.group(1))
        if muted is None or volume is None:  # 没认出来：把原始输出留一笔，方便以后查
            for line in (r.stdout + r.stderr).decode('utf-8', 'replace').splitlines()[-3:]:
                if line.strip():
                    del self.odd[:-5]
                    self.odd.append((time.monotonic(), line.strip()[:160]))
            return None
        return volume, muted

    def _add_event(self, kind):
        self.events.append((time.monotonic(), kind))
        if len(self.events) > 50:
            del self.events[:-50]

    def _publish(self, state):
        with self.lock:
            changed, self.value, self.reads = state != self.value, state, self.reads + 1
            callback = self.on_change if changed else None
        if callback is not None:
            callback(state)

    def _loop(self):
        fails = 0
        while not self.stop_evt.is_set():
            self.reading = True
            try:
                state = self._read()
            finally:
                self.reading = False
            if state is None:
                fails += 1
                self._publish(None)  # 读不到就清掉，别让界面留着一个旧数字
                if fails % 5 == 1:  # 头一次和之后每 5 次：确认调试口还通不通
                    self._add_event('读不到')
                    if not (debug_port_open(self.ip, 1.0) and adb_state(self.ip)[0] == 'ok'):
                        fails = 0
                        self.stop_evt.wait(5)  # 调试口没开或断开了：过一会儿再试
                        continue
                self.stop_evt.wait(1)
                continue
            if fails:
                self._add_event('恢复')
            fails = 0
            self._publish(state)
            self.wake_evt.wait(1.0)
            self.wake_evt.clear()

    def latest(self):
        with self.lock:
            return self.value

    def wake(self):
        """刚按过音量/静音键：下一次读取马上进行，不用等满一秒。"""
        self.wake_evt.set()

    def after_press(self, timeout=1.5):
        """刚按过键：等一次"按键之后才开始"的新读数（最多 timeout 秒）。等不到返回 None。"""
        stale = 1 if self.reading else 0  # 按键时正在进行的那一次读的可能是按键前的状态，不算
        with self.lock:
            target = self.reads + 1 + stale
        self.wake_evt.set()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not self.stop_evt.is_set():
            with self.lock:
                if self.reads >= target:
                    return self.value
            time.sleep(0.05)
        return None

    def close(self):
        self.stop_evt.set()
        self.wake_evt.set()


def parse_renderer(ip, location, timeout=3):
    try:
        xml = fetch(location, timeout)
    except Exception:
        return None
    urls = {}
    for block in re.findall(r'<service>(.*?)</service>', xml, re.S):
        urls[tag(block, 'serviceType').split(':')[-2]] = urllib.parse.urljoin(location, tag(block, 'controlURL'))
    if 'AVTransport' not in urls:
        return None
    return TV(tag(xml, 'friendlyName') or ip, ip, location, urls['AVTransport'], urls.get('RenderingControl'))


def discover_tvs(my_ip):
    """SSDP 搜索 DLNA 渲染器：先组播，再逐个单播（路由器常过滤组播）。返回 [(ip, 描述文件地址)]。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(my_ip))
        s.bind((my_ip, 0))
    except OSError:
        s.close()
        return []
    s.settimeout(0.3)
    query = (MSEARCH % 'urn:schemas-upnp-org:device:MediaRenderer:1').encode()
    try:
        try:
            s.sendto(query, ('239.255.255.250', 1900))
        except OSError:
            pass
        base = my_ip.rsplit('.', 1)[0]  # 按 /24 网段扫
        for i in range(1, 255):
            try:
                s.sendto(query, ('%s.%d' % (base, i), 1900))
            except OSError:
                continue
        found, last_new, deadline = {}, time.monotonic(), time.monotonic() + 7
        while time.monotonic() < deadline:
            try:
                data, addr = s.recvfrom(65535)
            except socket.timeout:
                if found and time.monotonic() - last_new > 1.5:
                    break
                continue
            except OSError:
                break
            m = re.search(r'(?im)^LOCATION\s*:\s*(\S+)', data.decode('utf-8', 'replace'))
            if m:
                key = (addr[0], m[1].rstrip('\r'))
                if key not in found:
                    found[key] = None
                    last_new = time.monotonic()
        return list(found)
    finally:
        s.close()


def list_saved_devices(cfg):
    """返回配置里清洗后的已保存电视列表。"""
    if not isinstance(cfg, dict):
        return []
    raw = cfg.get('devices')
    if not isinstance(raw, list):
        return []
    out, seen = [], set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        ip = str(item.get('ip') or '').strip()
        loc = str(item.get('location') or '').strip()
        if not ip or not loc or ip in seen:
            continue
        seen.add(ip)
        out.append({
            'name': str(item.get('name') or ip),
            'ip': ip,
            'location': loc,
            'last_seen': int(item.get('last_seen') or 0),
        })
    return out


def remember_device(cfg, tv):
    """把发现/连接过的电视记住（按 IP 去重并置顶，最多保留 10 台，并同步 tv_profiles）。"""
    if not isinstance(cfg, dict) or tv is None:
        return
    devices = [d for d in list_saved_devices(cfg) if d['ip'] != tv.ip]
    now = int(time.time())
    devices.insert(0, {
        'name': tv.name or tv.ip,
        'ip': tv.ip,
        'location': tv.location,
        'last_seen': now,
    })
    cfg['devices'] = devices[:10]
    cfg['tv_location'] = tv.location
    profiles = dict(cfg.get('tv_profiles') or {}) if isinstance(cfg.get('tv_profiles'), dict) else {}
    old = profiles.get(tv.ip) if isinstance(profiles.get(tv.ip), dict) else {}
    info = tv_connector.TvDeviceInfo.from_dict(old) if old else tv_connector.TvDeviceInfo(ip=tv.ip)
    info.ip = tv.ip
    info.name = tv.name or info.name or tv.ip
    info.dlna_location = getattr(tv, 'location', '') or info.dlna_location
    info.avt_url = getattr(tv, 'avt_url', '') or info.avt_url
    info.rc_url = getattr(tv, 'rc_url', '') or info.rc_url
    info.last_seen = float(now)
    if info.avt_url:
        info.capabilities['dlna'] = True
    profiles[tv.ip] = info.to_dict()
    cfg['tv_profiles'] = profiles


def _ssdp_probe_host(ip, my_ip=None, timeout=1.5):
    """向指定单个 IP 发送定向单播 SSDP 探测，返回描述文件 URL 列表。"""
    bind_ip = my_ip or local_ip_for(ip)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.bind((bind_ip, 0))
    except OSError:
        try:
            s.bind(('0.0.0.0', 0))
        except OSError:
            s.close()
            return []
    s.settimeout(0.25)
    query = (MSEARCH % 'urn:schemas-upnp-org:device:MediaRenderer:1').encode()
    locs = []
    try:
        try:
            s.sendto(query, (ip, 1900))
        except OSError:
            return []
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                data, _addr = s.recvfrom(65535)
            except socket.timeout:
                if locs:
                    break
                continue
            except OSError:
                break
            m = re.search(r'(?im)^LOCATION\s*:\s*(\S+)', data.decode('utf-8', 'replace'))
            if m:
                loc = m[1].rstrip('\r')
                if loc not in locs:
                    locs.append(loc)
        return locs
    finally:
        s.close()


def _looks_like_ip_or_url(text):
    t = (text or '').strip()
    if t.lower().startswith(('http://', 'https://')):
        return True
    host = t.split(':', 1)[0]
    try:
        ipaddress.IPv4Address(host)
        return True
    except ValueError:
        return False


def probe_tv_by_ip(target, my_ip=None, timeout=2.0):
    """按手动输入的 IP、IP:端口 或完整描述 URL 探测电视（绕过路由器组播/扫描隔离）。"""
    t = (target or '').strip()
    if not t:
        return None
    if t.lower().startswith(('http://', 'https://')):
        host = urllib.parse.urlsplit(t).hostname or t
        return parse_renderer(host, t, timeout=timeout)

    port = None
    if ':' in t:
        host, port_s = t.rsplit(':', 1)
        try:
            port = int(port_s)
        except ValueError:
            return None
    else:
        host = t

    try:
        ipaddress.IPv4Address(host)
    except ValueError:
        return None

    for loc in _ssdp_probe_host(host, my_ip, timeout=min(timeout, 1.5)):
        tv = parse_renderer(host, loc, timeout=timeout)
        if tv:
            return tv

    urls = []
    if port is not None:
        urls.append('http://%s:%d/description.xml' % (host, port))
        urls.append('http://%s:%d/MediaServer/rendererdevicedesc.xml' % (host, port))
    for p, path in _DLNA_PROBE_PATHS:
        u = 'http://%s:%d%s' % (host, p, path)
        if u not in urls:
            urls.append(u)

    with ThreadPoolExecutor(min(8, len(urls))) as ex:
        for tv in ex.map(lambda u: parse_renderer(host, u, timeout=timeout), urls):
            if tv:
                return tv
    return None


def discover_all_tvs(my_ip=None):
    """扫描所有局域网网卡上的 DLNA 电视设备并去重返回 [TV, ...]。"""
    candidates = lan_ipv4_candidates(my_ip) or ([my_ip] if my_ip else [])
    found, seen = [], set()
    for ip in candidates:
        with ThreadPoolExecutor(8) as ex:
            for tv in ex.map(lambda k: parse_renderer(k[0], k[1]), discover_tvs(ip)):
                if tv:
                    key = (tv.ip, tv.location)
                    if key not in seen:
                        seen.add(key)
                        found.append(tv)
    return found


def find_tv(args, cfg, my_ip):
    cfg = cfg if isinstance(cfg, dict) else {}
    tvs = []
    want = getattr(args, 'tv', None)
    if want:
        for d in list_saved_devices(cfg):
            if want.lower() in (d['name'] + ' ' + d['ip']).lower():
                tv = parse_renderer(d['ip'], d['location'], timeout=2)
                if tv:
                    tvs.append(tv)
                    break
        if not tvs and _looks_like_ip_or_url(want):
            tv = probe_tv_by_ip(want, my_ip, timeout=2.0)
            if tv:
                tvs.append(tv)
    else:
        sel = (cfg.get('selected_tv') or '').strip()
        if sel:
            for d in list_saved_devices(cfg):
                if sel in (d['ip'], d['location']):
                    tv = parse_renderer(d['ip'], d['location'], timeout=2)
                    if tv:
                        tvs.append(tv)
                        break
        if not tvs:
            manual = (cfg.get('manual_tv_ip') or '').strip()
            if manual:
                tv = probe_tv_by_ip(manual, my_ip, timeout=2.0)
                if tv:
                    tvs.append(tv)
        if not tvs:
            loc = cfg.get('tv_location')
            if loc:
                host = urllib.parse.urlsplit(loc).hostname or ''
                tv = parse_renderer(host, loc, timeout=2)
                if tv:
                    tvs.append(tv)

    if not tvs:
        print('正在搜索局域网里的电视（DLNA）...')
        candidates = lan_ipv4_candidates(my_ip) or ([my_ip] if my_ip else [])
        for ip in candidates:
            found_on_nic = []
            with ThreadPoolExecutor(8) as ex:
                for tv in ex.map(lambda k: parse_renderer(k[0], k[1]), discover_tvs(ip)):
                    if tv:
                        found_on_nic.append(tv)
            if want:
                matched = [tv for tv in found_on_nic if want.lower() in (tv.name + ' ' + tv.ip).lower()]
                if matched:
                    tvs.extend(matched)
                    break
            elif found_on_nic:
                tvs.extend(found_on_nic)
                break
    if not tvs:
        raise UserError('没有找到支持 DLNA 的电视。请确认：\n'
                         '  1. 电视已开机，并且和电脑连在同一个路由器下；\n'
                         '  2. 电视的 DLNA 投屏功能已开启；\n'
                         '  3. 可在「设置」里填写电视 IP，或用 --tv 指定电视名称或 IP。')
    for tv in tvs:
        print('  发现设备：%s (%s)' % (tv.name, tv.ip))
    remember_device(cfg, tvs[0])
    return tvs[0]


# ---------- 给电视用的 HTTP 取流服务 ----------

class MediaServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, server_address, RequestHandlerClass, media_file=None, media_path=None, media_type=None,
                 debug=False):
        super().__init__(server_address, RequestHandlerClass)
        self.media_file = media_file
        self.media_path = media_path
        self.media_type = media_type
        self.debug = debug
        self.hits = 0
        self.log = []
        self._lock = threading.Lock()

    def close(self):
        try:
            self.shutdown()
        except Exception:
            pass
        try:
            self.server_close()
        except Exception:
            pass

    def handle_error(self, request, client_address):
        pass  # 电视取流时常直接断开，属正常情况


class Handler(BaseHTTPRequestHandler):
    MEDIA_FILE = MEDIA_PATH = MEDIA_TYPE = None
    hits = 0  # 电视取流次数，仅用于状态提示（兼容旧调用方）
    DEBUG = False
    log = []

    def log_message(self, fmt, *a):
        pass

    def _srv_attr(self, attr, fallback):
        val = getattr(self.server, attr, None)
        return fallback if val is None else val

    def log_request(self, code='-', size='-'):
        debug = self._srv_attr('debug', self.DEBUG)
        if debug:
            heads = '; '.join('%s: %s' % (k, v) for k, v in self.headers.items() if k.lower() != 'user-agent')
            ua = self.headers.get('User-Agent', '')
            line = '%s %s %s -> %s | UA=%s | %s' % (
                time.strftime('%H:%M:%S'), self.command, self.path, code, ua, heads[:400])
            lock = getattr(self.server, '_lock', None)
            if lock is not None:
                with lock:
                    self.server.log.append(line)
                    if len(self.server.log) > 200:
                        del self.server.log[:-200]
                    Handler.log.append(line)
                    if len(Handler.log) > 200:
                        del Handler.log[:-200]
            else:
                Handler.log.append(line)

    def _serve(self, head):
        media_path = self._srv_attr('media_path', self.MEDIA_PATH)
        media_file = self._srv_attr('media_file', self.MEDIA_FILE)
        media_type = self._srv_attr('media_type', self.MEDIA_TYPE)
        if urllib.parse.urlsplit(self.path).path != media_path or not media_file:
            self.send_error(404)
            return
        try:
            size = os.path.getsize(media_file)
        except OSError:
            self.send_error(404)
            return
        range_hdr = (self.headers.get('Range') or '').strip()
        m = re.match(r'bytes=(\d*)-(\d*)$', range_hdr)
        if size == 0:
            if m and (m[1] or m[2]):
                self.send_response(416)
                self.send_header('Content-Range', 'bytes */0')
                self.end_headers()
                return
            start, end, status, length = 0, -1, 200, 0
        else:
            start, end, status = 0, size - 1, 200
            if m and (m[1] or m[2]):
                if m[1]:
                    start = int(m[1])
                    end = int(m[2]) if m[2] else size - 1
                else:
                    suffix = int(m[2])
                    if suffix == 0:
                        self.send_response(416)
                        self.send_header('Content-Range', 'bytes */%d' % size)
                        self.end_headers()
                        return
                    start = max(0, size - suffix)
                if start >= size or start > end:
                    self.send_response(416)
                    self.send_header('Content-Range', 'bytes */%d' % size)
                    self.end_headers()
                    return
                end, status = min(end, size - 1), 206
            length = end - start + 1

        lock = getattr(self.server, '_lock', None)
        if lock is not None:
            with lock:
                self.server.hits += 1
                Handler.hits += 1
        else:
            Handler.hits += 1

        self.send_response(status)
        self.send_header('Content-Type', media_type)
        self.send_header('Content-Length', str(length))
        self.send_header('Accept-Ranges', 'bytes')
        self.send_header('transferMode.dlna.org', 'Streaming')
        self.send_header('contentFeatures.dlna.org',
                         'DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000')
        if status == 206:
            self.send_header('Content-Range', 'bytes %d-%d/%d' % (start, end, size))
        self.end_headers()
        if head or length == 0:
            return
        try:
            with open(media_file, 'rb') as f:
                f.seek(start)
                remaining, sent, t0 = length, 0, time.monotonic()
                while remaining > 0:
                    chunk = f.read(min(remaining, 512 * 1024))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
                    sent += len(chunk)
                    wait = sent / RATE - (time.monotonic() - t0)
                    if wait > 0:
                        time.sleep(wait)
        except OSError:
            pass

    do_GET = lambda self: self._serve(False)
    do_HEAD = lambda self: self._serve(True)


def start_server(path, mime, ip, first_port):
    media_path = '/media' + os.path.splitext(path)[1].lower()
    Handler.MEDIA_FILE, Handler.MEDIA_TYPE, Handler.MEDIA_PATH = path, mime, media_path
    Handler.hits = 0
    Handler.log = []
    for port in range(first_port, first_port + 20):
        try:
            srv = MediaServer((ip, port), Handler, media_file=path, media_path=media_path,
                              media_type=mime, debug=Handler.DEBUG)
        except OSError:
            continue
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv, port
    raise UserError('本机 %d 起的端口都被占用了，请用 --port 换一个。' % first_port)


# ---------- mpv 小窗 ----------

class Mpv:
    def __init__(self):
        self.proc = self.f = None
        self.reqs = queue.Queue()
        self.req_id = 0
        self.speed = 1.0
        self._closed = False
        self._worker_thread = threading.Thread(target=self._worker, daemon=True)
        self._worker_thread.start()

    def _worker(self):
        while True:
            item = self.reqs.get()
            if item is _STOP:
                break
            cmd, out = item
            if self._closed:
                out.put((False, ConnectionError('mpv 小窗已关闭')))
                continue
            try:
                out.put((True, self._call(cmd)))
            except Exception as e:
                out.put((False, e))

    def _call(self, cmd):
        if self._closed or not self.f:
            raise ConnectionError('mpv 小窗未连接')
        self.req_id += 1
        self.f.write((json.dumps({'command': cmd, 'request_id': self.req_id}) + '\n').encode())
        self.f.flush()
        while True:
            line = self.f.readline()
            if not line:
                raise ConnectionError('mpv 小窗已关闭')
            try:
                resp = json.loads(line)
            except ValueError:
                continue
            if resp.get('request_id') == self.req_id:
                error = resp.get('error')
                if error == 'property unavailable':  # 文件还没加载完，稍后再读
                    return None
                if error != 'success':
                    raise ConnectionError('mpv: %s' % error)
                return resp.get('data')

    def call(self, cmd, timeout=2.0):
        if self._closed:
            raise ConnectionError('mpv 小窗已关闭')
        out = queue.Queue(maxsize=1)
        self.reqs.put((cmd, out))
        ok, val = out.get(timeout=timeout)
        if not ok:
            raise val
        return val

    def get(self, prop):
        return self.call(['get_property', prop])

    def set(self, prop, val):
        self.call(['set_property', prop, val])

    def seek(self, sec):
        self.call(['seek', max(0.0, sec), 'absolute+exact'])

    def set_speed(self, v):
        if abs(v - self.speed) > 1e-3:
            self.set('speed', round(v, 3))
            self.speed = v

    def load(self, uri):
        self.call(['loadfile', uri, 'replace'])

    def stop(self):
        self.call(['stop'])  # 回到空窗口（跟随模式下 mpv 以 --idle 启动，不会退出）

    def launch(self, video, size, muted, pos=None):
        x, y = pos if pos else (40, 60)
        cmd = [MPV, '--config-dir=' + MPV_CONF,  # 右键菜单用中文版（menu.conf）
               '--input-ipc-server=' + PIPE, '--autofit=%dx%d' % size, '--geometry=%+d%+d' % (int(x), int(y)),
               '--ontop', '--no-border', '--keep-open=yes', '--title=TV 同步小窗', '--ytdl=no',
               '--resume-playback=no', '--save-position-on-quit=no', '--volume=100',
               '--mute=' + ('no' if not muted else 'yes'),
               '--osd-align-x=center', '--osd-align-y=center', '--osd-font-size=42']
        if video:
            cmd += ['--force-window=immediate', '--pause', video]
        else:
            # 跟随模式：先开一个空窗口待命；关掉 mpv 自带的"Drop files or URLs"标识
            cmd += ['--idle=yes', '--force-window=yes', '--script-opts=osc-idlescreen=no']
        self.proc = subprocess.Popen(cmd, cwd=HERE, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def connect(self, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not self._closed and self.running():
            try:
                self.f = open(PIPE, 'r+b', buffering=0)
                return True
            except OSError:
                time.sleep(0.2)
        return False

    def running(self):
        return self.proc is not None and self.proc.poll() is None

    def close(self):
        if self._closed:
            return
        if self.running():
            try:
                self.call(['quit'], timeout=1.0)
            except Exception:
                try:
                    self.proc.terminate()
                except OSError:
                    pass
        self._closed = True
        f, self.f = self.f, None
        if f is not None:
            try:
                f.close()
            except OSError:
                pass
        if self.proc is not None:
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    self.proc.kill()
                except OSError:
                    pass
                try:
                    self.proc.wait(timeout=2)
                except Exception:
                    pass
        self.reqs.put(_STOP)
        if self._worker_thread is not None and self._worker_thread is not threading.current_thread():
            self._worker_thread.join(timeout=1.5)


# ---------- 屏幕镜像：电视的全部画面（经安卓调试接口，由 scrcpy 完成） ----------

def debug_port_open(ip, timeout=1.5):
    """电视的调试接口（安卓"USB 调试"打开后监听的端口）是否连得上。"""
    s = socket.socket()
    s.settimeout(timeout)
    try:
        s.connect((ip, ADB_PORT))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _mark_adb_touched(serial):
    with _ADB_LOCK:
        _ADB_TOUCHED.add(serial)


def adb_was_used():
    with _ADB_LOCK:
        return bool(_ADB_TOUCHED)


def adb_state(ip, timeout=20):
    """让调试工具连接电视。返回 (状态, 输出)，状态为 ok / unauthorized / offline / fail。"""
    serial = '%s:%d' % (ip, ADB_PORT)
    _mark_adb_touched(serial)
    out = []
    for args in (['connect', serial], ['-s', serial, 'get-state']):
        try:
            r = subprocess.run([ADB] + args, capture_output=True, timeout=timeout, creationflags=NO_WINDOW)
        except subprocess.TimeoutExpired:
            return 'fail', '\n'.join(out) + '\n调试工具没有响应（超时）。'
        except OSError as e:
            return 'fail', str(e)
        out.append((r.stdout + r.stderr).decode('utf-8', 'replace').strip())
    text = '\n'.join(out).lower()
    if 'unauthorized' in text or 'failed to authenticate' in text:
        state = 'unauthorized'
    elif 'offline' in text:
        state = 'offline'
    elif 'cannot connect' in text or 'error' in text or 'fail' in text:
        state = 'fail'
    else:
        state = 'ok'
    return state, '\n'.join(line for line in out if line)


def mirror_command(ip, size, preset='smooth', pos=None):
    """scrcpy 的启动参数：只读镜像（不用电脑控制电视）、无声（声音由电视出）、置顶的普通小窗（能拖动、能关）。"""
    p = MIRROR_PRESETS.get(preset, MIRROR_PRESETS['smooth'])
    x, y = pos if pos else (40, 60)
    return [SCRCPY, '-s', '%s:%d' % (ip, ADB_PORT), '--no-control', '--no-audio',
            '--always-on-top', '--window-title=电视屏幕镜像',
            '--window-x=%d' % int(x), '--window-y=%d' % int(y),
            '--window-width=%d' % int(size[0]), '--window-height=%d' % int(size[1]),
            '--max-size=%d' % p['max_size'], '--video-bit-rate=%s' % p['bit_rate'], '--max-fps=%d' % p['max_fps']]


def close_window(pid):
    """给某个进程所有可见窗口发"关闭"消息（等同于点窗口自己的 ×）。返回发给了几个窗口。"""
    user32, found = ctypes.windll.user32, []
    callback = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)

    def visit(hwnd, _lparam):
        owner = ctypes.c_ulong()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(hwnd):
            user32.PostMessageW(hwnd, 0x0010, None, None)  # WM_CLOSE
            found.append(hwnd)
        return 1

    user32.EnumWindows(callback(visit), None)
    return len(found)


def close_mirror(proc, timeout=8):
    """结束镜像进程，一直等到它退出为止。会阻塞，要放到后台线程里调用。

    不能直接强行终止：镜像工具自己还开着一个子进程维持与电视的连接，强杀只会结束它自己，
    子进程和电视那头的镜像服务都会留下来。先请它自己关窗口（和点 × 一样，它会把这些都收干净）；
    它不肯退出时，再连子进程一起强制结束。
    """
    deadline = time.monotonic() + timeout
    while proc.poll() is None:
        close_window(proc.pid)
        if time.monotonic() >= deadline:
            try:
                subprocess.run(['taskkill', '/PID', str(proc.pid), '/T', '/F'], capture_output=True, timeout=10,
                               creationflags=NO_WINDOW)
            except Exception:
                pass
            break
        time.sleep(0.4)
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()


def explain_mirror(text):
    """把 scrcpy / adb 的一行英文输出翻译成中文；不需要给用户看的返回 None。"""
    if not re.match(r'\s*(ERROR|WARN|FATAL|error:)', text):
        return None
    low = text.lower()
    for key, cn in MIRROR_HINTS:
        if key in low:
            return cn
    return text.strip()


def adb_disconnect(serial_or_ip):
    """仅断开指定电视的 ADB 连接，不影响同一台电脑上其他调试设备。"""
    serial = serial_or_ip if ':' in serial_or_ip else '%s:%d' % (serial_or_ip, ADB_PORT)
    try:
        subprocess.run([ADB, 'disconnect', serial], capture_output=True, timeout=5, creationflags=NO_WINDOW)
    except Exception:
        pass


def adb_has_other_devices(exclude_serials=None):
    """检查 adb 是否还连接着除 exclude_serials 之外的其他设备。"""
    exclude = set(exclude_serials or ())
    try:
        r = subprocess.run([ADB, 'devices'], capture_output=True, timeout=5, creationflags=NO_WINDOW)
    except Exception:
        return True
    if r.returncode != 0:
        return True
    lines = r.stdout.decode('utf-8', 'replace').splitlines()
    for line in lines:
        s = line.strip()
        if not s or s.startswith('List of devices') or s.startswith('*'):
            continue
        serial = s.split()[0]
        if serial not in exclude:
            return True
    return False


def adb_kill_server():
    """退出前收掉调试工具的后台服务（它是我们启动的）。"""
    try:
        subprocess.run([ADB, 'kill-server'], capture_output=True, timeout=5, creationflags=NO_WINDOW)
    except Exception:
        pass


def adb_cleanup():
    """安全收尾 ADB：先定向断开本工具连过的电视，仅当无其他设备时才停掉 adb server。"""
    with _ADB_LOCK:
        serials = list(_ADB_TOUCHED)
        _ADB_TOUCHED.clear()
    if not serials:
        return
    for serial in serials:
        adb_disconnect(serial)
    if not adb_has_other_devices(set(serials)):
        adb_kill_server()


# ---------- 电视顶部滚动弹幕（无图标伴侣微应用，ADB 自动部署与控制） ----------

def encode_banner_text(text):
    """将弹幕文本编码为单行 UTF-8 Base64，规避 adb shell 中文与标点转义问题。"""
    clean = (text or '').replace('\r', ' ').replace('\n', ' ').strip()
    return base64.b64encode(clean.encode('utf-8')).decode('ascii')


def banner_show_cmd(serial, text, duration=0, font_size=26, speed='normal', foreground=True):
    """构造显示电视顶部滚动弹幕的 adb 命令。"""
    sub = 'start-foreground-service' if foreground else 'startservice'
    spd = speed if speed in BANNER_SPEEDS else 'normal'
    sz = max(14, min(56, int(font_size)))
    dur = max(0, int(duration))
    return [ADB, '-s', serial, 'shell', 'am', sub,
            '-n', BANNER_SERVICE,
            '-a', BANNER_PKG + '.SHOW',
            '--es', 'text_b64', encode_banner_text(text),
            '--ei', 'duration', str(dur),
            '--ei', 'size', str(sz),
            '--es', 'speed', spd]


def banner_hide_cmd(serial):
    """构造隐藏电视顶部弹幕的 adb 命令。"""
    return [ADB, '-s', serial, 'shell', 'am', 'startservice',
            '-n', BANNER_SERVICE, '-a', BANNER_PKG + '.HIDE']


def add_banner_history(cfg, text, limit=8):
    """记录最近发送的弹幕短语（去重置顶，最多 limit 条）。"""
    if not isinstance(cfg, dict):
        return []
    clean = (text or '').replace('\r', ' ').replace('\n', ' ').strip()
    if not clean:
        return list(cfg.get('banner_history') or [])
    old = cfg.get('banner_history')
    items = [str(x).strip() for x in old if isinstance(x, str) and x.strip()] if isinstance(old, list) else []
    items = [clean] + [x for x in items if x != clean]
    cfg['banner_history'] = items[:limit]
    return cfg['banner_history']


def _banner_installed_version(serial):
    """查询电视端是否已安装伴侣微应用及其 versionCode；未安装返回 0。"""
    try:
        r = subprocess.run([ADB, '-s', serial, 'shell', 'dumpsys', 'package', BANNER_PKG],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=10, creationflags=NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return 0
    txt = (r.stdout + r.stderr).decode('utf-8', 'replace')
    m = re.search(r'versionCode=(\d+)', txt)
    return int(m.group(1)) if m else 0


def ensure_tv_banner(ip, timeout=25):
    """确保电视端已安装并授权弹幕微应用（无感知自动部署，无需拿遥控器点）。返回 serial。"""
    if not os.path.isfile(BANNER_APK):
        raise UserError('找不到电视弹幕组件：%s' % BANNER_APK)
    if not debug_port_open(ip):
        raise UserError(NOTE_DEBUG_CLOSED % (ip, ADB_PORT))
    state, out = adb_state(ip)
    if state == 'unauthorized':
        raise UserError(NOTE_UNAUTHORIZED)
    if state != 'ok':
        raise UserError(NOTE_DEBUG_FAIL % out)

    serial = '%s:%d' % (ip, ADB_PORT)
    ver = _banner_installed_version(serial)
    if ver < BANNER_VERSION:
        try:
            r = subprocess.run([ADB, '-s', serial, 'install', '-r', '-g', BANNER_APK],
                               stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, creationflags=NO_WINDOW)
        except subprocess.TimeoutExpired:
            raise UserError('向电视安装弹幕组件超时，请检查局域网连接。')
        except OSError as e:
            raise UserError('无法启动调试工具安装弹幕组件：%s' % e)
        out_inst = (r.stdout + r.stderr).decode('utf-8', 'replace')
        if r.returncode != 0 or 'failure' in out_inst.lower():
            if 'install_failed_update_incompatible' in out_inst.lower():
                subprocess.run([ADB, '-s', serial, 'uninstall', BANNER_PKG],
                               stdin=subprocess.DEVNULL, capture_output=True, timeout=10, creationflags=NO_WINDOW)
                r = subprocess.run([ADB, '-s', serial, 'install', '-g', BANNER_APK],
                                   stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout,
                                   creationflags=NO_WINDOW)
                out_inst = (r.stdout + r.stderr).decode('utf-8', 'replace')
            if r.returncode != 0 or 'failure' in out_inst.lower():
                raise UserError('电视端弹幕组件安装失败：%s' % out_inst.strip())

    try:
        subprocess.run([ADB, '-s', serial, 'shell', 'appops', 'set', BANNER_PKG, 'SYSTEM_ALERT_WINDOW', 'allow'],
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=8, creationflags=NO_WINDOW)
    except Exception:
        pass
    return serial


def show_tv_banner(ip, text, duration=0, font_size=26, speed='normal'):
    """在电视顶部全宽滚动显示文字弹幕（播自带 App / 投屏 / 桌面均可置顶）。"""
    clean = (text or '').replace('\r', ' ').replace('\n', ' ').strip()
    if not clean:
        raise UserError('请输入要在电视顶部显示的文字。')
    serial = ensure_tv_banner(ip)
    cmd = banner_show_cmd(serial, clean, duration=duration, font_size=font_size, speed=speed, foreground=True)
    try:
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=10, creationflags=NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise UserError('发送电视弹幕失败：%s' % e)
    out = (r.stdout + r.stderr).decode('utf-8', 'replace')
    if r.returncode != 0 or 'error:' in out.lower() or 'exception' in out.lower():
        cmd2 = banner_show_cmd(serial, clean, duration=duration, font_size=font_size, speed=speed, foreground=False)
        r2 = subprocess.run(cmd2, stdin=subprocess.DEVNULL, capture_output=True, timeout=10, creationflags=NO_WINDOW)
        out2 = (r2.stdout + r2.stderr).decode('utf-8', 'replace')
        if r2.returncode != 0 or 'error:' in out2.lower() or 'exception' in out2.lower():
            raise UserError('电视弹幕未能显示：%s' % (out2 or out).strip())
    mpv = CURRENT.get('mpv')
    if mpv is not None:
        try:
            if mpv.running():
                mpv.call(['show-text', '[弹幕已发送] %s' % clean[:30], 2500], timeout=1.0)
        except Exception:
            pass


def hide_tv_banner(ip):
    """清除电视顶部正在滚动的文字弹幕。"""
    serial = '%s:%d' % (ip, ADB_PORT)
    _mark_adb_touched(serial)
    try:
        subprocess.run(banner_hide_cmd(serial), stdin=subprocess.DEVNULL,
                       capture_output=True, timeout=8, creationflags=NO_WINDOW)
    except Exception:
        pass


# ---------- 伴侣端电脑投屏接收 Activity 与 ADB 端口转发 ----------

def adb_forward_port(serial, remote_port=SCREEN_PORT):
    """为指定电视建立本机临时端口到电视端 tcp:<remote_port> 的 ADB 转发，返回本地端口号。"""
    _mark_adb_touched(serial)
    try:
        r = subprocess.run(
            [ADB, '-s', serial, 'forward', 'tcp:0', 'tcp:%d' % int(remote_port)],
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
            encoding='utf-8', errors='replace', timeout=8, creationflags=NO_WINDOW,
        )
        if r.returncode == 0:
            val = (r.stdout or '').strip().splitlines()[0].strip()
            return int(val)
    except Exception:
        pass
    return 0


def adb_remove_forward(serial, local_port):
    """移除之前创建的 ADB 端口转发。"""
    if not serial or not local_port:
        return
    try:
        subprocess.run(
            [ADB, '-s', serial, 'forward', '--remove', 'tcp:%d' % int(local_port)],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=6, creationflags=NO_WINDOW,
        )
    except Exception:
        pass


def start_tv_screen_receiver(ip, port=SCREEN_PORT, label=''):
    """确保伴侣端已安装 v2+ 并拉起 ScreenActivity 进入全屏等待推流状态。"""
    serial = ensure_tv_banner(ip)
    cmd = [
        ADB, '-s', serial, 'shell', 'am', 'start',
        '-n', SCREEN_ACTIVITY,
        '--ei', 'port', str(int(port)),
        '--ez', 'stop', 'false',
    ]
    if label:
        cmd.extend(['--es', 'label', encode_banner_text(label)])
    try:
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True,
                           timeout=12, creationflags=NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise UserError('拉起电视投屏接收端失败：%s' % e)
    out = (r.stdout + r.stderr).decode('utf-8', 'replace')
    if r.returncode != 0 or 'error:' in out.lower() or 'exception' in out.lower():
        raise UserError('电视未能打开投屏接收画面：%s' % out.strip())
    return serial


def stop_tv_screen_receiver(ip):
    """通知电视端 ScreenActivity 释放硬解资源并关闭页面。"""
    serial = '%s:%d' % (ip, ADB_PORT)
    _mark_adb_touched(serial)
    try:
        subprocess.run(
            [ADB, '-s', serial, 'shell', 'am', 'start',
             '-n', SCREEN_ACTIVITY, '--ez', 'stop', 'true'],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=8, creationflags=NO_WINDOW,
        )
    except Exception:
        pass


class KeyDispatcher:
    """串行后台按键执行器：避免阻塞同步主循环或并发按键乱序。"""

    def __init__(self):
        self._q = queue.Queue()
        self._closed = False
        self._lock = threading.Lock()
        self._th = threading.Thread(target=self._loop, daemon=True)
        self._th.start()

    def _loop(self):
        while True:
            fn = self._q.get()
            if fn is _STOP:
                break
            try:
                fn()
            except Exception as e:
                diag_log('KeyDispatcher 执行失败: %r' % (e,))

    def submit(self, fn):
        with self._lock:
            if self._closed:
                return False
            self._q.put(fn)
            return True

    def close(self, drain=True, timeout=3.0):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if not drain:
                while True:
                    try:
                        self._q.get_nowait()
                    except queue.Empty:
                        break
            self._q.put(_STOP)
        if self._th is not threading.current_thread():
            self._th.join(timeout=timeout)


# ---------- 主流程 ----------

def poller(tv, S, lock, stop_evt):
    """后台线程：持续读取电视的播放状态与进度（带超时和连续失败退避）。"""
    _SOAP_TLS.timeout = 2.0
    n = 0
    fail_streak = 0
    while not stop_evt.is_set():
        ok, xml, t_mid = tv.avt('GetPositionInfo')
        pos = parse_hms(tag(xml, 'RelTime')) if ok else None
        dur = parse_hms(tag(xml, 'TrackDuration')) if ok else None
        uri, title = S['uri'], S['title']
        if ok:  # 电视同时会公布当前媒体的地址和标题（跟随模式用）
            uri = tag(xml, 'TrackURI')
            title = didl_title(tag(xml, 'TrackMetaData'))
        state = S['state']
        ok2 = True
        if n % 2 == 0 or pos is None or (pos == 0 and (S.get('pos') or 0) > 5):
            ok2, xml2, _ = tv.avt('GetTransportInfo')
            state = tag(xml2, 'CurrentTransportState') if ok2 else None
        n += 1
        with lock:
            S.update(state=state, pos=pos, dur=dur, t=t_mid, ok=pos is not None, uri=uri, title=title)
        if ok and ok2:
            fail_streak = 0
            wait = 0.2
        else:
            fail_streak += 1
            wait = min(1.0, 0.2 * fail_streak) if fail_streak >= 3 else 0.2
        stop_evt.wait(wait)


def local_only(mpv, url):
    print('取流地址（未推送电视）：%s' % url)
    mpv.set('pause', False)
    print('小窗播放中。关闭小窗或按 q 退出。')
    while mpv.running():
        if read_key() == 'q':
            break
        time.sleep(0.2)


def follow(tv, mpv, offset, cfg, args, watch=False, srv=None, video_path=None, resume_pos=None):
    """主循环：电视为主、小窗跟随；小窗上的暂停/跳转也会转发给电视。

    watch=True 是"跟随模式"：不推送文件，电视开始播放（它能公布出来的）内容时自动跟上，换了内容就重新跟。
    """
    S = {'state': None, 'pos': None, 'dur': None, 't': 0.0, 'uri': None, 'title': ''}
    lock, stop_evt = threading.Lock(), threading.Event()
    key_disp = KeyDispatcher()
    threading.Thread(target=poller, args=(tv, S, lock, stop_evt), daemon=True).start()

    t_start = time.monotonic()
    attached = None  # 跟随模式下，小窗当前（正在）加载的电视媒体地址
    load_failed = False
    load_at = 0.0  # 发出加载的时刻
    was_active = False  # 上一轮时电视是否处于播放/缓冲状态
    note = ''  # 跟随模式下给用户看的一句话说明
    osd_shown = None  # 小窗画面上当前显示的提示（None 表示还没设过）
    self_seek_target, self_seek_until = None, 0.0  # 工具最近一次自己让小窗跳转的目标和时刻
    last_known_pos = None
    last_known_dur = None
    resume_applied = False
    resume_saved_at = 0.0

    def mpv_do(name, *a):  # 小窗刚被关掉、正在退出或无响应时忽略，不让主循环中断
        # 注意：mpv 消失时管道抛的是 OSError(Invalid argument)，并不是 ConnectionError，所以这里要接 OSError
        try:
            return getattr(mpv, name)(*a)
        except (OSError, queue.Empty):
            return None

    def self_seek(sec, now):
        """工具自己让小窗跳转。记下目标：小窗落在这个目标附近才是工具自己的动作，不是用户操作。"""
        nonlocal self_seek_target, self_seek_until
        self_seek_target, self_seek_until = sec, now + 1.0
        mpv_do('seek', sec)

    def run_once():
        """跟一个媒体的一轮；返回 'quit'（退出）、'reload'（电视换了内容）或 'auto_next'（播完自动连播）。"""
        nonlocal offset, attached, load_failed, load_at, was_active, note, osd_shown
        nonlocal self_seek_target, self_seek_until
        nonlocal last_known_pos, last_known_dur, resume_applied, resume_saved_at
        self_seek_target, self_seek_until = None, 0.0
        started = need_tick = have_tick = False
        pending = None  # (目标秒数, 发出时刻)：已让电视跳转，等它跳过去之前不做跟随
        last_raw = prev_t = None
        raw_since = 0.0
        tick_val = tick_t = 0.0
        last_local = last_pause = None
        self_pause_until = last_tv_seek = 0.0
        held = False  # 小窗是否正处于"为等电视而定格"的状态
        ema = err = 0.0
        status_at = 0.0
        stop_hinted = closed_hinted = slow_hinted = False
        gui = getattr(args, 'gui', False)  # 图形窗口里的说法和命令行略有不同
        quit_hint = '' if gui else '；按 q 退出'
        while True:
            now = time.monotonic()
            key = read_key()
            if key in ('q', '\x03') or (args.exit_after and now - t_start > args.exit_after):
                return 'quit'

            # ---- 电视当前的状态/进度/媒体 ----
            with lock:
                state, raw, t_meas, dur = S['state'], S['pos'], S['t'], S['dur']
                uri, title = S['uri'], S['title']
            tv_active = state in ('PLAYING', 'TRANSITIONING')

            # ---- 跟随模式：电视开始播放新内容就自动跟上 ----
            if watch:
                if tv_active and (uri != attached or (not was_active and load_failed)):
                    attached, load_failed = uri, False
                    if attachable(uri):
                        print('\n[跟上电视] %s' % (title or uri))
                        mpv_do('set', 'pause', True)  # 先暂停着加载，对齐到电视进度后再播
                        mpv_do('load', uri)
                        load_at, note, was_active, osd_shown = now, '', True, None
                        return 'reload'
                    load_failed = True
                    note = NOTE_LOCAL if uri else NOTE_NONE
                    print('\n' + note)
                    mpv_do('stop')  # 清空小窗，别让上一个内容被拖到新进度去播
                    osd_shown = None
                    was_active = tv_active
                    return 'reload'
                was_active = tv_active
                if attached and not load_failed and now - load_at > 2.0 and mpv_do('get', 'idle-active'):
                    load_failed, note = True, NOTE_STREAM  # 加载失败会回到空闲状态
                    print('\n' + note)
            # 直播流没有时长可报，对不齐进度，跟着播就行；刚跟上时先等电视报出时长
            live = watch and tv_active and bool(uri) and not dur and now - load_at > 2.0

            # ---- 估计电视当前进度：进度按整秒上报，抓到"跳秒"的那一刻作为锚点 ----
            if t_meas != prev_t and not live:
                delta = t_meas - prev_t if prev_t is not None else 0.3
                if raw is not None and raw != last_raw:
                    natural = last_raw is not None and raw == last_raw + 1
                    if natural and pending is None:
                        # 相邻跳秒严格间隔 1 秒：用上一次的估计平滑，并剔除偶发慢响应造成的离群值
                        obs = t_meas - min(delta, 0.6) / 2
                        base = tick_t + (raw - tick_val)
                        diff = obs - base
                        tick_t = obs if not have_tick or abs(diff) > 0.5 else base + max(-0.2, min(0.2, diff)) * 0.5
                        tick_val, need_tick, have_tick = float(raw), False, True
                    elif not natural:  # 进度不连续：电视在跳转或重新起播
                        need_tick, pending, have_tick = True, None, False
                    last_raw, raw_since = raw, t_meas  # raw_since：当前这个进度值最早被看到的时刻
                prev_t = t_meas
            if pending is not None and now - pending[1] > 8:  # 电视迟迟不响应跳转：放弃等待
                need_tick, pending, have_tick = False, None, False
                tick_val, tick_t = float(last_raw or 0), now - 1.0
                print('\n电视没有响应跳转，小窗按电视当前进度继续。')
            if live:
                playing = state == 'PLAYING'
            elif watch and not dur:
                playing = False
            else:
                playing = tv_active and not need_tick and pending is None and now - tick_t < 1.5
            tv_est = (tick_val + (now - tick_t) if playing and not live else float(last_raw or 0)) + offset

            # ---- 快捷键 ----
            if key == ' ':
                if tv_active:
                    tv.avt('Pause')
                    mpv_do('set', 'pause', True)
                    self_pause_until, held = now + 2.5, False
                    print('\n[暂停]')
                else:
                    tv.avt('Play', '<Speed>1</Speed>')
                    held = True  # 等电视起播后小窗对齐再继续
                    print('\n[播放]')
            elif key == 'PAUSE':
                if tv_active:
                    tv.avt('Pause')
                    mpv_do('set', 'pause', True)
                    self_pause_until, held = now + 2.5, False
                    print('\n[定时暂停]')
            elif key in ('LEFT', 'RIGHT') and live:
                print('\n[直播流不能跳转]')
            elif key in ('LEFT', 'RIGHT'):
                target = max(0.0, tv_est + (-10 if key == 'LEFT' else 10))
                tv.seek(target)
                self_seek(target, now)
                pending, need_tick = (target, now), True
                print('\n[跳转 → %s]' % hms(target))
            elif key in ('UP', 'DOWN'):
                up = key == 'UP'
                key_disp.submit(lambda u=up: tv.volume_step(u))  # 走电视的真实按键：后台串行执行，不卡同步主循环
                print('\n[电视音量 %s5]' % ('＋' if up else '－'))
            elif key == 'M':
                def _do_mute():
                    muted = tv.toggle_mute()
                    print('\n[电视%s]' % ('静音' if muted else '取消静音'))
                key_disp.submit(_do_mute)
            elif key in ('[', ']'):
                offset += -0.1 if key == '[' else 0.1
                cfg['offset'] = round(offset, 2)
                save_cfg(cfg)
                ahead = '一致' if abs(offset) < 0.05 else ('提前 %.1f 秒' % offset if offset > 0 else '延后 %.1f 秒' % -offset)
                print('\n[同步微调：小窗比电视%s]' % ahead)
            elif key == 'm':
                mpv_do('call', ['cycle', 'mute'])
            elif key == '0' and not watch and not live and started:
                tv.seek(0.0)
                self_seek(0.0, now)
                pending, need_tick = (0.0, now), True
                last_known_pos = 0.0
                print('\n[从头播放]')

            # ---- 小窗状态 ----
            local = pause = eof = None
            if mpv.running():
                try:
                    local, pause, eof = mpv.get('time-pos'), mpv.get('pause'), mpv.get('eof-reached')
                except (OSError, queue.Empty):  # 小窗正在关闭时管道会抛 OSError，不能让它打断主循环
                    pass
                if local is not None and not started and playing:
                    if live:
                        mpv_do('set', 'pause', False)
                        print('\n电视在播直播流，小窗同步开始（直播不对齐进度）。')
                    elif (not watch and resume_pos and not resume_applied and resume_pos >= 5.0
                          and (not dur or resume_pos < dur - 15.0)):
                        resume_applied = True
                        tv.seek(resume_pos)
                        self_seek(resume_pos, now)
                        mpv_do('set', 'pause', True)
                        pending, need_tick = (resume_pos, now), True
                        playing = False
                        pause = held = True
                        print('\n[断点续播 → %s]' % hms(resume_pos))
                        started, self_seek_until = True, now + 1.0
                        local = resume_pos
                    else:
                        self_seek(tv_est, now)
                        mpv_do('set', 'pause', False)
                        print('\n电视已开始播放，小窗从 %s 处同步跟播。' % hms(tv_est))
                        started, self_seek_until = True, now + 1.0
                        local, held = tv_est, False  # 本轮后面按"已对齐"处理（暂停标记留给后面的环节清）
                if key == 'r' and started and local is not None and not live:
                    self_seek(tv_est, now)
                    print('\n[已重新对齐到电视进度]')
            elif watch:
                return 'quit'  # 跟随模式下小窗就是全部界面，关掉它即退出（不影响电视）
            elif started and not closed_hinted:
                closed_hinted = True
                print('\n小窗口已关闭：电视继续播放，%s。' % (
                    '回到操作窗口点「停止并结束」才会停止电视' if gui
                    else '可在本窗口用键盘控制（q 退出并停止电视）'))

            # ---- 小窗上的操作 → 转发给电视 ----
            if started and local is not None:
                # 小窗落在工具自己刚才跳转的目标附近，才是工具自己的动作；落到别处的是用户操作，要转发
                own = (self_seek_target is not None and now < self_seek_until
                       and abs(local - self_seek_target) <= 2.5)
                if (not own and last_local is not None
                        and abs(local - last_local) > 2.5 and now - last_tv_seek > 0.8):
                    tv.seek(local)
                    last_tv_seek = now
                    pending, need_tick = (local, now), True
                    playing = False  # 本轮不能再按电视的旧进度纠正，否则会撤销这次跳转
                    if pause:
                        held = True  # 小窗本是暂停的：等电视跳到位后直接对齐再继续，而不是慢慢追
                    print('\n[小窗跳转已同步到电视 → %s]' % hms(local))
                if (pause != last_pause and last_pause is not None and not eof
                        and now > self_pause_until and (tv_active or state == 'PAUSED_PLAYBACK')):
                    if pause:  # 用户在小窗按了暂停
                        tv.avt('Pause')
                        self_pause_until, held = now + 2.5, False
                        print('\n[小窗暂停，已同步到电视]')
                    else:  # 用户在小窗按了继续：先让电视播，小窗定格，等电视起播后对齐再继续
                        tv.avt('Play', '<Speed>1</Speed>')
                        mpv_do('set', 'pause', True)
                        pause, held = True, True
                        print('\n[小窗继续，等电视起播后对齐]')

            # ---- 电视状态/进度 → 小窗 ----
            err = 0.0
            stopped = state in ('STOPPED', 'NO_MEDIA_PRESENT')
            if started and local is not None:
                if playing:
                    far = abs(local - tv_est) > 3  # 电视已经跳到别处了（比如播完之后又重播）
                    if pause and now > self_pause_until and (not eof or far):
                        if held or far:  # 定格结束：直接对齐到电视当前进度，而不是从旧位置慢慢追
                            self_seek(tv_est, now)
                            held = False
                        mpv_do('set', 'pause', False)
                        pause = False
                    if not pause and not live:
                        err = local - tv_est
                        if abs(err) > 1.2 and now > self_seek_until:
                            self_seek(tv_est, now)
                            ema = 0.0
                        else:
                            ema = ema * 0.6 + err * 0.4
                            mpv_do('set_speed', 1.0 if abs(ema) < 0.12
                                   else 1.0 - max(-0.08, min(0.08, ema * 0.4)))
                else:
                    mpv_do('set_speed', 1.0)
                    # 同一进度值已被连续看到超过 1.3 秒（正常约 1 秒）、且最新轮询是新鲜的，才算卡顿
                    #（不依赖跳秒时刻的估计，慢响应在途时也不会误判）
                    stalled = (not live and tv_active and pending is None and t_meas - raw_since > 1.3
                               and now - t_meas < 0.5)
                    near_end = stopped and local >= (dur or 0) - 2  # 快播完了就让它放完，不必定格
                    if not pause and not near_end and (state == 'PAUSED_PLAYBACK' or stalled
                                                       or pending is not None or stopped):
                        mpv_do('set', 'pause', True)  # 电视暂停/卡顿/正在跳转：小窗定格，等它继续
                        pause, held = True, True
                        if args.debug:
                            print('\n[debug] 小窗定格 t=%.2f state=%s stalled=%s pending=%s 该进度已持续 %.2fs'
                                  % (now - t_start, state, stalled, pending is not None, t_meas - raw_since),
                                  flush=True)
                if stopped:
                    if not stop_hinted:
                        stop_hinted = True
                        print('\n' + ('电视已停止。电视再播放别的内容时小窗会自动跟上；' if watch else
                                    '电视端已退出播放。用「后退/前进」可让电视从该处继续；')
                              + ('点「停止并结束」退出。' if gui else '按 q 结束。'))
                else:
                    stop_hinted = False
            last_local, last_pause = local, pause

            if state in ('PLAYING', 'PAUSED_PLAYBACK', 'TRANSITIONING'):
                if dur:
                    last_known_dur = float(dur)
                if raw is not None:
                    # 播完瞬间部分电视会先把 RelTime 归零、下一拍才报 STOPPED，不能把片尾进度覆盖成 0
                    if not (raw == 0 and last_known_dur and last_known_pos is not None
                            and last_known_pos >= last_known_dur - 10.0):
                        last_known_pos = float(raw)
                elif local is not None:
                    last_known_pos = float(local)

            if (not watch and video_path and started and stopped
                    and last_known_dur and last_known_dur >= 5.0
                    and last_known_pos is not None and last_known_pos >= last_known_dur - 3.0):
                after_ep = CURRENT.get('after_ep')
                if after_ep == 'pause':
                    CURRENT['after_ep'] = None
                    clear_resume(cfg, video_path)
                    save_cfg(cfg)
                    print('\n[本集播完，已按定时暂停]')
                    return 'quit'
                if after_ep == 'power':
                    CURRENT['after_ep'] = None
                    clear_resume(cfg, video_path)
                    save_cfg(cfg)
                    print('\n[本集播完，即将自动关机]')
                    return 'power_off'
                if (isinstance(cfg, dict) and cfg.get('auto_next', True)
                        and not getattr(args, 'no_auto_next', False)
                        and neighbor_video(video_path, 1)):
                    clear_resume(cfg, video_path)
                    save_cfg(cfg)
                    print('\n[播完自动连播下一集]')
                    return 'auto_next'

            if (not watch and video_path and started and not stopped
                    and isinstance(cfg, dict) and cfg.get('remember_resume', True)
                    and last_known_pos is not None and now - resume_saved_at >= 10.0):
                resume_saved_at = now
                if update_resume_pos(cfg, video_path, last_known_pos, last_known_dur):
                    save_cfg(cfg)

            # ---- 小窗画面上叠加一行提示 ----
            if not started:
                if watch:
                    want = note or (OSD_WAIT if not tv_active else OSD_ATTACH)
                elif raw is not None or now - t_start > 1:
                    want = OSD_PUSH
                else:
                    want = None
            else:
                want = OSD_STOP if watch and stopped else ''
            if want is not None and want != osd_shown:
                osd_shown = want
                mpv_do('call', ['show-text', want, 3600000])

            # ---- 状态行 ----
            if now - status_at > 0.5:
                status_at = now
                cur_hits = srv.hits if srv is not None else Handler.hits
                if args.debug:
                    print('%5.1fs state=%-16s raw=%-5s tick=%d (+%.2fs) pending=%s playing=%s live=%s '
                          'local=%s err=%+.2f speed=%.3f hits=%d uri=%s' % (
                              now - t_start, state, raw, tick_val, now - tick_t, pending is not None, playing,
                              live, '%.2f' % local if local is not None else None, err, mpv.speed, cur_hits,
                              (uri or '')[-28:]), flush=True)
                elif started:
                    if live:
                        print('\r直播跟随中   电视已播 %s   小窗 %s   ' % (
                            hms(raw or 0), hms(local) if local is not None else '--'), end='', flush=True)
                    else:
                        print('\r电视 %s / %s   小窗 %s   偏差 %s   速度 %.2f   ' % (
                            hms(raw or 0), hms(dur or 0), hms(local) if local is not None else '--',
                            '%+.1fs' % err if playing else ' -- ', mpv.speed), end='', flush=True)
                elif now - t_start > 2:
                    if watch:
                        waiting = note or (NOTE_WAIT if not tv_active else OSD_ATTACH)
                    else:
                        waiting = '等待电视起播…（进度 %s，电视已取流 %d 次）' % (hms(raw or 0), cur_hits)
                    print('\r%s（电视：%s%s）   ' % (waiting, state_cn(state), quit_hint), end='', flush=True)
                if not started and not watch and not slow_hinted and now - t_start > 25:
                    slow_hinted = True
                    print('\n提示：电视长时间没有起播。可能是电视不支持该格式，或者被防火墙拦截'
                          '（需允许 Python 访问"公用网络"）。')
            time.sleep(0.08)

    ret = 'quit'
    try:
        while True:
            ret = run_once()
            if ret != 'reload':
                break
    finally:
        stop_evt.set()
        key_disp.close(drain=True, timeout=3.0)
        if (not watch and video_path and ret != 'auto_next'
                and isinstance(cfg, dict) and cfg.get('remember_resume', True)
                and last_known_pos is not None):
            if update_resume_pos(cfg, video_path, last_known_pos, last_known_dur):
                save_cfg(cfg)
    return ret


def main():
    ap = argparse.ArgumentParser(
        description='电视（DLNA）播放视频，电脑上用 mpv 小窗同步跟播；不带视频则自动同步电视正在播放的内容。',
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=(
            '运行后快捷键（在本窗口按）：\n'
            '  空格 暂停/继续    ←/→ 后退/前进 10 秒    ↑/↓ 电视音量    M 电视静音\n'
            '  [ / ] 同步微调（小窗延后/提前 0.1 秒）    m 小窗静音    r 重新对齐    q 退出\n'
            '在小窗里直接操作（暂停、拖进度条）也会同步到电视。\n'
            '\n'
            '跟随模式（不带视频）：自动同步电视正在播放的内容，电视换了内容会自动跟上。\n'
            '只能跟上"投屏"到电视的内容；电视自带 App、机顶盒/直播、U 盘里的内容读不到。\n'
            '此模式下退出不会停止电视。'))
    ap.add_argument('video', nargs='?', help='要播放的视频文件；不带则进入跟随模式')
    ap.add_argument('--size', default='480x270', help='小窗最大尺寸，默认 480x270')
    ap.add_argument('--unmute', action='store_true', help='小窗也出声（默认静音，声音由电视输出）')
    ap.add_argument('--offset', type=float, default=None, help='同步微调（秒）：小窗比电视提前的量，默认 0')
    ap.add_argument('--tv', help='指定电视（名称或 IP 的一部分），默认自动搜索')
    ap.add_argument('--port', type=int, default=8200, help='本机 HTTP 端口，默认 8200')
    ap.add_argument('--no-resume', action='store_true', help='本次不从上次断点续播，从头开始')
    ap.add_argument('--no-auto-next', action='store_true', help='播完后不自动连播同目录下一集')
    ap.add_argument('--local-only', action='store_true', help=argparse.SUPPRESS)
    ap.add_argument('--no-push', action='store_true', help=argparse.SUPPRESS)
    ap.add_argument('--debug', action='store_true', help=argparse.SUPPRESS)
    ap.add_argument('--exit-after', type=float, default=0, help=argparse.SUPPRESS)
    ap.add_argument('--console', action='store_true', help='用命令行方式操作，不开图形窗口')
    ap.add_argument('--version', action='version', version='电视同步小窗 V' + __version__, help='显示版本号')
    args = ap.parse_args()
    if not args.console:
        import tvsync_gui
        return tvsync_gui.run(args)  # 默认打开中文图形操作窗口
    setup_console()
    try:
        run_session(args, args.video)
    except UserError as e:
        print('\n出错：' + str(e))
        raise SystemExit(1)
    finally:
        adb_cleanup()


def _push_to_tv(tv, video, mime, url):
    meta = escape(
        '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/" '
        'xmlns:dlna="urn:schemas-dlna-org:metadata-1-0/" id="0" parentID="-1" restricted="1">'
        '<upnp:class>object.item.videoItem</upnp:class><dc:title>%s</dc:title>'
        '<res protocolInfo="http-get:*:%s:*">%s</res></DIDL-Lite>'
        % (escape(os.path.splitext(os.path.basename(video))[0]), mime, escape(url)))
    ok, res, _ = tv.avt(
        'SetAVTransportURI',
        '<CurrentURI>%s</CurrentURI><CurrentURIMetaData>%s</CurrentURIMetaData>' % (escape(url), meta))
    if not ok:
        print('带元数据推送失败（%s），改为不带元数据重试…' % res)
        ok, res, _ = tv.avt('SetAVTransportURI',
                            '<CurrentURI>%s</CurrentURI><CurrentURIMetaData></CurrentURIMetaData>' % escape(url))
    if not ok:
        raise UserError('电视拒绝了推送：%s' % res)
    time.sleep(0.5)
    ok, res, _ = tv.avt('Play', '<Speed>1</Speed>')
    if not ok:
        raise UserError('电视无法开始播放：%s' % res)


def run_session(args, video):
    """跑一次会话：把视频推送到电视（video 非空），或跟随电视正在播放的内容（video 为空）。"""
    if not os.path.isfile(MPV):
        raise UserError('找不到 mpv：%s' % MPV)
    m = re.match(r'^(\d{3,5})x(\d{3,5})$', args.size)
    if not m:
        raise UserError('--size 格式应为 宽x高，例如 640x360')
    size = (int(m[1]), int(m[2]))
    cfg = load_cfg()
    offset = args.offset if args.offset is not None else cfg.get('offset', 0.0)
    Handler.DEBUG = args.debug
    my_ip = local_ip_for('223.5.5.5')
    saved_size, win_pos = load_window_geom(cfg, 'mpv_window', size)
    launch_size = saved_size if args.size == '480x270' else size

    if not video:  # 跟随模式：不推送，自动同步电视正在播放的内容
        tv = find_tv(args, cfg, my_ip)
        save_cfg(cfg)
        tv.audio = AudioState(tv.ip)
        print('跟随模式：自动同步「%s」正在播放的内容，电视换了内容会自动跟上。\n'
              '注意：只能跟上"投屏"到电视的内容；电视自带 App、机顶盒/直播、U 盘里的内容读不到。' % tv.name)
        mpv = Mpv()
        CURRENT.update(tv=tv, mpv=mpv, video=None, after_ep=None, ended_reason=None)
        try:
            mpv.launch(None, launch_size, muted=not args.unmute, pos=win_pos)
            if not mpv.connect():
                raise UserError('mpv 小窗启动失败')
            follow(tv, mpv, offset, cfg, args, watch=True)
        finally:
            if mpv.running() and cfg.get('remember_window', True):
                rect = get_window_rect(mpv.proc.pid)
                if rect and save_window_geom(cfg, 'mpv_window', rect):
                    save_cfg(cfg)
            mpv.close()  # 不停止电视：内容不是本机推送的
            tv.audio.close()
            CURRENT.update(tv=None, mpv=None, video=None, after_ep=None)
        return

    video = os.path.abspath(video)
    if not os.path.isfile(video):
        raise UserError('找不到文件：%s' % video)
    mime = MIME.get(os.path.splitext(video)[1].lower(), 'video/octet-stream')
    print('视频：%s（%.1f GB，%s）' % (os.path.basename(video), os.path.getsize(video) / 2**30, mime))

    tv = None
    if not args.local_only:
        tv = find_tv(args, cfg, my_ip)
        tv.audio = AudioState(tv.ip)
        my_ip = local_ip_for(tv.ip)

    srv, port = start_server(video, mime, my_ip, args.port)
    url = 'http://%s:%d%s' % (my_ip, port, srv.media_path)
    mpv = Mpv()
    CURRENT.update(tv=tv, mpv=mpv, video=video, after_ep=None, ended_reason=None)
    try:
        mpv.launch(video, launch_size, muted=not args.unmute, pos=win_pos)
        if not mpv.connect():
            raise UserError('mpv 小窗启动失败')
        if args.local_only:
            local_only(mpv, url)
            return

        print('取流地址：%s' % url)
        if args.no_push:
            follow(tv, mpv, offset, cfg, args, srv=srv, video_path=video)
            raise SystemExit(0)

        cur_video = video
        while cur_video:
            if cur_video != video:
                mime = MIME.get(os.path.splitext(cur_video)[1].lower(), 'video/octet-stream')
                print('\n下一集：%s（%.1f GB，%s）' % (
                    os.path.basename(cur_video), os.path.getsize(cur_video) / 2**30, mime))
                srv.close()
                srv, port = start_server(cur_video, mime, my_ip, args.port)
                url = 'http://%s:%d%s' % (my_ip, port, srv.media_path)
                CURRENT['video'] = cur_video
                if mpv.running():
                    try:
                        mpv.set('pause', True)
                        mpv.load(cur_video)
                    except OSError:
                        pass

            _push_to_tv(tv, cur_video, mime, url)
            print('已推送到「%s」，等待电视起播…' % tv.name)
            cfg.update(tv_location=tv.location, offset=round(offset, 2))
            save_cfg(cfg)
            resume_pos = None if getattr(args, 'no_resume', False) else get_resume_pos(cfg, cur_video)
            res = follow(tv, mpv, offset, cfg, args, srv=srv, video_path=cur_video, resume_pos=resume_pos)
            if res == 'power_off':
                CURRENT['ended_reason'] = 'power_off'
                break
            if res == 'auto_next':
                nxt = neighbor_video(cur_video, 1)
                if nxt and os.path.isfile(nxt):
                    cur_video = nxt
                    continue
            break
    finally:
        if mpv.running() and cfg.get('remember_window', True):
            rect = get_window_rect(mpv.proc.pid)
            if rect and save_window_geom(cfg, 'mpv_window', rect):
                save_cfg(cfg)
        mpv.close()
        if tv:
            tv.audio.close()
        if tv and not args.no_push:
            tv.avt('Stop')
            print('\n已停止电视播放。')
        if tv and CURRENT.get('ended_reason') == 'power_off' and not getattr(args, 'gui', False):
            tv.press_key(POWER_KEY)
            print('\n' + NOTE_POWER_DONE)
        srv.close()
        for line in srv.log:
            print('[电视取流] ' + line)
        CURRENT.update(tv=None, mpv=None, video=None, after_ep=None)


if __name__ == '__main__':
    try:
        main()
    except SystemExit:
        raise
    except BaseException:  # 用 pythonw 启动时没有控制台，出错要弹窗说明，否则会一声不响地退出
        import traceback
        try:
            tvsync_gui.show_error('电视同步小窗 出错了', traceback.format_exc())
        except Exception:
            pass
        raise SystemExit(1)
