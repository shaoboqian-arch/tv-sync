#!/usr/bin/env python3
"""电脑画面与系统声音采集推流模块（TVSC v1 协议 + FFmpeg H.264 + Win32 COM WASAPI Loopback）。

协议帧格式（大端序）：
- 流头（16 字节）：'TVSC'(4B) + ver=1(1B) + flags(1B) + width(u16) + height(u16) + audio_rate(u32) + audio_ch(1B) + reserved(1B)
- 单帧（13 字节头 + payload）：ftype(1B) + pts_us(u64) + len(u32) + payload
"""
from array import array
import ctypes
from ctypes import wintypes
import os
import socket
import struct
import subprocess
import sys
import threading
import time

import tv_connector
from tvsync_display import DisplayTopologyController, MonitorInfo

TVSC_MAGIC = b'TVSC'
TVSC_VERSION = 1
FLAG_VIDEO = 1
FLAG_AUDIO = 2
FLAG_HEVC = 4

FRAME_VIDEO = 1
FRAME_AUDIO = 2
FRAME_PING = 3
FRAME_RESET = 4
FRAME_STOP = 5

DEFAULT_CAST_PORT = 19890
AUDIO_TARGET_RATE = 48000
AUDIO_TARGET_CHANNELS = 2
AUDIO_CHUNK_BYTES = AUDIO_TARGET_RATE * AUDIO_TARGET_CHANNELS * 2 // 50  # 20ms = 3840 字节

CAST_PRESETS = {
    'smooth': {
        'label': '流畅 (720p30)',
        'max_w': 1280, 'max_h': 720, 'fps': 30,
        'bit_rate': '4M', 'buf_size': '4M',
        'codec': 'h264', 'profile': 'baseline', 'level': '4.1',
        'performance': False,
    },
    'sharp': {
        'label': '高清 (1080p30)',
        'max_w': 1920, 'max_h': 1080, 'fps': 30,
        'bit_rate': '8M', 'buf_size': '8M',
        'codec': 'h264', 'profile': 'high', 'level': '4.1',
        'performance': False,
    },
    'fast': {
        'label': '极速 (720p60)',
        'max_w': 1280, 'max_h': 720, 'fps': 60,
        'bit_rate': '6M', 'buf_size': '6M',
        'codec': 'h264', 'profile': 'high', 'level': '4.2',
        'performance': False,
    },
    'perf': {
        'label': '性能 (1080p60)',
        'max_w': 1920, 'max_h': 1080, 'fps': 60,
        'bit_rate': '20M', 'buf_size': '5M',
        'codec': 'h264', 'profile': 'high', 'level': '4.2',
        'performance': True,
    },
    'ultra': {
        'label': '极限 (4K60 HEVC)',
        'max_w': 3840, 'max_h': 2160, 'fps': 60,
        'bit_rate': '32M', 'buf_size': '8M',
        'codec': 'hevc', 'profile': 'main', 'level': '5.1',
        'performance': True,
    },
}

_ENCODER_PROBE_CACHE = {}
_DDAGRAB_PROBE_CACHE = {}
_PROBE_LOCK = threading.Lock()

_HW_ENCODER_CANDIDATES = {
    'h264': ('h264_nvenc', 'h264_qsv', 'h264_amf'),
    'hevc': ('hevc_nvenc', 'hevc_qsv', 'hevc_amf'),
}
_ENCODER_LABELS = {
    'h264_nvenc': 'NVENC H.264',
    'h264_qsv': 'QSV H.264',
    'h264_amf': 'AMF H.264',
    'libx264': 'CPU H.264',
    'hevc_nvenc': 'NVENC HEVC',
    'hevc_qsv': 'QSV HEVC',
    'hevc_amf': 'AMF HEVC',
}


def is_performance_preset(preset):
    """判断给定投屏画质档位是否属于性能拉满模式。"""
    return bool(CAST_PRESETS.get(preset, {}).get('performance'))

_STREAM_HDR_STRUCT = struct.Struct('>4sBBHHIBB')
_FRAME_HDR_STRUCT = struct.Struct('>BQI')


# ── TVSC v1 协议封包与解包 ──────────────────────────────────────────────

def pack_stream_header(width, height, flags=FLAG_VIDEO | FLAG_AUDIO,
                       audio_rate=AUDIO_TARGET_RATE, audio_channels=AUDIO_TARGET_CHANNELS):
    return _STREAM_HDR_STRUCT.pack(
        TVSC_MAGIC,
        TVSC_VERSION,
        int(flags) & 0xFF,
        max(16, int(width)),
        max(16, int(height)),
        max(8000, int(audio_rate)),
        1 if int(audio_channels) == 1 else 2,
        0,
    )


def unpack_stream_header(buf):
    if len(buf) < _STREAM_HDR_STRUCT.size:
        raise ValueError('TVSC 流头长度不足 16 字节')
    magic, ver, flags, width, height, rate, ch, _res = _STREAM_HDR_STRUCT.unpack(buf[:_STREAM_HDR_STRUCT.size])
    if magic != TVSC_MAGIC:
        raise ValueError(f'无效流魔数：{magic!r}')
    if ver != TVSC_VERSION:
        raise ValueError(f'不支持的协议版本：{ver}')
    return {
        'version': ver,
        'flags': flags,
        'width': width,
        'height': height,
        'audio_rate': rate,
        'audio_channels': ch,
    }


def pack_frame(ftype, pts_us, payload=b''):
    data = payload or b''
    return _FRAME_HDR_STRUCT.pack(int(ftype) & 0xFF, max(0, int(pts_us)), len(data)) + data


