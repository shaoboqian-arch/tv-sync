#!/usr/bin/env python3
"""独立可封装的电视信息链接模块（纯标准库，支持脱离 GUI 单独导入或作为 CLI 使用）。

核心能力：
1. 封装友好路径：自动识别源码运行 / PyInstaller 冻结打包（_MEIPASS / exe 同级目录），统一解析外部工具。
2. 统一电视档案模型 TvDeviceInfo：涵盖 IP、MAC、品牌型号、DLNA 控制地址、按键端口、ADB 状态与伴侣 APK 版本，
   支持导出与导入 tvsync://tv?... 快速连接码（脱敏无本机路径）。
3. 同网段极速发现与防 IP 漂移：并发融合多网卡 SSDP + ARP 表 + 高并发端口探测；路由器重分配 IP 时按 MAC 自动重定位。
4. 5 项联机体检清单与一键接入：可直接更新 tvsync 配置供遥控器/外部集成调用。
"""
import argparse
import base64
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from xml.sax.saxutils import unescape

NO_WINDOW = 0x08000000 if os.name == 'nt' else 0
MSEARCH = ('M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\n'
           'MAN: "ssdp:discover"\r\nMX: 2\r\nST: %s\r\n\r\n')
AVT = 'urn:schemas-upnp-org:service:AVTransport:1'
RC = 'urn:schemas-upnp-org:service:RenderingControl:1'
DLNA_PROBE_PATHS = (
    (38400, '/MediaServer/rendererdevicedesc.xml'),
    (49152, '/description.xml'),
    (49153, '/description.xml'),
    (1234, '/description.xml'),
    (2869, '/upnphost/udhisapi.dll?content=uuid:0'),
)
TV_PROBE_PORTS = (5555, 7778, 7779, 38400, 49152)
KEY_PORTS = (7778, 7779)
BANNER_PKG = 'com.tvsync.banner'


# ── 封装路径与外部工具定位 ────────────────────────────────────────────

def is_frozen():
    """是否处于 PyInstaller / cx_Freeze 等打包后的可执行环境。"""
    return bool(getattr(sys, 'frozen', False))


def bundle_dir():
    """只读内置资源目录（源码目录或 PyInstaller 解包目录 _MEIPASS）。"""
    meipass = getattr(sys, '_MEIPASS', None)
    if meipass and os.path.isdir(meipass):
        return os.path.abspath(meipass)
    return os.path.dirname(os.path.abspath(__file__))


def app_dir():
    """可执行文件或主脚本所在目录（适合放置伴随工具文件夹）。"""
    if is_frozen():
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def data_dir():
    """可写配置与日志目录：优先程序目录便携存放，不可写时回落到用户配置目录。"""
    base = app_dir()
    probe = os.path.join(base, '.tvsync_write_probe')
    try:
        with open(probe, 'w', encoding='utf-8') as f:
            f.write('')
        os.remove(probe)
        return base
    except OSError:
        appdata = os.environ.get('APPDATA') or os.path.expanduser('~')
        target = os.path.join(appdata, 'tv-sync')
        os.makedirs(target, exist_ok=True)
        return target


def resolve_tool(name):
    """按「程序同级目录 → 打包解包目录 → 系统标准目录 → PATH」顺序定位工具。"""
    key = (name or '').strip().lower()
    is_win = os.name == 'nt'
    candidates = []
    if key == 'adb':
        exe = 'adb.exe' if is_win else 'adb'
        sdk_adb = os.path.expandvars(r'%LOCALAPPDATA%\Android\Sdk\platform-tools\adb.exe')
        candidates.extend([
            sdk_adb,
            os.path.join(app_dir(), 'scrcpy', exe),
            os.path.join(app_dir(), 'adb', exe),
            os.path.join(app_dir(), exe),
            os.path.join(bundle_dir(), 'scrcpy', exe),
            os.path.join(bundle_dir(), 'adb', exe),
        ])
    elif key == 'scrcpy':
        exe = 'scrcpy.exe' if is_win else 'scrcpy'
        candidates.extend([
            os.path.join(app_dir(), 'scrcpy', exe),
            os.path.join(app_dir(), exe),
            os.path.join(bundle_dir(), 'scrcpy', exe),
        ])
    elif key == 'mpv':
        exe = 'mpv.exe' if is_win else 'mpv'
        candidates.extend([
            os.path.join(app_dir(), 'mpv', exe),
            os.path.join(app_dir(), exe),
            os.path.join(bundle_dir(), 'mpv', exe),
        ])
    elif key == 'ffmpeg':
        exe = 'ffmpeg.exe' if is_win else 'ffmpeg'
        candidates.extend([
            os.path.join(app_dir(), 'ffmpeg', exe),
            os.path.join(app_dir(), 'ffmpeg', 'bin', exe),
            os.path.join(app_dir(), exe),
            os.path.join(bundle_dir(), 'ffmpeg', exe),
            os.path.join(bundle_dir(), 'ffmpeg', 'bin', exe),
            os.path.expandvars(r'%LOCALAPPDATA%\Programs\ffmpeg\bin\ffmpeg.exe'),
            r'C:\ffmpeg\bin\ffmpeg.exe',
        ])
    else:
        exe = f'{name}.exe' if (is_win and not name.endswith('.exe')) else name
        candidates.extend([
            os.path.join(app_dir(), exe),
            os.path.join(bundle_dir(), exe),
        ])

    for path in candidates:
        if path and os.path.isfile(path):
            return os.path.abspath(path)
    found = shutil.which(key) or shutil.which(name)
    return os.path.abspath(found) if found else None


