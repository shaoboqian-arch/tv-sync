#!/usr/bin/env python3
"""Windows 显示器枚举、虚拟显示器驱动（VDD）检测引导、复制屏/扩展屏拓扑安全切换模块。"""
import atexit
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import os
import subprocess
import time
import webbrowser

import tv_connector

try:
    import winreg
except ImportError:  # 非 Windows 环境（或受限构建）兜底
    winreg = None

VDD_RELEASE_URL = 'https://github.com/MikeTheTech/Virtual-Display-Driver/releases/latest'
_DISPLAY_CLASS_KEY = r'SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}'
_VIRTUAL_ADAPTER_KEYWORDS = (
    'virtual display',
    'iddsampledriver',
    'mttvdd',
    'sudomaker',
    'parsec',
    'spacedesk',
    'amyuni',
    'virtual monitor',
)

# SetDisplayConfig 标志位
SDC_TOPOLOGY_INTERNAL = 0x00000001
SDC_TOPOLOGY_CLONE = 0x00000002
SDC_TOPOLOGY_EXTEND = 0x00000004
SDC_APPLY = 0x00000080
MONITORINFOF_PRIMARY = 0x00000001
DISPLAY_DEVICE_ACTIVE = 0x00000001


@dataclass
class MonitorInfo:
    """单个活跃逻辑显示器的坐标与属性。"""

    index: int
    device_name: str
    friendly_name: str
    x: int
    y: int
    width: int
    height: int
    is_primary: bool
    is_virtual: bool = False

    def label(self):
        tags = []
        if self.is_primary:
            tags.append('主屏')
        if self.is_virtual:
            tags.append('虚拟扩展屏')
        suffix = f" · {'/'.join(tags)}" if tags else ''
        name = self.friendly_name or self.device_name or f'显示器 {self.index + 1}'
        return f'{name} ({self.width}x{self.height}{suffix})'


@dataclass
class VddStatus:
    """Windows 虚拟显示器驱动检测状态。"""

    installed: bool
    active: bool
    driver_name: str = ''
    local_installer: str = ''
    download_url: str = VDD_RELEASE_URL
    hint: str = ''


class VddRequiredError(RuntimeError):
    """选择扩展屏模式但系统既无第二块物理屏也未安装虚拟显示器驱动时抛出。"""

    def __init__(self, message='', status=None):
        super().__init__(message or '未检测到第二块显示器或虚拟显示器驱动（VDD），无法开启扩展屏。')
        self.status = status


def is_virtual_adapter_name(name):
    """根据显卡/适配器描述名称判断是否属于常见虚拟显示器驱动。"""
    low = (name or '').strip().lower()
    if not low:
        return False
    return any(kw in low for kw in _VIRTUAL_ADAPTER_KEYWORDS)


class _RECT(ctypes.Structure):
    _fields_ = [('left', wintypes.LONG), ('top', wintypes.LONG),
                ('right', wintypes.LONG), ('bottom', wintypes.LONG)]


class _MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ('cbSize', wintypes.DWORD),
        ('rcMonitor', _RECT),
        ('rcWork', _RECT),
        ('dwFlags', wintypes.DWORD),
        ('szDevice', wintypes.WCHAR * 32),
    ]


class _DISPLAY_DEVICEW(ctypes.Structure):
    _fields_ = [
        ('cb', wintypes.DWORD),
        ('DeviceName', wintypes.WCHAR * 32),
        ('DeviceString', wintypes.WCHAR * 128),
        ('StateFlags', wintypes.DWORD),
        ('DeviceID', wintypes.WCHAR * 128),
        ('DeviceKey', wintypes.WCHAR * 128),
    ]


def virtual_desktop_bounds():
    """返回虚拟桌面边界 (left, top, right, bottom)。"""
    if os.name != 'nt':
        return (0, 0, 1920, 1080)
    try:
        u32 = ctypes.windll.user32
        vx = int(u32.GetSystemMetrics(76))
        vy = int(u32.GetSystemMetrics(77))
        vw = int(u32.GetSystemMetrics(78))
        vh = int(u32.GetSystemMetrics(79))
        if vw > 0 and vh > 0:
            return (vx, vy, vx + vw, vy + vh)
    except Exception:
        pass
    return (0, 0, 1920, 1080)


def _query_adapter_strings(user32):
    """通过 EnumDisplayDevicesW 建立 GDI 设备名 -> 显示适配器名称映射。"""
    names = {}
    i = 0
    while i < 32:
        dev = _DISPLAY_DEVICEW()
        dev.cb = ctypes.sizeof(_DISPLAY_DEVICEW)
        if not user32.EnumDisplayDevicesW(None, i, ctypes.byref(dev), 0):
            break
        if dev.DeviceName:
            names[dev.DeviceName] = (dev.DeviceString or '').strip()
        i += 1
    return names