def unpack_frame_header(buf):
    if len(buf) < _FRAME_HDR_STRUCT.size:
        raise ValueError('TVSC 帧头长度不足 13 字节')
    ftype, pts_us, length = _FRAME_HDR_STRUCT.unpack(buf[:_FRAME_HDR_STRUCT.size])
    return {'ftype': ftype, 'pts_us': pts_us, 'length': length}


# ── H.264 / HEVC Annex-B 分包与关键帧参数集保活 ────────────────────────

_HEVC_IRAP_TYPES = frozenset(range(16, 22))


class H264AnnexBSplitter:
    """将 FFmpeg 输出的原始 H.264 / HEVC Annex-B 字节流切分为自包含 Access Unit。

    - 同时识别 3 字节 (00 00 01) 与 4 字节 (00 00 00 01) 起始码，统一输出 4 字节起始码。
    - 按 AUD / first_mb_in_slice / first_slice_segment_in_pic_flag 聚合完整一帧，防止多切片拆包。
    - 缓存最近参数集（H.264 SPS+PPS；HEVC VPS+SPS+PPS），遇到关键帧时自动前置，保证硬解零花屏。
    """

    def __init__(self, codec='h264'):
        self.codec = 'hevc' if str(codec or 'h264').strip().lower() in ('hevc', 'h265') else 'h264'
        self._buf = bytearray()
        self.last_vps = b''
        self.last_sps = b''
        self.last_pps = b''
        self._pending_prefix = []
        self._cur_au = []
        self._cur_vcl_type = None

    @staticmethod
    def _find_start_code(buf, pos=0):
        """从 pos 开始找下一个 Annex-B 起始码，返回 (start_idx, sc_len) 或 (-1, 0)。"""
        n = len(buf)
        i = pos
        while i + 2 < n:
            idx = buf.find(b'\x00\x00', i)
            if idx < 0 or idx + 2 >= n:
                return -1, 0
            if buf[idx + 2] == 1:
                if idx > 0 and buf[idx - 1] == 0:
                    return idx - 1, 4
                return idx, 3
            if idx + 3 < n and buf[idx + 2] == 0 and buf[idx + 3] == 1:
                return idx, 4
            i = idx + 1
        return -1, 0

    def _emit_current_au(self, out):
        """将当前已聚合的 Access Unit 整帧发出（防止多 Slice 被拆包）。"""
        if self._cur_au:
            out.append(b''.join(self._cur_au))
            self._cur_au.clear()
            self._cur_vcl_type = None

    def _handle_nalu(self, body, out):
        if not body:
            return
        if self.codec == 'hevc':
            self._handle_hevc_nalu(body, out)
            return
        nal_type = body[0] & 0x1F
        framed = b'\x00\x00\x00\x01' + body
        if nal_type in (6, 7, 8, 9):
            self._emit_current_au(out)
            if nal_type == 7:
                self.last_sps = framed
            elif nal_type == 8:
                self.last_pps = framed
            elif nal_type == 6:
                self._pending_prefix.append(framed)
            return

        if nal_type in (1, 5):
            # H.264 §7.4.1.2.4: slice_header 首字段 first_mb_in_slice == 0 (ue(0)=1 -> body[1] 最高位为 1) 表示新帧起点；
            # 若 VCL 类型切换 (IDR<->P) 同样视为新帧起点，兼容合成测试流。
            starts_new_pic = self._cur_vcl_type is not None and (
                nal_type != self._cur_vcl_type or (len(body) > 1 and (body[1] & 0x80) != 0)
            )
            if starts_new_pic:
                self._emit_current_au(out)

            if not self._cur_au:
                if nal_type == 5:
                    if self.last_sps:
                        self._cur_au.append(self.last_sps)
                    if self.last_pps:
                        self._cur_au.append(self.last_pps)
                if self._pending_prefix:
                    self._cur_au.extend(self._pending_prefix)
                    self._pending_prefix.clear()
                self._cur_vcl_type = nal_type

            self._cur_au.append(framed)
            return

        if self._cur_au:
            self._cur_au.append(framed)
        elif self._pending_prefix:
            parts = list(self._pending_prefix)
            self._pending_prefix.clear()
            parts.append(framed)
            out.append(b''.join(parts))
        else:
            out.append(framed)

    def _handle_hevc_nalu(self, body, out):
        nal_type = (body[0] >> 1) & 0x3F
        framed = b'\x00\x00\x00\x01' + body
        if nal_type in (32, 33, 34, 35, 39):
            self._emit_current_au(out)
            if nal_type == 32:
                self.last_vps = framed
            elif nal_type == 33:
                self.last_sps = framed
            elif nal_type == 34:
                self.last_pps = framed
            elif nal_type == 39:
                self._pending_prefix.append(framed)
            return

        if 0 <= nal_type <= 31:
            is_irap = nal_type in _HEVC_IRAP_TYPES
            prev_irap = self._cur_vcl_type in _HEVC_IRAP_TYPES if self._cur_vcl_type is not None else None
            # H.265 §7.3.6.1: NAL 头占 2 字节，body[2] 最高位即 first_slice_segment_in_pic_flag
            first_slice = len(body) > 2 and (body[2] & 0x80) != 0
            starts_new_pic = self._cur_vcl_type is not None and (
                is_irap != prev_irap or first_slice
            )
            if starts_new_pic:
                self._emit_current_au(out)

            if not self._cur_au:
                if is_irap:
                    if self.last_vps:
                        self._cur_au.append(self.last_vps)
                    if self.last_sps:
                        self._cur_au.append(self.last_sps)
                    if self.last_pps:
                        self._cur_au.append(self.last_pps)
                if self._pending_prefix:
                    self._cur_au.extend(self._pending_prefix)
                    self._pending_prefix.clear()
                self._cur_vcl_type = nal_type

            self._cur_au.append(framed)
            return

        if self._cur_au:
            self._cur_au.append(framed)
        elif self._pending_prefix:
            parts = list(self._pending_prefix)
            self._pending_prefix.clear()
            parts.append(framed)
            out.append(b''.join(parts))
        else:
            out.append(framed)

    def feed(self, chunk):
        if not chunk:
            return []
        self._buf.extend(chunk)
        out = []
        first_idx, first_len = self._find_start_code(self._buf, 0)
        if first_idx < 0:
            # 保留最后 3 个字节避免跨 chunk 起始码被截断
            if len(self._buf) > 4:
                del self._buf[:-4]
            return out
        if first_idx > 0:
            del self._buf[:first_idx]
            first_idx = 0

        cur_payload_start = first_len
        while True:
            next_idx, next_len = self._find_start_code(self._buf, cur_payload_start)
            if next_idx < 0:
                break
            body = bytes(self._buf[cur_payload_start:next_idx])
            self._handle_nalu(body, out)
            del self._buf[:next_idx]
            cur_payload_start = next_len
        return out

    def flush(self):
        out = []
        idx, sc_len = self._find_start_code(self._buf, 0)
        if idx == 0 and len(self._buf) > sc_len:
            self._handle_nalu(bytes(self._buf[sc_len:]), out)
        self._buf.clear()
        self._emit_current_au(out)
        if self._pending_prefix:
            out.append(b''.join(self._pending_prefix))
            self._pending_prefix.clear()
        return out