# ── 工具与协议小函数 ──────────────────────────────────────────────────

def normalize_mac(mac):
    """把 AA-BB-CC-DD-EE-FF / aabbccddeeff 规范成 AA:BB:CC:DD:EE:FF；无效返回空串。"""
    hex_chars = re.sub(r'[^0-9A-Fa-f]', '', str(mac or ''))
    if len(hex_chars) != 12:
        return ''
    if hex_chars.lower() in ('ffffffffffff', '000000000000'):
        return ''
    return ':'.join(hex_chars[i:i + 2].upper() for i in range(0, 12, 2))


def is_private_lan_ip(ip):
    """是否私网单播 IPv4（排除环回 127.* 与链路本地 169.254.*）。"""
    try:
        addr = ipaddress.IPv4Address(str(ip).strip())
    except ValueError:
        return False
    return bool(addr.is_private and not addr.is_loopback and not addr.is_link_local)


def _xml_tag(xml, name):
    m = re.search(rf'<(?:\w+:)?{re.escape(name)}\b[^>]*>(.*?)</(?:\w+:)?{re.escape(name)}>', xml or '', re.S | re.I)
    return unescape(m.group(1)).strip() if m else ''


def _fetch_text(url, timeout=2.5):
    req = urllib.request.Request(url, headers={'User-Agent': 'TVSync-Connector/1.4'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode('utf-8', 'replace')


def _tcp_probe(ip, port, timeout=0.45):
    """快速探测 TCP 端口是否开放，返回 (is_open, latency_ms_or_none)。"""
    t0 = time.monotonic()
    try:
        with socket.create_connection((ip, int(port)), timeout=timeout):
            return True, round((time.monotonic() - t0) * 1000.0, 1)
    except OSError:
        return False, None


def _lan_ipv4_candidates():
    """列出本机可能的局域网 IPv4 地址，优先真实物理网卡。"""
    found = []
    # 先借助 UDP 路由探针拿到默认出站网卡
    for peer in ('192.168.1.1', '192.168.0.1', '10.0.0.1', '172.16.0.1'):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((peer, 1900))
            ip = s.getsockname()[0]
            if is_private_lan_ip(ip) and ip not in found:
                found.append(ip)
        except OSError:
            pass
        finally:
            s.close()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if is_private_lan_ip(ip) and ip not in found:
                found.append(ip)
    except OSError:
        pass
    return found


def parse_arp_output(text):
    """解析 Windows/类 Unix 的 arp -a 输出，返回 {ip: normalized_mac}。"""
    mapping = {}
    for line in (text or '').splitlines():
        m = re.search(r'(\d{1,3}(?:\.\d{1,3}){3})\s+([0-9A-Fa-f]{2}(?:[:-][0-9A-Fa-f]{2}){5})', line)
        if not m:
            continue
        ip, mac = m.group(1), normalize_mac(m.group(2))
        if not mac or not is_private_lan_ip(ip):
            continue
        mapping[ip] = mac
    return mapping


def read_arp_table():
    """读取本机 ARP 缓存表，返回 {ip: MAC}。"""
    try:
        r = subprocess.run(
            ['arp', '-a'],
            capture_output=True, text=True, encoding='utf-8', errors='replace',
            timeout=3, creationflags=NO_WINDOW,
        )
        return parse_arp_output(r.stdout)
    except (OSError, subprocess.SubprocessError):
        return {}


def parse_dlna_description(ip, location, timeout=2.5):
    """从 DLNA description XML 解析电视名称、厂商、型号与控制地址。"""
    xml = _fetch_text(location, timeout=timeout)
    base = _xml_tag(xml, 'URLBase') or location

    def service_ctrl(stype):
        m = re.search(
            rf'<service\b[^>]*>.*?<serviceType>\s*{re.escape(stype)}\s*</serviceType>.*?</service>',
            xml, re.S | re.I,
        )
        if not m:
            return ''
        ctrl = _xml_tag(m.group(0), 'controlURL')
        return urllib.parse.urljoin(base, ctrl) if ctrl else ''

    return {
        'ip': ip,
        'name': _xml_tag(xml, 'friendlyName') or ip,
        'manufacturer': _xml_tag(xml, 'manufacturer'),
        'model': _xml_tag(xml, 'modelName'),
        'dlna_location': location,
        'avt_url': service_ctrl(AVT),
        'rc_url': service_ctrl(RC),
    }


# ── 统一电视档案模型 & 连接码 ─────────────────────────────────────────

@dataclass
class TvDeviceInfo:
    """统一电视链接档案，既可用于连接当前会话，也可导出为 tvsync:// 分享连接码。"""

    ip: str
    name: str = ''
    alias: str = ''
    mac: str = ''
    manufacturer: str = ''
    model: str = ''
    android_ver: str = ''
    resolution: str = ''
    dlna_location: str = ''
    avt_url: str = ''
    rc_url: str = ''
    adb_port: int = 5555
    key_port: int = 0
    capabilities: dict = field(default_factory=lambda: {
        'dlna': False,
        'adb_open': False,
        'adb_auth': False,
        'key_service': False,
        'companion_ver': 0,
    })
    latency_ms: float | None = None
    last_seen: float = 0.0
    last_connected: float = 0.0
    discovery_sources: list[str] = field(default_factory=list)

    def __post_init__(self):
        self.ip = str(self.ip or '').strip()
        self.mac = normalize_mac(self.mac)
        caps = {
            'dlna': bool(self.avt_url or self.rc_url),
            'adb_open': False,
            'adb_auth': False,
            'key_service': bool(self.key_port),
            'companion_ver': 0,
        }
        if isinstance(self.capabilities, dict):
            caps.update(self.capabilities)
        if self.avt_url:
            caps['dlna'] = True
        if self.key_port:
            caps['key_service'] = True
        self.capabilities = caps
        if not self.name:
            self.name = self.ip
        if self.discovery_sources is None:
            self.discovery_sources = []

    def display_name(self):
        if self.alias and self.alias.strip():
            return f'{self.alias.strip()} ({self.ip})'
        if self.name and self.name != self.ip:
            return f'{self.name} ({self.ip})'
        if self.model:
            return f'{self.model} ({self.ip})'
        return self.ip

    def to_dict(self):
        d = asdict(self)
        d['mac'] = normalize_mac(self.mac)
        return d

    @classmethod
    def from_dict(cls, data):
        d = dict(data or {})
        return cls(
            ip=d.get('ip', ''),
            name=d.get('name', ''),
            alias=d.get('alias', ''),
            mac=d.get('mac', ''),
            manufacturer=d.get('manufacturer', ''),
            model=d.get('model', ''),
            android_ver=d.get('android_ver', ''),
            resolution=d.get('resolution', ''),
            dlna_location=d.get('dlna_location', ''),
            avt_url=d.get('avt_url', ''),
            rc_url=d.get('rc_url', ''),
            adb_port=int(d.get('adb_port') or 5555),
            key_port=int(d.get('key_port') or 0),
            capabilities=d.get('capabilities') or {},
            latency_ms=d.get('latency_ms'),
            last_seen=float(d.get('last_seen') or 0.0),
            last_connected=float(d.get('last_connected') or 0.0),
            discovery_sources=list(d.get('discovery_sources') or []),
        )

    def to_connect_uri(self):
        """生成脱敏快速连接码（tvsync://tv?v=1&data=...），不含本机文件或账号隐私。"""
        payload = {
            'ip': self.ip,
            'name': self.name,
            'alias': self.alias,
            'mac': normalize_mac(self.mac),
            'manufacturer': self.manufacturer,
            'model': self.model,
            'adb_port': int(self.adb_port or 5555),
            'key_port': int(self.key_port or 0),
        }
        if self.dlna_location:
            payload['dlna_location'] = self.dlna_location
        if self.avt_url:
            payload['avt_url'] = self.avt_url
        if self.rc_url:
            payload['rc_url'] = self.rc_url
        compact = {k: v for k, v in payload.items() if v not in ('', None, 0)}
        raw = json.dumps(compact, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        token = base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')
        return f'tvsync://tv?v=1&data={token}'


def parse_connect_uri(text):
    """解析 tvsync://tv?...、JSON 字符串、或 IP / IP:port / http URL，返回 TvDeviceInfo。"""
    s = (text or '').strip()
    if not s:
        raise ValueError('连接信息为空')

    if s.lower().startswith('tvsync://'):
        parsed = urllib.parse.urlparse(s)
        qs = urllib.parse.parse_qs(parsed.query)
        data_list = qs.get('data') or []
        if data_list:
            token = data_list[0].strip()
            pad = '=' * (-len(token) % 4)
            try:
                raw = base64.urlsafe_b64decode((token + pad).encode('ascii')).decode('utf-8')
                obj = json.loads(raw)
                if isinstance(obj, dict) and obj.get('ip'):
                    return TvDeviceInfo.from_dict(obj)
            except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as e:
                raise ValueError(f'无效的 tvsync:// 连接码：{e}') from e
        ip_q = (qs.get('ip') or [''])[0].strip()
        if ip_q:
            return TvDeviceInfo(ip=ip_q, mac=(qs.get('mac') or [''])[0], name=(qs.get('name') or [ip_q])[0])
        if parsed.hostname:
            return TvDeviceInfo(ip=parsed.hostname)
        raise ValueError('tvsync:// 链接缺少电视 IP 或 data 参数')

    if s.startswith('{'):
        try:
            obj = json.loads(s)
        except json.JSONDecodeError as e:
            raise ValueError(f'JSON 连接信息格式错误：{e}') from e
        if not isinstance(obj, dict) or not obj.get('ip'):
            raise ValueError('JSON 中缺少 ip 字段')
        return TvDeviceInfo.from_dict(obj)

    if '://' in s:
        parsed = urllib.parse.urlparse(s)
        host = (parsed.hostname or '').strip()
        if not host:
            raise ValueError(f'无法从地址解析电视 IP：{s}')
        info = TvDeviceInfo(ip=host)
        if parsed.scheme in ('http', 'https') and parsed.path.lower().endswith('.xml'):
            info.dlna_location = s
        return info

    # 纯 IP 或 IP:port
    host = s.split(':', 1)[0].strip()
    port = None
    if ':' in s:
        try:
            port = int(s.split(':', 1)[1].strip())
        except ValueError:
            port = None
    try:
        ipaddress.IPv4Address(host)
    except ValueError as e:
        raise ValueError(f'无法识别的电视地址或连接码：{s}') from e
    kwargs = {'ip': host}
    if port and port != 5555 and port in (38400, 49152, 49153, 1234):
        kwargs['dlna_location'] = f'http://{host}:{port}/description.xml'
    elif port and 1 <= port <= 65535:
        kwargs['adb_port'] = port
    return TvDeviceInfo(**kwargs)


# ── 同网极速发现与连接引擎 ────────────────────────────────────────────

class TvConnector:
    """面向同一局域网电视的发现、MAC 防漂移重定位、能力体检与一键连接引擎。"""

    def __init__(self, adb_path=None, timeout=1.5):
        self.adb_path = adb_path or resolve_tool('adb')
        self.timeout = float(timeout)

    def _ssdp_discover(self):
        """多网卡并发发送 SSDP M-SEARCH，返回 [(ip, location, source), ...]。"""
        nics = _lan_ipv4_candidates()
        if not nics:
            nics = ['0.0.0.0']
        hits = []
        seen_loc = set()

        def query_nic(nic_ip, st):
            out = []
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            try:
                if nic_ip != '0.0.0.0':
                    s.bind((nic_ip, 0))
                s.settimeout(self.timeout)
                msg = (MSEARCH % st).encode('ascii')
                for _ in range(2):
                    s.sendto(msg, ('239.255.255.250', 1900))
                deadline = time.monotonic() + self.timeout
                while True:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        break
                    s.settimeout(rem)
                    try:
                        data, addr = s.recvfrom(4096)
                    except (socket.timeout, OSError):
                        break
                    m = re.search(r'(?im)^location:\s*(\S+)', data.decode('utf-8', 'replace'))
                    if m:
                        out.append((addr[0], m.group(1).strip()))
            except OSError:
                pass
            finally:
                s.close()
            return out

        tasks = []
        with ThreadPoolExecutor(max_workers=min(8, max(2, len(nics) * 2))) as ex:
            for nic in nics:
                for st in (AVT, 'urn:schemas-upnp-org:device:MediaRenderer:1'):
                    tasks.append(ex.submit(query_nic, nic, st))
            for fut in as_completed(tasks):
                for ip, loc in fut.result():
                    key = (ip, loc)
                    if key not in seen_loc:
                        seen_loc.add(key)
                        hits.append((ip, loc, 'ssdp'))
        return hits

    def _ssdp_probe_host(self, ip, port=1900):
        """直接向单台主机 UDP 1900 发 M-SEARCH，兼容组播被隔离的路由器。"""
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        try:
            s.settimeout(0.8)
            for st in (AVT, 'urn:schemas-upnp-org:device:MediaRenderer:1', 'upnp:rootdevice'):
                s.sendto((MSEARCH % st).encode('ascii'), (ip, port))
            deadline = time.monotonic() + 0.8
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                s.settimeout(rem)
                try:
                    data, _ = s.recvfrom(4096)
                except (socket.timeout, OSError):
                    break
                m = re.search(r'(?im)^location:\s*(\S+)', data.decode('utf-8', 'replace'))
                if m:
                    return m.group(1).strip()
        except OSError:
            pass
        finally:
            s.close()
        return ''

    def _probe_host_ports(self, ip, timeout=0.35):
        """探测单台主机上与电视相关的特征端口，返回端口结果字典。"""
        open_ports = []
        latencies = []
        for port in TV_PROBE_PORTS:
            ok, ms = _tcp_probe(ip, port, timeout=timeout)
            if ok:
                open_ports.append(port)
                if ms is not None:
                    latencies.append(ms)
        if not open_ports:
            return None
        key_port = 7778 if 7778 in open_ports else (7779 if 7779 in open_ports else 0)
        return {
            'ip': ip,
            'open_ports': open_ports,
            'adb_open': 5555 in open_ports,
            'key_port': key_port,
            'latency_ms': min(latencies) if latencies else None,
        }

    def _enrich_dlna(self, dev, known_location=''):
        loc = known_location or dev.dlna_location
        if not loc:
            loc = self._ssdp_probe_host(dev.ip)
        if loc:
            try:
                info = parse_dlna_description(dev.ip, loc, timeout=1.8)
                if info.get('name'):
                    dev.name = info['name']
                dev.manufacturer = info.get('manufacturer') or dev.manufacturer
                dev.model = info.get('model') or dev.model
                dev.dlna_location = info.get('dlna_location') or loc
                dev.avt_url = info.get('avt_url') or dev.avt_url
                dev.rc_url = info.get('rc_url') or dev.rc_url
                if dev.avt_url:
                    dev.capabilities['dlna'] = True
                return
            except Exception:
                pass
        # 兜底直接试常见 DLNA XML 端口
        for port, path in DLNA_PROBE_PATHS:
            url = f'http://{dev.ip}:{port}{path}'
            try:
                info = parse_dlna_description(dev.ip, url, timeout=1.0)
                if info.get('avt_url') or info.get('name'):
                    if info.get('name') and (not dev.name or dev.name == dev.ip):
                        dev.name = info['name']
                    dev.manufacturer = info.get('manufacturer') or dev.manufacturer
                    dev.model = info.get('model') or dev.model
                    dev.dlna_location = url
                    dev.avt_url = info.get('avt_url') or dev.avt_url
                    dev.rc_url = info.get('rc_url') or dev.rc_url
                    if dev.avt_url:
                        dev.capabilities['dlna'] = True
                    return
            except Exception:
                continue

    def _adb_authorized_serials(self):
        """非阻塞查询当前已连接且已授权的 adb serial 集合。"""
        if not self.adb_path or not os.path.isfile(self.adb_path):
            return set()
        try:
            r = subprocess.run(
                [self.adb_path, 'devices'],
                capture_output=True, text=True, encoding='utf-8', errors='replace',
                timeout=3, creationflags=NO_WINDOW,
            )
            serials = set()
            for line in r.stdout.splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[1] == 'device':
                    serials.add(parts[0].strip())
            return serials
        except (OSError, subprocess.SubprocessError):
            return set()

    def _enrich_adb_nonblocking(self, dev, connect_if_open=False):
        """若 ADB 已授权（或允许短连接试探），读取型号、系统版本、分辨率和伴侣 APK 版本。"""
        if not self.adb_path or not os.path.isfile(self.adb_path):
            return
        serial = f'{dev.ip}:{dev.adb_port or 5555}'
        authorized = self._adb_authorized_serials()
        if serial not in authorized and connect_if_open and dev.capabilities.get('adb_open'):
            try:
                subprocess.run(
                    [self.adb_path, 'connect', serial],
                    capture_output=True, text=True, timeout=3, creationflags=NO_WINDOW,
                )
                authorized = self._adb_authorized_serials()
            except (OSError, subprocess.SubprocessError):
                return
        if serial not in authorized:
            return
        dev.capabilities['adb_auth'] = True
        try:
            cmd = (
                'echo __MODEL__=$(getprop ro.product.model);'
                'echo __BRAND__=$(getprop ro.product.manufacturer);'
                'echo __VER__=$(getprop ro.build.version.release);'
                'wm size 2>/dev/null;'
                f'dumpsys package {BANNER_PKG} 2>/dev/null | grep -m1 versionCode='
            )
            r = subprocess.run(
                [self.adb_path, '-s', serial, 'shell', cmd],
                capture_output=True, text=True, encoding='utf-8', errors='replace',
                timeout=4, creationflags=NO_WINDOW,
            )
            out = r.stdout or ''
            for line in out.splitlines():
                line = line.strip()
                if line.startswith('__MODEL__='):
                    val = line.split('=', 1)[1].strip()
                    if val:
                        dev.model = dev.model or val
                elif line.startswith('__BRAND__='):
                    val = line.split('=', 1)[1].strip()
                    if val:
                        dev.manufacturer = dev.manufacturer or val
                elif line.startswith('__VER__='):
                    val = line.split('=', 1)[1].strip()
                    if val:
                        dev.android_ver = val
                elif 'Physical size:' in line or 'Override size:' in line:
                    m = re.search(r'(\d+x\d+)', line)
                    if m:
                        dev.resolution = m.group(1)
                elif 'versionCode=' in line:
                    m = re.search(r'versionCode=(\d+)', line)
                    if m:
                        dev.capabilities['companion_ver'] = int(m.group(1))
        except (OSError, subprocess.SubprocessError):
            pass

    def _candidate_ips(self, deep=False, arp_map=None, extra_ips=None):
        candidates = []
        seen = set()

        def add_ip(ip):
            if is_private_lan_ip(ip) and ip not in seen:
                seen.add(ip)
                candidates.append(ip)

        for ip in (extra_ips or ()):
            add_ip(ip)
        for ip in (arp_map or {}).keys():
            add_ip(ip)

        if deep:
            nics = _lan_ipv4_candidates()
            for nic in nics[:2]:
                net = ipaddress.IPv4Network(f'{nic}/24', strict=False)
                for host in net.hosts():
                    ip_s = str(host)
                    if ip_s != nic:
                        add_ip(ip_s)
        return candidates

    def scan_lan(self, deep=False, enrich_adb=True, progress_cb=None, known_devices=None):
        """并发扫描同网段电视（SSDP + ARP/网段端口探测），返回去重排序后的 TvDeviceInfo 列表。"""
        now = time.time()
        arp_map = read_arp_table()
        known_by_ip = {}
        extra_ips = []
        for item in (known_devices or ()):
            info = item if isinstance(item, TvDeviceInfo) else TvDeviceInfo.from_dict(item)
            if info.ip:
                known_by_ip[info.ip] = info
                extra_ips.append(info.ip)

        if progress_cb:
            progress_cb('正在扫描同网段电视（SSDP + 端口探测）…')

        by_ip = {}

        def ensure_dev(ip):
            if ip not in by_ip:
                old = known_by_ip.get(ip)
                by_ip[ip] = TvDeviceInfo(
                    ip=ip,
                    name=(old.name if old else ip),
                    alias=(old.alias if old else ''),
                    mac=arp_map.get(ip, old.mac if old else ''),
                    manufacturer=(old.manufacturer if old else ''),
                    model=(old.model if old else ''),
                    last_seen=now,
                    last_connected=(old.last_connected if old else 0.0),
                )
            return by_ip[ip]

        ssdp_hits = []
        port_hits = {}
        cand_ips = self._candidate_ips(deep=deep, arp_map=arp_map, extra_ips=extra_ips)

        with ThreadPoolExecutor(max_workers=32) as ex:
            ssdp_fut = ex.submit(self._ssdp_discover)
            port_futs = {ex.submit(self._probe_host_ports, ip, 0.25 if deep else 0.4): ip for ip in cand_ips}
            ssdp_hits = ssdp_fut.result()
            for fut in as_completed(port_futs):
                res = fut.result()
                if res:
                    port_hits[res['ip']] = res

        for ip, loc, src in ssdp_hits:
            dev = ensure_dev(ip)
            dev.dlna_location = loc
            if src not in dev.discovery_sources:
                dev.discovery_sources.append(src)

        for ip, res in port_hits.items():
            # 仅靠 49152/38400 端口开放还不足以认定是电视（可能是路由器/NAS）；需结合 SSDP/DLNA 或 7778/7779/5555
            dev = ensure_dev(ip)
            dev.capabilities['adb_open'] = bool(res['adb_open'])
            if res['key_port']:
                dev.key_port = res['key_port']
                dev.capabilities['key_service'] = True
            if res['latency_ms'] is not None:
                dev.latency_ms = res['latency_ms']
            if 'port' not in dev.discovery_sources:
                dev.discovery_sources.append('port')

        # 并发补全 DLNA 信息，并剔除既无 DLNA、也无按键端口、也非已知电视且仅偶然开了通用端口的非电视设备
        with ThreadPoolExecutor(max_workers=8) as ex:
            futs = [ex.submit(self._enrich_dlna, dev, dev.dlna_location) for dev in by_ip.values()]
            for fut in as_completed(futs):
                fut.result()

        filtered = []
        for dev in by_ip.values():
            is_tv = bool(
                dev.avt_url
                or dev.capabilities.get('dlna')
                or dev.capabilities.get('key_service')
                or (dev.ip in known_by_ip and dev.capabilities.get('adb_open'))
                or dev.capabilities.get('adb_open')
            )
            if not is_tv:
                continue
            if dev.latency_ms is None:
                ok, ms = _tcp_probe(dev.ip, dev.key_port or 5555, timeout=0.4)
                if ok:
                    dev.latency_ms = ms
            if enrich_adb:
                self._enrich_adb_nonblocking(dev, connect_if_open=False)
            filtered.append(dev)

        def sort_key(d):
            score = (
                (4 if d.avt_url else 0)
                + (3 if d.capabilities.get('adb_auth') else (2 if d.capabilities.get('adb_open') else 0))
                + (2 if d.capabilities.get('key_service') else 0)
                + (1 if d.alias else 0)
            )
            return (-score, d.latency_ms if d.latency_ms is not None else 9999.0, d.ip)

        filtered.sort(key=sort_key)
        return filtered

    def resolve_ip_by_mac(self, mac, deep_ping=False):
        """当电视 DHCP IP 变更时，根据记录的 MAC 从 ARP 表重定位最新 IP。"""
        target = normalize_mac(mac)
        if not target:
            return ''
        arp = read_arp_table()
        for ip, found_mac in arp.items():
            if found_mac == target:
                return ip
        if not deep_ping:
            return ''
        # 轻触同网段常见端口以刷新 ARP 表
        nics = _lan_ipv4_candidates()
        if nics:
            net = ipaddress.IPv4Network(f'{nics[0]}/24', strict=False)
            with ThreadPoolExecutor(max_workers=48) as ex:
                list(ex.map(lambda h: _tcp_probe(str(h), 7778, timeout=0.12), net.hosts()))
        arp = read_arp_table()
        for ip, found_mac in arp.items():
            if found_mac == target:
                return ip
        return ''

    def probe_device(self, target, enrich_adb=True, allow_mac_fallback=True):
        """对单个目标（IP、tvsync:// 连接码、JSON 或 TvDeviceInfo）执行完整探活并补全档案。"""
        dev = target if isinstance(target, TvDeviceInfo) else parse_connect_uri(target)
        dev = TvDeviceInfo.from_dict(dev.to_dict())
        dev.last_seen = time.time()

        port_res = self._probe_host_ports(dev.ip, timeout=0.6)
        if port_res is None and allow_mac_fallback and dev.mac:
            new_ip = self.resolve_ip_by_mac(dev.mac, deep_ping=False)
            if new_ip and new_ip != dev.ip:
                dev.ip = new_ip
                port_res = self._probe_host_ports(dev.ip, timeout=0.6)

        if port_res:
            dev.capabilities['adb_open'] = bool(port_res['adb_open'])
            if port_res['key_port']:
                dev.key_port = port_res['key_port']
                dev.capabilities['key_service'] = True
            if port_res['latency_ms'] is not None:
                dev.latency_ms = port_res['latency_ms']

        arp = read_arp_table()
        if dev.ip in arp and not dev.mac:
            dev.mac = arp[dev.ip]

        self._enrich_dlna(dev, dev.dlna_location)
        if enrich_adb:
            self._enrich_adb_nonblocking(dev, connect_if_open=True)
        return dev

    def diagnose(self, dev):
        """输出 5 项电视联机体检结果与修复建议，方便 UI 展示或 CLI 排障。"""
        caps = dev.capabilities or {}
        online = bool(dev.latency_ms is not None or caps.get('dlna') or caps.get('adb_open') or caps.get('key_service'))
        adb_ok = bool(caps.get('adb_auth'))
        adb_open = bool(caps.get('adb_open'))
        comp_ver = int(caps.get('companion_ver') or 0)
        return [
            {
                'key': 'lan',
                'label': '局域网可达',
                'ok': online,
                'detail': f'延迟 {dev.latency_ms} ms' if dev.latency_ms is not None else ('在线' if online else '未检测到开放端口'),
                'hint': '' if online else '请确认电脑与电视连在同一个 Wi-Fi/路由器下，并开启电视。',
            },
            {
                'key': 'dlna',
                'label': 'DLNA 投屏服务',
                'ok': bool(caps.get('dlna') and dev.avt_url),
                'detail': dev.name or '已就绪' if dev.avt_url else '未发现 DLNA 投屏入口',
                'hint': '' if dev.avt_url else '请在电视系统设置里开启「多屏互动 / 无线投屏 / DLNA」。',
            },
            {
                'key': 'key_service',
                'label': '遥控按键服务',
                'ok': bool(caps.get('key_service')),
                'detail': f'端口 {dev.key_port} 就绪' if dev.key_port else '未检测到 7778/7779 按键服务',
                'hint': '' if dev.key_port else '非海信/VIDAA 电视若无此端口，可用方向/弹幕功能替代系统按键。',
            },
            {
                'key': 'adb',
                'label': 'USB/网络调试 (ADB)',
                'ok': adb_ok,
                'detail': '已授权就绪' if adb_ok else ('端口 5555 已开，待电视授权' if adb_open else '未打开 5555 调试端口'),
                'hint': '' if adb_ok else ('请在电视屏幕弹窗选「允许调试」。' if adb_open else '打开「设置→关于本机→连点版本号→开发者选项→USB调试」。'),
            },
            {
                'key': 'companion',
                'label': 'TVSync 伴侣端（弹幕+投屏）',
                'ok': comp_ver >= 2,
                'detail': f'已安装 v{comp_ver}' if comp_ver >= 1 else '未安装（首次发弹幕/电脑投屏将自动静默部署）',
                'hint': '' if comp_ver >= 2 else ('已授权 ADB 后会自动升级到 v2。' if adb_ok else '需先授权 ADB 调试。'),
            },
        ]

    def connect(self, target, cfg=None, save_cfg_fn=None):
        """探活并接入目标电视，更新配置字典中的历史档案与默认 IP。"""
        dev = self.probe_device(target, enrich_adb=True, allow_mac_fallback=True)
        dev.last_connected = time.time()
        if cfg is None:
            cfg = {}
        profiles = dict(cfg.get('tv_profiles') or {})
        existing = profiles.get(dev.ip)
        if isinstance(existing, dict) and existing.get('alias') and not dev.alias:
            dev.alias = existing['alias']
        profiles[dev.ip] = dev.to_dict()
        cfg['tv_profiles'] = profiles
        cfg['last_tv_ip'] = dev.ip
        cfg['tv_ip'] = dev.ip
        cfg['selected_tv'] = dev.ip
        if dev.dlna_location:
            cfg['tv_location'] = dev.dlna_location

        # 同步维护旧版 cfg['devices']（兼容 V1.2/V1.3 列表）
        devices = [d for d in (cfg.get('devices') or []) if isinstance(d, dict) and d.get('ip') != dev.ip]
        entry = {'ip': dev.ip, 'name': dev.alias or dev.name or dev.ip, 'last_seen': int(dev.last_connected)}
        if dev.dlna_location:
            entry['location'] = dev.dlna_location
        devices.insert(0, entry)
        cfg['devices'] = devices[:10]

        if save_cfg_fn is not None:
            save_cfg_fn(cfg)
        return dev, cfg


def _cli_main(argv=None):
    parser = argparse.ArgumentParser(description='TVSync 独立电视信息链接模块 CLI')
    sub = parser.add_subparsers(dest='cmd', required=True)

    p_scan = sub.add_parser('scan', help='扫描同一局域网内的电视')
    p_scan.add_argument('--deep', action='store_true', help='额外扫描 /24 网段（路由器隔离 SSDP 时有用）')
    p_scan.add_argument('--json', action='store_true', help='以 JSON 格式输出')

    p_info = sub.add_parser('info', help='探测并体检指定电视（IP 或 tvsync:// 连接码）')
    p_info.add_argument('target')

    p_link = sub.add_parser('link', help='生成可分享/导出的 tvsync:// 快速连接码')
    p_link.add_argument('target')

    p_conn = sub.add_parser('connect', help='解析连接码或 IP 并写入配置')
    p_conn.add_argument('target')

    args = parser.parse_args(argv)
    conn = TvConnector()
    if args.cmd == 'scan':
        devs = conn.scan_lan(deep=args.deep)
        if getattr(args, 'json', False):
            print(json.dumps([d.to_dict() for d in devs], ensure_ascii=False, indent=2))
        else:
            if not devs:
                print('未扫描到同一局域网下的电视（可加 --deep 再试）。')
            for idx, d in enumerate(devs, 1):
                caps = ','.join(k for k in ('dlna', 'key_service', 'adb_open', 'adb_auth') if d.capabilities.get(k))
                print(f'[{idx}] {d.display_name()}  MAC={d.mac or "-"}  延迟={d.latency_ms or "-"}ms  [{caps}]')
        return 0
    if args.cmd in ('info', 'link', 'connect'):
        dev = conn.probe_device(args.target)
        if args.cmd == 'link':
            print(dev.to_connect_uri())
            return 0
        print(json.dumps({
            'device': dev.to_dict(),
            'connect_uri': dev.to_connect_uri(),
            'diagnose': conn.diagnose(dev),
        }, ensure_ascii=False, indent=2))
        return 0
    return 1


if __name__ == '__main__':
    raise SystemExit(_cli_main())