def list_monitors():
    """枚举当前系统全部活跃显示器（包含主屏与扩展/虚拟屏），主屏排在第一位。"""
    if os.name != 'nt':
        return []
    user32 = ctypes.windll.user32
    adapter_map = _query_adapter_strings(user32)
    collected = []

    MONITORENUMPROC = ctypes.WINFUNCTYPE(
        wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(_RECT), wintypes.LPARAM
    )

    def _cb(hmon, _hdc, _lprc, _lparam):
        mi = _MONITORINFOEXW()
        mi.cbSize = ctypes.sizeof(_MONITORINFOEXW)
        if not user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            return True
        rc = mi.rcMonitor
        w = int(rc.right - rc.left)
        h = int(rc.bottom - rc.top)
        if w <= 0 or h <= 0:
            return True
        dev_name = (mi.szDevice or '').strip()
        friendly = adapter_map.get(dev_name, dev_name)
        is_primary = bool(mi.dwFlags & MONITORINFOF_PRIMARY)
        collected.append(MonitorInfo(
            index=len(collected),
            device_name=dev_name,
            friendly_name=friendly or dev_name,
            x=int(rc.left),
            y=int(rc.top),
            width=w,
            height=h,
            is_primary=is_primary,
            is_virtual=is_virtual_adapter_name(friendly),
        ))
        return True

    user32.EnumDisplayMonitors(None, None, MONITORENUMPROC(_cb), 0)
    collected.sort(key=lambda m: (0 if m.is_primary else 1, m.x, m.y))
    for idx, m in enumerate(collected):
        m.index = idx
    return collected


def _find_local_vdd_installer():
    """检查程序目录或打包目录的 vdd/ 子目录下是否随附虚拟显示器驱动安装文件。"""
    exts = ('.exe', '.msi', '.bat', '.cmd', '.ps1', '.inf')
    for base in (tv_connector.app_dir(), tv_connector.bundle_dir()):
        vdd_dir = os.path.join(base, 'vdd')
        if not os.path.isdir(vdd_dir):
            continue
        entries = sorted(os.listdir(vdd_dir))
        for ext in exts:
            for name in entries:
                if name.lower().endswith(ext):
                    path = os.path.join(vdd_dir, name)
                    if os.path.isfile(path):
                        return os.path.abspath(path)
    return ''


def _read_installed_vdd_from_registry():
    """只读扫描 Windows 显示适配器注册表，识别已安装但可能暂未启用的 VDD 驱动。"""
    if os.name != 'nt' or winreg is None:
        return ''
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _DISPLAY_CLASS_KEY) as root:
            idx = 0
            while True:
                try:
                    sub = winreg.EnumKey(root, idx)
                except OSError:
                    break
                idx += 1
                if not sub.isdigit():
                    continue
                try:
                    with winreg.OpenKey(root, sub) as sk:
                        desc, _ = winreg.QueryValueEx(sk, 'DriverDesc')
                        provider = ''
                        try:
                            provider, _ = winreg.QueryValueEx(sk, 'ProviderName')
                        except OSError:
                            pass
                        combined = f'{desc} {provider}'.strip()
                        if is_virtual_adapter_name(combined):
                            return str(desc or provider).strip()
                except OSError:
                    continue
    except OSError:
        pass
    return ''


def detect_vdd_status(monitors=None):
    """检测虚拟显示器驱动是否已安装及是否已作为扩展屏幕激活。"""
    mons = list_monitors() if monitors is None else list(monitors)
    active_virtual = next((m for m in mons if m.is_virtual), None)
    reg_driver = _read_installed_vdd_from_registry()
    local_installer = _find_local_vdd_installer()

    installed = bool(active_virtual or reg_driver)
    driver_name = (active_virtual.friendly_name if active_virtual else reg_driver)
    if active_virtual:
        hint = f'虚拟扩展屏已激活：{driver_name}（{active_virtual.width}x{active_virtual.height}）'
    elif reg_driver:
        hint = f'已安装虚拟显示器驱动：{reg_driver}（开启扩展屏时将自动启用）'
    elif local_installer:
        hint = f'检测到本地驱动安装包：{os.path.basename(local_installer)}，点击即可按 UAC 提示完成安装。'
    else:
        hint = ('未安装虚拟显示器驱动（VDD）。扩展屏需要 Windows 拥有第二块逻辑屏幕，'
                '推荐安装开源 Virtual Display Driver（安装后无需 HDMI 欺骗器）。')

    return VddStatus(
        installed=installed,
        active=bool(active_virtual),
        driver_name=driver_name,
        local_installer=local_installer,
        download_url=VDD_RELEASE_URL,
        hint=hint,
    )