AnnexBSplitter = H264AnnexBSplitter


# ── 分辨率、硬件编码探测与 FFmpeg 采集命令构建 ───────────────────────────

def probe_encoder(ffmpeg_path, encoder, timeout=4.0):
    """实测本机 FFmpeg 是否真正具备并可执行指定硬件/软件编码器（带进程内缓存）。"""
    if not ffmpeg_path or not os.path.isfile(ffmpeg_path):
        return encoder == 'libx264'
    key = (ffmpeg_path, encoder)
    with _PROBE_LOCK:
        if key in _ENCODER_PROBE_CACHE:
            return _ENCODER_PROBE_CACHE[key]
    cmd = [
        ffmpeg_path, '-hide_banner', '-loglevel', 'error',
        '-f', 'lavfi', '-i', 'color=c=black:s=256x256:r=30:d=0.05',
        '-pix_fmt', 'yuv420p',
        '-c:v', encoder,
        '-f', 'null', '-',
    ]
    try:
        r = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            creationflags=tv_connector.NO_WINDOW,
        )
        ok = (r.returncode == 0)
    except (OSError, subprocess.TimeoutExpired):
        ok = False
    with _PROBE_LOCK:
        _ENCODER_PROBE_CACHE[key] = ok
    return ok


def probe_best_encoder(ffmpeg_path, codec='h264', probe_fn=None):
    """按 NVENC -> QSV -> AMF 顺序选出可用硬件编码器；HEVC 无硬编时自动回落 H.264。"""
    probe = probe_fn or (lambda enc: probe_encoder(ffmpeg_path, enc))
    target = 'hevc' if str(codec or 'h264').strip().lower() in ('hevc', 'h265') else 'h264'
    if target == 'hevc':
        for cand in _HW_ENCODER_CANDIDATES['hevc']:
            if probe(cand):
                return cand, 'hevc'
    for cand in _HW_ENCODER_CANDIDATES['h264']:
        if probe(cand):
            return cand, 'h264'
    return 'libx264', 'h264'


def probe_ddagrab(ffmpeg_path, fps=60, output_idx=0, timeout=3.0):
    """实测当前桌面会话是否允许 DXGI ddagrab 零拷贝抓屏（锁定/远程桌面会失败回退 GDI）。"""
    if not ffmpeg_path or not os.path.isfile(ffmpeg_path):
        return False
    key = (ffmpeg_path, int(output_idx))
    with _PROBE_LOCK:
        if key in _DDAGRAB_PROBE_CACHE:
            return _DDAGRAB_PROBE_CACHE[key]
    cmd = [
        ffmpeg_path, '-hide_banner', '-loglevel', 'error',
        '-filter_complex', f'ddagrab=output_idx={int(output_idx)}:framerate={int(fps)}:draw_mouse=1:dup_frames=1,hwdownload,format=bgra',
        '-frames:v', '1',
        '-f', 'null', '-',
    ]
    try:
        r = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            creationflags=tv_connector.NO_WINDOW,
        )
        ok = (r.returncode == 0)
    except (OSError, subprocess.TimeoutExpired):
        ok = False
    with _PROBE_LOCK:
        _DDAGRAB_PROBE_CACHE[key] = ok
    return ok