def install_vdd_guided(inf_or_exe=None, open_browser_fallback=True):
    """用户明确确认后，触发本地 VDD 安装（经 Windows UAC）或打开官方下载页。"""
    target = inf_or_exe or _find_local_vdd_installer()
    if target and os.path.isfile(target):
        if os.name != 'nt':
            return False, '当前非 Windows 系统，无法安装 Windows 虚拟显示器驱动。'
        shell32 = ctypes.windll.shell32
        low = target.lower()
        if low.endswith('.inf'):
            rc = shell32.ShellExecuteW(None, 'runas', 'pnputil.exe', f'/add-driver "{target}" /install', None, 1)
        elif low.endswith('.ps1'):
            rc = shell32.ShellExecuteW(
                None, 'runas', 'powershell.exe', f'-ExecutionPolicy Bypass -File "{target}"', None, 1
            )
        else:
            rc = shell32.ShellExecuteW(None, 'runas', target, '', os.path.dirname(target), 1)
        if int(rc) > 32:
            return True, '已在 Windows 授权弹窗中启动虚拟显示器驱动安装，完成后请重试扩展屏。'
        return False, f'未能拉起安装程序（返回码 {rc}），请以管理员身份运行：{target}'

    if open_browser_fallback:
        try:
            webbrowser.open(VDD_RELEASE_URL)
            return True, f'已打开 Virtual Display Driver 官方下载页：{VDD_RELEASE_URL}'
        except Exception as e:
            return False, f'请手动下载并安装 Virtual Display Driver：{VDD_RELEASE_URL}（{e}）'
    return False, f'未找到本地 VDD 安装包，请前往下载：{VDD_RELEASE_URL}'


def _apply_windows_topology(flag, switch_arg):
    """切换 Windows 显示器拓扑（内部优先 SetDisplayConfig，失败兜底 DisplaySwitch.exe）。"""
    if os.name != 'nt':
        return False
    try:
        rc = ctypes.windll.user32.SetDisplayConfig(0, None, 0, None, SDC_APPLY | flag)
        if rc == 0:
            return True
    except Exception:
        pass
    try:
        r = subprocess.run(
            ['DisplaySwitch.exe', switch_arg],
            capture_output=True, timeout=6, creationflags=tv_connector.NO_WINDOW,
        )
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


class DisplayTopologyController:
    """负责复制屏 / 扩展屏切换及停止时幂等恢复，避免留下幽灵扩展屏。"""

    def __init__(self, monitor_lister=None, vdd_detector=None, topology_applier=None):
        self._list_monitors = monitor_lister or list_monitors
        self._detect_vdd = vdd_detector or detect_vdd_status
        self._apply_topology = topology_applier or _apply_windows_topology
        self._baseline_monitors = []
        self._switched_to_extend = False
        self._restored = False
        self._atexit_registered = False

    def snapshot(self):
        self._baseline_monitors = self._list_monitors()
        return list(self._baseline_monitors)

    def _register_atexit(self):
        if not self._atexit_registered:
            atexit.register(self.restore)
            self._atexit_registered = True

    def prepare_for_mode(self, mode, monitor_index=None):
        """按模式准备要采集的目标显示器：duplicate 直接选主屏，extend 自动切换/选择扩展屏。"""
        norm = (mode or 'duplicate').strip().lower()
        mons = self.snapshot()
        if not mons:
            # 无活跃显示器信息（如 Linux CI/无头环境）给出标准 1080p 占位对象便于测试与降级
            return MonitorInfo(0, 'DISPLAY1', '主显示器', 0, 0, 1920, 1080, True, False)

        if norm == 'duplicate':
            if monitor_index is not None and 0 <= monitor_index < len(mons):
                return mons[monitor_index]
            return next((m for m in mons if m.is_primary), mons[0])

        if norm == 'extend':
            if len(mons) >= 2:
                if monitor_index is not None and 0 <= monitor_index < len(mons):
                    return mons[monitor_index]
                virt = next((m for m in mons if m.is_virtual and not m.is_primary), None)
                if virt is not None:
                    return virt
                sec = next((m for m in mons if not m.is_primary), None)
                return sec or mons[1]

            vdd = self._detect_vdd(mons)
            if vdd.installed:
                ok = self._apply_topology(SDC_TOPOLOGY_EXTEND, '/extend')
                if ok:
                    self._switched_to_extend = True
                    self._restored = False
                    self._register_atexit()
                    deadline = time.monotonic() + 4.0
                    while time.monotonic() < deadline:
                        updated = self._list_monitors()
                        if len(updated) >= 2:
                            virt = next((m for m in updated if m.is_virtual and not m.is_primary), None)
                            if virt is not None:
                                return virt
                            sec = next((m for m in updated if not m.is_primary), None)
                            return sec or updated[1]
                        time.sleep(0.25)
                raise VddRequiredError(
                    '检测到虚拟显示器驱动已安装，但未能激活第二块扩展屏。请打开系统显示设置确认虚拟显示器已启用。',
                    status=vdd,
                )

            raise VddRequiredError(vdd.hint, status=vdd)

        raise ValueError(f'未知投屏模式：{mode}')

    def restore(self):
        """若本次会话把单屏切换为了扩展屏，幂等切回仅主屏，防止窗口停留在虚拟屏上。"""
        if self._restored or not self._switched_to_extend:
            return False
        self._restored = True
        self._switched_to_extend = False
        return bool(self._apply_topology(SDC_TOPOLOGY_INTERNAL, '/internal'))