def resolve_cast_pipeline(ffmpeg_path, monitor, preset='smooth', probe_enc_fn=None, probe_dda_fn=None):
    """根据画质预设、屏幕与本机硬件能力，解析最优采集通道与编码器。"""
    cfg = CAST_PRESETS.get(preset, CAST_PRESETS['smooth'])
    want_codec = cfg.get('codec', 'h264')
    perf_mode = bool(cfg.get('performance'))
    encoder, actual_codec = probe_best_encoder(ffmpeg_path, codec=want_codec, probe_fn=probe_enc_fn)

    use_dda = False
    if perf_mode and getattr(monitor, 'is_primary', False):
        if probe_dda_fn is not None:
            use_dda = bool(probe_dda_fn())
        else:
            use_dda = probe_ddagrab(ffmpeg_path, fps=int(cfg['fps']), output_idx=0)
    capture = 'ddagrab' if use_dda else 'gdigrab'
    return {
        'capture': capture,
        'encoder': encoder,
        'codec': actual_codec,
        'encoder_label': _ENCODER_LABELS.get(encoder, encoder),
        'capture_label': 'DXGI' if capture == 'ddagrab' else 'GDI',
    }


def compute_cast_size(src_w, src_h, max_w=1280, max_h=720):
    """按目标上限等比缩放并保证宽高均为 >= 16 的偶数。"""
    sw = max(16, int(src_w or 1920))
    sh = max(16, int(src_h or 1080))
    mw = max(16, int(max_w or 1280))
    mh = max(16, int(max_h or 720))
    scale = min(1.0, mw / sw, mh / sh)
    w = max(16, int(sw * scale) & ~1)
    h = max(16, int(sh * scale) & ~1)
    return w, h


def build_video_ffmpeg_cmd(ffmpeg_path, monitor, preset='smooth', capture='gdigrab', encoder='libx264'):
    """构建 FFmpeg 低延迟桌面视频采集 + H.264 / HEVC 裸流命令（单切片 + BT.709）。"""
    cfg = CAST_PRESETS.get(preset, CAST_PRESETS['smooth'])
    fps = int(cfg['fps'])
    bit_rate = cfg['bit_rate']
    buf_size = cfg.get('buf_size', bit_rate)
    out_w, out_h = compute_cast_size(monitor.width, monitor.height, cfg['max_w'], cfg['max_h'])
    is_hevc = encoder.startswith('hevc_') or encoder == 'libx265'
    h264_profile = cfg.get('profile', 'high') if not is_hevc else 'main'
    h264_level = cfg.get('level', '4.1')

    cmd = [
        ffmpeg_path,
        '-hide_banner',
        '-loglevel', 'error',
        '-fflags', 'nobuffer',
        '-flags', 'low_delay',
    ]
    scale_chain = f'scale={out_w}:{out_h}:out_color_matrix=bt709:out_range=tv,format=yuv420p'
    if capture == 'ddagrab':
        cmd.extend([
            '-filter_complex',
            f'ddagrab=output_idx=0:framerate={fps}:draw_mouse=1:dup_frames=1,hwdownload,format=bgra,{scale_chain}',
        ])
    elif capture == 'gdigrab':
        cmd.extend([
            '-f', 'gdigrab',
            '-framerate', str(fps),
            '-draw_mouse', '1',
            '-offset_x', str(int(monitor.x)),
            '-offset_y', str(int(monitor.y)),
            '-video_size', f'{int(monitor.width)}x{int(monitor.height)}',
            '-i', 'desktop',
            '-vf', scale_chain,
        ])
    else:
        cmd.extend(['-f', capture, '-framerate', str(fps), '-i', 'desktop', '-vf', scale_chain])

    cmd.extend(['-c:v', encoder])
    if encoder in ('h264_nvenc', 'hevc_nvenc'):
        cmd.extend(['-preset', 'p2', '-tune', 'ull', '-zerolatency', '1', '-rc', 'cbr', '-forced-idr', '1', '-aud', '1'])
        if is_hevc:
            cmd.extend(['-profile:v', 'main'])
        else:
            cmd.extend(['-profile:v', h264_profile, '-level', h264_level])
    elif encoder in ('h264_qsv', 'hevc_qsv'):
        cmd.extend(['-preset', 'veryfast', '-look_ahead', '0', '-forced_idr', '1', '-aud', '1'])
        if is_hevc:
            cmd.extend(['-profile:v', 'main'])
        else:
            cmd.extend(['-profile:v', h264_profile, '-level', h264_level])
    elif encoder in ('h264_amf', 'hevc_amf'):
        # AMD AMF 在 ultralowlatency 用法下不按 -g 周期出关键帧（实测整段只剩开头一个 IDR），
        # 电视端丢帧后会一直等下一个关键帧而定格，所以显式强制每秒一个，间隔与下面的 -g（fps 帧）一致
        cmd.extend([
            '-usage', 'ultralowlatency', '-quality', 'speed', '-forced_idr', '1', '-aud', '1',
            '-force_key_frames', 'expr:gte(t,n_forced*1)',
        ])
        if is_hevc:
            cmd.extend(['-profile:v', 'main'])
        else:
            amf_prof = 'constrained_baseline' if h264_profile == 'baseline' else h264_profile
            cmd.extend(['-profile:v', amf_prof, '-level', h264_level])
    else:
        cmd.extend([
            '-preset', 'ultrafast',
            '-tune', 'zerolatency',
            '-profile:v', h264_profile if not is_hevc else 'main',
            '-threads', '1',
            '-x264-params', 'sliced-threads=0:slices=1:repeat-headers=1:annexb=1:aud=1:scenecut=0',
        ])
        if not is_hevc:
            cmd.extend(['-level', h264_level])

    cmd.extend([
        '-pix_fmt', 'yuv420p',
        '-color_range', 'tv',
        '-colorspace', 'bt709',
        '-color_primaries', 'bt709',
        '-color_trc', 'bt709',
        '-bf', '0',
        '-g', str(fps),
        '-keyint_min', str(fps),
        '-b:v', bit_rate,
        '-maxrate', bit_rate,
        '-bufsize', buf_size,
        '-f', 'hevc' if is_hevc else 'h264',
        'pipe:1',
    ])
    return cmd, out_w, out_h, fps


# ── 音频格式转换 + 纯 Win32 COM WASAPI Loopback 系统声音采集 ───────────

def convert_audio_to_s16le_stereo_48k(raw, src_rate, src_channels, is_float=True, bits_per_sample=32):
    """将 WASAPI 返回的原始音频块转换为 48kHz 立体声 S16LE（纯标准库，支持单测）。"""
    if not raw:
        return b''
    ch = max(1, int(src_channels))
    rate = max(8000, int(src_rate))

    if is_float and bits_per_sample == 32:
        arr = array('f')
        arr.frombytes(raw[:len(raw) - (len(raw) % 4)])
        if sys.byteorder != 'little':
            arr.byteswap()
        total_frames = len(arr) // ch
        if total_frames <= 0:
            return b''
        left = []
        right = []
        for i in range(total_frames):
            base = i * ch
            if ch == 1:
                v = max(-1.0, min(1.0, arr[base]))
                left.append(v)
                right.append(v)
            else:
                left.append(max(-1.0, min(1.0, arr[base])))
                right.append(max(-1.0, min(1.0, arr[base + 1])))
        scale = 32767.0
        pcm_l = [int(round(x * scale)) for x in left]
        pcm_r = [int(round(x * scale)) for x in right]
    elif bits_per_sample == 16:
        arr = array('h')
        arr.frombytes(raw[:len(raw) - (len(raw) % 2)])
        if sys.byteorder != 'little':
            arr.byteswap()
        total_frames = len(arr) // ch
        if total_frames <= 0:
            return b''
        if ch == 1:
            pcm_l = list(arr[:total_frames])
            pcm_r = list(pcm_l)
        else:
            pcm_l = [arr[i * ch] for i in range(total_frames)]
            pcm_r = [arr[i * ch + 1] for i in range(total_frames)]
    else:
        return b''

    if rate != AUDIO_TARGET_RATE and total_frames > 0:
        out_frames = max(1, int(round(total_frames * AUDIO_TARGET_RATE / rate)))
        res_l = []
        res_r = []
        ratio = total_frames / out_frames
        for j in range(out_frames):
            pos = j * ratio
            i0 = min(total_frames - 1, int(pos))
            i1 = min(total_frames - 1, i0 + 1)
            frac = pos - i0
            res_l.append(int(round(pcm_l[i0] + (pcm_l[i1] - pcm_l[i0]) * frac)))
            res_r.append(int(round(pcm_r[i0] + (pcm_r[i1] - pcm_r[i0]) * frac)))
        pcm_l, pcm_r = res_l, res_r

    out = array('h')
    for l_val, r_val in zip(pcm_l, pcm_r):
        out.append(max(-32768, min(32767, l_val)))
        out.append(max(-32768, min(32767, r_val)))
    if sys.byteorder != 'little':
        out.byteswap()
    return out.tobytes()


class _GUID(ctypes.Structure):
    _fields_ = [
        ('Data1', wintypes.DWORD),
        ('Data2', wintypes.WORD),
        ('Data3', wintypes.WORD),
        ('Data4', ctypes.c_ubyte * 8),
    ]


def _guid(s):
    parts = s.strip('{}').split('-')
    d1 = int(parts[0], 16)
    d2 = int(parts[1], 16)
    d3 = int(parts[2], 16)
    tail = bytes.fromhex(parts[3] + parts[4])
    return _GUID(d1, d2, d3, (ctypes.c_ubyte * 8)(*tail))


class _WAVEFORMATEX(ctypes.Structure):
    _fields_ = [
        ('wFormatTag', wintypes.WORD),
        ('nChannels', wintypes.WORD),
        ('nSamplesPerSec', wintypes.DWORD),
        ('nAvgBytesPerSec', wintypes.DWORD),
        ('nBlockAlign', wintypes.WORD),
        ('wBitsPerSample', wintypes.WORD),
        ('cbSize', wintypes.WORD),
    ]


def _com_method(ptr, index, restype, *argtypes):
    vtable = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    fn_type = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return fn_type(vtable[index])


class WasapiLoopbackCapture:
    """使用 Windows WASAPI Loopback 捕获系统默认播放设备声音（不会将电脑静音）。"""

    CLSID_MMDeviceEnumerator = '{BCDE0395-E52F-467C-8E3D-C4579291692E}'
    IID_IMMDeviceEnumerator = '{A95664D2-9614-4F35-A746-DE8DB63617E6}'
    IID_IAudioClient = '{1CB9AD4C-DBFA-4C32-B178-C2F568A703B2}'
    IID_IAudioCaptureClient = '{C8ADBD64-E71E-48A0-A4DE-185C395CD317}'
    AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
    AUDCLNT_BUFFERFLAGS_SILENT = 0x00000002

    def __init__(self, on_pcm, stop_event, on_warn=None):
        self.on_pcm = on_pcm
        self.stop_event = stop_event
        self.on_warn = on_warn

    def run(self):
        if os.name != 'nt':
            if self.on_warn:
                self.on_warn('当前非 Windows 环境，已切换为仅画面投屏。')
            return

        ole32 = ctypes.windll.ole32
        coinit_hr = ole32.CoInitializeEx(None, 0)  # COINIT_MULTITHREADED
        should_uninit = coinit_hr in (0, 1)

        enum_ptr = ctypes.c_void_p()
        dev_ptr = ctypes.c_void_p()
        client_ptr = ctypes.c_void_p()
        cap_ptr = ctypes.c_void_p()
        fmt_ptr = ctypes.c_void_p()

        try:
            clsid_enum = _guid(self.CLSID_MMDeviceEnumerator)
            iid_enum = _guid(self.IID_IMMDeviceEnumerator)
            hr = ole32.CoCreateInstance(
                ctypes.byref(clsid_enum), None, 23, ctypes.byref(iid_enum), ctypes.byref(enum_ptr)
            )
            if hr < 0 or not enum_ptr.value:
                raise OSError(f'CoCreateInstance 失败 (hr={hr:#x})')

            get_default = _com_method(
                enum_ptr.value, 4, ctypes.c_long, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)
            )
            hr = get_default(enum_ptr.value, 0, 0, ctypes.byref(dev_ptr))
            if hr < 0 or not dev_ptr.value:
                raise OSError(f'未找到默认声音播放设备 (hr={hr:#x})')

            iid_client = _guid(self.IID_IAudioClient)
            activate = _com_method(
                dev_ptr.value, 3, ctypes.c_long, ctypes.POINTER(_GUID), wintypes.DWORD,
                ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)
            )
            hr = activate(dev_ptr.value, ctypes.byref(iid_client), 23, None, ctypes.byref(client_ptr))
            if hr < 0 or not client_ptr.value:
                raise OSError(f'激活 IAudioClient 失败 (hr={hr:#x})')

            get_mix = _com_method(client_ptr.value, 8, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))
            hr = get_mix(client_ptr.value, ctypes.byref(fmt_ptr))
            if hr < 0 or not fmt_ptr.value:
                raise OSError(f'获取系统混音格式失败 (hr={hr:#x})')

            wf = ctypes.cast(fmt_ptr.value, ctypes.POINTER(_WAVEFORMATEX)).contents
            src_ch = int(wf.nChannels)
            src_rate = int(wf.nSamplesPerSec)
            src_bits = int(wf.wBitsPerSample)
            src_align = int(wf.nBlockAlign)
            is_float = (wf.wFormatTag == 3)
            if wf.wFormatTag == 0xFFFE and wf.cbSize >= 22:
                raw_ext = ctypes.string_at(fmt_ptr.value, ctypes.sizeof(_WAVEFORMATEX) + 22)
                sub_d1 = struct.unpack_from('<I', raw_ext, ctypes.sizeof(_WAVEFORMATEX) + 6)[0]
                is_float = (sub_d1 == 3)

            initialize = _com_method(
                client_ptr.value, 3, ctypes.c_long,
                ctypes.c_int, wintypes.DWORD, ctypes.c_longlong, ctypes.c_longlong,
                ctypes.c_void_p, ctypes.c_void_p
            )
            hr = initialize(
                client_ptr.value, 0, self.AUDCLNT_STREAMFLAGS_LOOPBACK, 1000000, 0, fmt_ptr.value, None
            )
            if hr < 0:
                raise OSError(f'WASAPI Loopback 初始化失败 (hr={hr:#x})')

            iid_cap = _guid(self.IID_IAudioCaptureClient)
            get_service = _com_method(
                client_ptr.value, 14, ctypes.c_long, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)
            )
            hr = get_service(client_ptr.value, ctypes.byref(iid_cap), ctypes.byref(cap_ptr))
            if hr < 0 or not cap_ptr.value:
                raise OSError(f'获取 IAudioCaptureClient 失败 (hr={hr:#x})')

            start_fn = _com_method(client_ptr.value, 10, ctypes.c_long)
            stop_fn = _com_method(client_ptr.value, 11, ctypes.c_long)
            next_pkt_fn = _com_method(cap_ptr.value, 5, ctypes.c_long, ctypes.POINTER(wintypes.UINT))
            get_buf_fn = _com_method(
                cap_ptr.value, 3, ctypes.c_long,
                ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.UINT),
                ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(ctypes.c_uint64), ctypes.POINTER(ctypes.c_uint64)
            )
            rel_buf_fn = _com_method(cap_ptr.value, 4, ctypes.c_long, wintypes.UINT)

            hr = start_fn(client_ptr.value)
            if hr < 0:
                raise OSError(f'启动音频采集失败 (hr={hr:#x})')

            pcm_buf = bytearray()
            try:
                while not self.stop_event.is_set():
                    pkt_frames = wintypes.UINT(0)
                    hr = next_pkt_fn(cap_ptr.value, ctypes.byref(pkt_frames))
                    if hr < 0:
                        break
                    if pkt_frames.value == 0:
                        self.stop_event.wait(0.01)
                        continue
                    while pkt_frames.value > 0 and not self.stop_event.is_set():
                        data_ptr = ctypes.c_void_p()
                        num_frames = wintypes.UINT(0)
                        flags = wintypes.DWORD(0)
                        dev_pos = ctypes.c_uint64(0)
                        qpc_pos = ctypes.c_uint64(0)
                        hr = get_buf_fn(
                            cap_ptr.value, ctypes.byref(data_ptr), ctypes.byref(num_frames),
                            ctypes.byref(flags), ctypes.byref(dev_pos), ctypes.byref(qpc_pos)
                        )
                        if hr < 0:
                            break
                        n = int(num_frames.value)
                        if n > 0:
                            if flags.value & self.AUDCLNT_BUFFERFLAGS_SILENT:
                                out_frames = max(1, int(round(n * AUDIO_TARGET_RATE / max(8000, src_rate))))
                                converted = b'\x00' * (out_frames * AUDIO_TARGET_CHANNELS * 2)
                            elif data_ptr.value:
                                raw = ctypes.string_at(data_ptr.value, n * src_align)
                                converted = convert_audio_to_s16le_stereo_48k(
                                    raw, src_rate, src_ch, is_float=is_float, bits_per_sample=src_bits
                                )
                            else:
                                converted = b''
                            if converted:
                                pcm_buf.extend(converted)
                                while len(pcm_buf) >= AUDIO_CHUNK_BYTES:
                                    self.on_pcm(bytes(pcm_buf[:AUDIO_CHUNK_BYTES]))
                                    del pcm_buf[:AUDIO_CHUNK_BYTES]
                        rel_buf_fn(cap_ptr.value, num_frames.value)
                        hr = next_pkt_fn(cap_ptr.value, ctypes.byref(pkt_frames))
                        if hr < 0:
                            break
            finally:
                stop_fn(client_ptr.value)
        except Exception as e:
            if self.on_warn:
                self.on_warn(f'系统声音采集不可用，已降级为仅画面投屏（{e}）')
        finally:
            if fmt_ptr.value:
                ole32.CoTaskMemFree(fmt_ptr.value)
            for ptr in (cap_ptr, client_ptr, dev_ptr, enum_ptr):
                if ptr.value:
                    try:
                        _com_method(ptr.value, 2, wintypes.ULONG)(ptr.value)
                    except Exception:
                        pass
            if should_uninit:
                ole32.CoUninitialize()


# ── 会话编排：PC 画面 + 系统声音推送到电视伴侣 ScreenActivity ────────────

class PcScreenCastSession:
    """管理“电脑画面 + 系统声音 -> 电视 ScreenActivity”的完整生命周期。"""

    def __init__(self, tv_ip, mode='duplicate', preset='smooth', audio_enabled=True,
                 monitor_index=None, port=DEFAULT_CAST_PORT, ffmpeg_path=None,
                 topology=None, ensure_companion_fn=None, start_receiver_fn=None,
                 stop_receiver_fn=None, adb_forward_fn=None, adb_unforward_fn=None,
                 audio_capture_cls=None, pipeline_resolver=None, on_log=None, on_stats=None):
        self.tv_ip = tv_ip
        self.mode = (mode or 'duplicate').strip().lower()
        self.preset = preset if preset in CAST_PRESETS else 'smooth'
        self.audio_enabled = bool(audio_enabled)
        self.monitor_index = monitor_index
        self.port = int(port or DEFAULT_CAST_PORT)
        self.ffmpeg_path = ffmpeg_path or tv_connector.resolve_tool('ffmpeg')
        self.topology = topology or DisplayTopologyController()
        self._ensure_companion = ensure_companion_fn
        self._start_receiver = start_receiver_fn
        self._stop_receiver = stop_receiver_fn
        self._adb_forward = adb_forward_fn
        self._adb_unforward = adb_unforward_fn
        self._audio_capture_cls = audio_capture_cls or WasapiLoopbackCapture
        self._pipeline_resolver = pipeline_resolver
        self._on_log = on_log or (lambda _m: None)
        self._on_stats = on_stats or (lambda _s: None)

        self._stop_event = threading.Event()
        self._send_lock = threading.Lock()
        self._sock = None
        self._proc = None
        self._serial = ''
        self._forwarded_local_port = None
        self._threads = []
        self._t0 = 0.0
        self._stopped = False
        self._target_monitor = None
        self._out_size = (1280, 720)
        self._fps = CAST_PRESETS[self.preset]['fps']
        self._codec = 'h264'
        self._pipeline = {'capture': 'gdigrab', 'encoder': 'libx264', 'codec': 'h264',
                          'encoder_label': 'CPU H.264', 'capture_label': 'GDI'}

    def _pts_us(self):
        return max(0, int((time.monotonic() - self._t0) * 1_000_000))

    def _send_bytes(self, data):
        with self._send_lock:
            if self._sock is None:
                return False
            try:
                self._sock.sendall(data)
                return True
            except OSError:
                return False

    def _connect_receiver(self):
        # 优先局域网直连电视端口，若电视防火墙/路由器隔离再回落到 ADB forward
        deadline = time.monotonic() + 8.0
        last_err = None
        while time.monotonic() < deadline and not self._stop_event.is_set():
            try:
                sock = socket.create_connection((self.tv_ip, self.port), timeout=1.5)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 512 * 1024)
                except OSError:
                    pass
                return sock
            except OSError as e:
                last_err = e
                time.sleep(0.35)

        if self._adb_forward and self._serial:
            local_port = self._adb_forward(self._serial, self.port)
            if local_port:
                self._forwarded_local_port = local_port
                sock = socket.create_connection(('127.0.0.1', int(local_port)), timeout=3.0)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 512 * 1024)
                except OSError:
                    pass
                return sock

        raise OSError(f'连不上电视投屏接收端 {self.tv_ip}:{self.port}（{last_err}）')

    def start(self, launch_proc_fn=None):
        """启动投屏：检查 ffmpeg → 准备伴侣端 → 切换显示拓扑 → 拉起电视端 → 推流音画。"""
        if not self.ffmpeg_path or not os.path.isfile(self.ffmpeg_path):
            raise FileNotFoundError(
                '未找到 ffmpeg.exe，无法采集电脑屏幕。\n'
                '请将 ffmpeg.exe 放到程序同级的 ffmpeg\\ 文件夹，或安装后加入系统 PATH。'
            )

        if self._ensure_companion:
            self._serial = self._ensure_companion(self.tv_ip)
        else:
            self._serial = f'{self.tv_ip}:5555'

        mon = self.topology.prepare_for_mode(self.mode, monitor_index=self.monitor_index)
        self._target_monitor = mon
        if self._pipeline_resolver is not None:
            pipeline = self._pipeline_resolver(self.ffmpeg_path, mon, self.preset)
        elif launch_proc_fn is not None:
            pipeline = {'capture': 'gdigrab', 'encoder': 'libx264', 'codec': 'h264',
                        'encoder_label': 'CPU H.264', 'capture_label': 'GDI'}
        else:
            pipeline = resolve_cast_pipeline(self.ffmpeg_path, mon, preset=self.preset)
        self._pipeline = pipeline
        self._codec = pipeline.get('codec', 'h264')

        cmd, out_w, out_h, fps = build_video_ffmpeg_cmd(
            self.ffmpeg_path,
            mon,
            preset=self.preset,
            capture=pipeline.get('capture', 'gdigrab'),
            encoder=pipeline.get('encoder', 'libx264'),
        )
        self._out_size = (out_w, out_h)
        self._fps = fps

        mode_label = '扩展屏' if self.mode == 'extend' else '复制屏'
        enc_label = pipeline.get('encoder_label') or pipeline.get('encoder', 'libx264')
        cap_label = pipeline.get('capture_label') or pipeline.get('capture', 'gdigrab')
        if self._start_receiver:
            self._start_receiver(self.tv_ip, self.port, f'TVSync {mode_label} · {out_w}x{out_h}')

        try:
            self._sock = self._connect_receiver()
            self._t0 = time.monotonic()
            flags = FLAG_VIDEO | (FLAG_AUDIO if self.audio_enabled else 0) | (
                FLAG_HEVC if self._codec == 'hevc' else 0
            )
            self._send_bytes(pack_stream_header(out_w, out_h, flags=flags))

            if launch_proc_fn is not None:
                self._proc = launch_proc_fn(cmd)
            else:
                self._proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    creationflags=tv_connector.NO_WINDOW,
                )

            t_vid = threading.Thread(target=self._video_loop, daemon=True)
            t_ping = threading.Thread(target=self._ping_loop, daemon=True)
            t_vid.start()
            t_ping.start()
            self._threads.extend([t_vid, t_ping])

            if self.audio_enabled:
                t_aud = threading.Thread(target=self._audio_loop, daemon=True)
                t_aud.start()
                self._threads.append(t_aud)

            self._on_stats({
                'mode': self.mode,
                'preset': self.preset,
                'width': out_w,
                'height': out_h,
                'fps': fps,
                'audio': self.audio_enabled,
                'codec': self._codec,
                'encoder': pipeline.get('encoder', 'libx264'),
                'encoder_label': enc_label,
                'capture': pipeline.get('capture', 'gdigrab'),
                'capture_label': cap_label,
                'monitor': mon.label() if hasattr(mon, 'label') else '',
            })
            self._on_log(
                f'电脑投屏已开始：{mode_label} {out_w}x{out_h} @ {fps}fps · '
                f'{cap_label} · {enc_label}（声音{"开" if self.audio_enabled else "关"}）'
            )
            return mon
        except Exception:
            self.stop()
            raise

    def _video_loop(self):
        splitter = H264AnnexBSplitter(codec=self._codec)
        stdout = getattr(self._proc, 'stdout', None)
        if stdout is None:
            return
        try:
            while not self._stop_event.is_set():
                chunk = stdout.read(32768)
                if not chunk:
                    break
                for au in splitter.feed(chunk):
                    if not self._send_bytes(pack_frame(FRAME_VIDEO, self._pts_us(), au)):
                        return
            for au in splitter.flush():
                if not self._send_bytes(pack_frame(FRAME_VIDEO, self._pts_us(), au)):
                    return
        finally:
            self._stop_event.set()

    def _audio_loop(self):
        def on_pcm(pcm_bytes):
            if not self._stop_event.is_set():
                self._send_bytes(pack_frame(FRAME_AUDIO, self._pts_us(), pcm_bytes))

        cap = self._audio_capture_cls(on_pcm, self._stop_event, on_warn=self._on_log)
        cap.run()

    def _ping_loop(self):
        while not self._stop_event.is_set():
            if self._stop_event.wait(3.0):
                break
            if not self._send_bytes(pack_frame(FRAME_PING, self._pts_us(), b'')):
                break

    def wait(self, timeout=None):
        """等待视频推流线程结束（用于非 GUI 阻塞场景或测试）。"""
        for t in list(self._threads):
            t.join(timeout=timeout)

    def stop(self):
        """幂等停止投屏：停止采集、通知电视退出接收端、移除转发、恢复显示拓扑。"""
        if self._stopped:
            return
        self._stopped = True
        self._stop_event.set()

        if self._sock is not None:
            try:
                self._send_bytes(pack_frame(FRAME_STOP, self._pts_us(), b''))
            except Exception:
                pass
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=3)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None

        if self._stop_receiver:
            try:
                self._stop_receiver(self.tv_ip)
            except Exception:
                pass

        if self._adb_unforward and self._serial and self._forwarded_local_port:
            try:
                self._adb_unforward(self._serial, self._forwarded_local_port)
            except Exception:
                pass
            self._forwarded_local_port = None

        try:
            self.topology.restore()
        except Exception:
            pass
