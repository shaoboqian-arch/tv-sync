"""tvsync / tvsync_gui 离线单元测试（零真电视、零外部依赖，可在 CI 中直接运行）。"""
import io
import json
import os
import queue
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import tv_connector  # noqa: E402
import tvsync  # noqa: E402
import tvsync_cast  # noqa: E402
import tvsync_display  # noqa: E402
import tvsync_gui  # noqa: E402


class ProtocolAndUtilTests(unittest.TestCase):
    def test_xml_and_time_helpers(self):
        self.assertEqual(tvsync.hms(3661.9), '1:01:01')
        self.assertEqual(tvsync.hms(-5), '0:00:00')
        self.assertAlmostEqual(tvsync.parse_hms('01:02:03.500'), 3723.5)
        self.assertIsNone(tvsync.parse_hms('NOT_IMPLEMENTED'))
        self.assertEqual(tvsync.tag('<a b="1"> hello </a>', 'a'), 'hello')
        meta = '&lt;DIDL-Lite&gt;&lt;dc:title&gt;A &amp;amp; &amp;quot;B&amp;quot;&lt;/dc:title&gt;&lt;/DIDL-Lite&gt;'
        self.assertEqual(tvsync.didl_title(meta), 'A & "B"')
        self.assertTrue(tvsync.attachable('http://192.168.1.2/a.mp4'))
        self.assertFalse(tvsync.attachable('file:///storage/usb/a.mp4'))
        self.assertEqual(tvsync.state_cn('PLAYING'), '播放中')


class PersistenceAndLogTests(unittest.TestCase):
    def test_atomic_json_and_cfg_recovery(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_file = os.path.join(td, 'tvsync.cfg.json')
            orig_cfg = tvsync.CFG_PATH
            tvsync.CFG_PATH = cfg_file
            try:
                tvsync.save_cfg({'offset': 0.3, 'tv_location': 'http://192.168.1.9:99/desc.xml'})
                self.assertEqual(tvsync.load_cfg(), {'offset': 0.3, 'tv_location': 'http://192.168.1.9:99/desc.xml'})
                # 损坏的 JSON 或非 dict 应安全回退为 {}
                with open(cfg_file, 'w', encoding='utf-8') as f:
                    f.write('{broken json')
                self.assertEqual(tvsync.load_cfg(), {})
                with open(cfg_file, 'w', encoding='utf-8') as f:
                    json.dump([1, 2, 3], f)
                self.assertEqual(tvsync.load_cfg(), {})
            finally:
                tvsync.CFG_PATH = orig_cfg

    def test_diag_log_rotation(self):
        with tempfile.TemporaryDirectory() as td:
            log_file = os.path.join(td, 'tvsync.log')
            orig_log = tvsync.LOG_PATH
            orig_max = tvsync._LOG_MAX_BYTES
            tvsync.LOG_PATH = log_file
            tvsync._LOG_MAX_BYTES = 120
            try:
                for i in range(10):
                    tvsync.diag_log('测试日志 %d %s' % (i, 'x' * 40))
                self.assertTrue(os.path.isfile(log_file))
                self.assertTrue(os.path.isfile(log_file + '.1'))
                self.assertLess(os.path.getsize(log_file), 300)
            finally:
                tvsync.LOG_PATH = orig_log
                tvsync._LOG_MAX_BYTES = orig_max


class NetworkDiscoveryTests(unittest.TestCase):
    def test_private_ip_and_tun_filter(self):
        self.assertTrue(tvsync.is_private_lan_ip('192.168.1.5'))
        self.assertTrue(tvsync.is_private_lan_ip('10.0.0.8'))
        self.assertTrue(tvsync.is_private_lan_ip('172.16.5.2'))
        self.assertFalse(tvsync.is_private_lan_ip('198.18.0.1'))
        self.assertFalse(tvsync.is_private_lan_ip('100.64.1.2'))
        self.assertFalse(tvsync.is_private_lan_ip('127.0.0.1'))
        self.assertFalse(tvsync.is_private_lan_ip('169.254.1.1'))

        fake_infos = [
            (socket.AF_INET, socket.SOCK_STREAM, 0, '', ('127.0.0.1', 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 0, '', ('198.18.0.1', 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 0, '', ('169.254.12.34', 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 0, '', ('192.168.50.88', 0)),
        ]
        with mock.patch.object(tvsync, '_udp_probe_ip', return_value='198.18.0.1'), \
                mock.patch.object(socket, 'getaddrinfo', return_value=fake_infos):
            cands = tvsync.lan_ipv4_candidates('198.18.0.1')
            self.assertEqual(cands, ['192.168.50.88'])

        with mock.patch.object(tvsync, '_udp_probe_ip', side_effect=OSError('network unreachable')), \
                mock.patch.object(tvsync, 'lan_ipv4_candidates', return_value=['192.168.1.99']):
            self.assertEqual(tvsync.local_ip_for('223.5.5.5'), '192.168.1.99')

    def test_find_tv_falls_back_across_nics(self):
        tv_obj = tvsync.TV('客厅电视', '192.168.1.66', 'http://192.168.1.66:99/desc.xml',
                           'http://192.168.1.66:99/avt', None)
        seen_nics = []

        def fake_discover(nic_ip):
            seen_nics.append(nic_ip)
            if nic_ip == '192.168.1.10':
                return [('192.168.1.66', tv_obj.location)]
            return []

        def fake_parse(ip, loc, timeout=3):
            return tv_obj if ip == '192.168.1.66' else None

        with mock.patch.object(tvsync, 'lan_ipv4_candidates', return_value=['10.0.0.2', '192.168.1.10']), \
                mock.patch.object(tvsync, 'discover_tvs', side_effect=fake_discover), \
                mock.patch.object(tvsync, 'parse_renderer', side_effect=fake_parse):
            tv = tvsync.find_tv(types.SimpleNamespace(tv=None), {}, '198.18.0.1')
            self.assertEqual(tv.ip, '192.168.1.66')
            self.assertEqual(seen_nics, ['10.0.0.2', '192.168.1.10'])


class MediaServerTests(unittest.TestCase):
    def test_range_dlna_headers_isolation_and_port_release(self):
        with tempfile.TemporaryDirectory() as td:
            f1 = os.path.join(td, 'a.mp4')
            f2 = os.path.join(td, 'b.mkv')
            f0 = os.path.join(td, 'empty.mp4')
            with open(f1, 'wb') as f:
                f.write(b'0123456789ABCDEF')
            with open(f2, 'wb') as f:
                f.write(b'SECOND-FILE-PAYLOAD')
            with open(f0, 'wb') as f:
                pass

            srv1, port1 = tvsync.start_server(f1, 'video/mp4', '127.0.0.1', 18400)
            srv2, port2 = tvsync.start_server(f2, 'video/x-matroska', '127.0.0.1', 18400)
            try:
                self.assertNotEqual(port1, port2)
                # 确认 srv1 不会被 srv2 的类变量覆盖
                with urllib.request.urlopen('http://127.0.0.1:%d%s' % (port1, srv1.media_path)) as r:
                    self.assertEqual(r.status, 200)
                    self.assertEqual(r.read(), b'0123456789ABCDEF')
                    self.assertEqual(r.headers.get('transferMode.dlna.org'), 'Streaming')
                    self.assertIn('DLNA.ORG_OP=01', r.headers.get('contentFeatures.dlna.org', ''))

                # Range 206 请求
                req = urllib.request.Request('http://127.0.0.1:%d%s' % (port1, srv1.media_path),
                                             headers={'Range': 'bytes=4-9'})
                with urllib.request.urlopen(req) as r:
                    self.assertEqual(r.status, 206)
                    self.assertEqual(r.headers.get('Content-Range'), 'bytes 4-9/16')
                    self.assertEqual(r.read(), b'456789')

                # 后缀 Range 请求
                req_suf = urllib.request.Request('http://127.0.0.1:%d%s' % (port1, srv1.media_path),
                                                 headers={'Range': 'bytes=-4'})
                with urllib.request.urlopen(req_suf) as r:
                    self.assertEqual(r.status, 206)
                    self.assertEqual(r.read(), b'CDEF')

                # 非法 Range bytes=-0 应返回 416
                req_bad = urllib.request.Request('http://127.0.0.1:%d%s' % (port1, srv1.media_path),
                                                 headers={'Range': 'bytes=-0'})
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req_bad)
                self.assertEqual(ctx.exception.code, 416)
                ctx.exception.close()

                # srv2 独立计数且正常服务
                with urllib.request.urlopen('http://127.0.0.1:%d%s' % (port2, srv2.media_path)) as r:
                    self.assertEqual(r.read(), b'SECOND-FILE-PAYLOAD')
                self.assertEqual(srv1.hits, 3)
                self.assertEqual(srv2.hits, 1)
            finally:
                srv1.close()
                srv2.close()

            # 端口已彻底释放，可立即复用 port1，且 0 字节文件应返回 200 / Range 返回 416
            srv0, port0 = tvsync.start_server(f0, 'video/mp4', '127.0.0.1', port1)
            try:
                self.assertEqual(port0, port1)
                with urllib.request.urlopen('http://127.0.0.1:%d%s' % (port0, srv0.media_path)) as r:
                    self.assertEqual(r.status, 200)
                    self.assertEqual(r.headers.get('Content-Length'), '0')
                    self.assertEqual(r.read(), b'')
                req0 = urllib.request.Request('http://127.0.0.1:%d%s' % (port0, srv0.media_path),
                                              headers={'Range': 'bytes=0-0'})
                with self.assertRaises(urllib.error.HTTPError) as ctx0:
                    urllib.request.urlopen(req0)
                self.assertEqual(ctx0.exception.code, 416)
                ctx0.exception.close()
            finally:
                srv0.close()


class MpvAndDispatcherTests(unittest.TestCase):
    def test_mpv_close_cleans_pipe_and_worker_thread(self):
        class FakeFile:
            def __init__(self):
                self.closed = False

            def write(self, data):
                pass

            def flush(self):
                pass

            def readline(self):
                return json.dumps({'request_id': 1, 'error': 'success', 'data': None}).encode() + b'\n'

            def close(self):
                self.closed = True

        class FakeProc:
            def __init__(self):
                self.rc = None

            def poll(self):
                return self.rc

            def wait(self, timeout=None):
                self.rc = 0
                return 0

            def terminate(self):
                self.rc = 0

            def kill(self):
                self.rc = -9

        mpv = tvsync.Mpv()
        fake_f = FakeFile()
        mpv.f = fake_f
        mpv.proc = FakeProc()
        worker_th = mpv._worker_thread
        self.assertTrue(worker_th.is_alive())
        mpv.close()
        mpv.close()  # 幂等
        self.assertTrue(fake_f.closed)
        self.assertIsNone(mpv.f)
        self.assertFalse(worker_th.is_alive())
        with self.assertRaises(ConnectionError):
            mpv.call(['get_property', 'pause'])

    def test_key_dispatcher_serial_and_fault_tolerant(self):
        disp = tvsync.KeyDispatcher()
        order = []
        done = threading.Event()
        disp.submit(lambda: order.append(1))
        disp.submit(lambda: 1 / 0)  # 单次异常不能杀死工作线程
        disp.submit(lambda: (order.append(2), done.set()))
        self.assertTrue(done.wait(timeout=2.0))
        self.assertEqual(order, [1, 2])
        disp.close(drain=True, timeout=2.0)
        self.assertFalse(disp.submit(lambda: order.append(3)))

    def test_follow_mute_log_not_inverted(self):
        class StubTV:
            def __init__(self):
                self.muted = False

            def avt(self, action, args='', timeout=4):
                if action == 'GetPositionInfo':
                    return True, '<RelTime>0:00:05</RelTime><TrackDuration>0:01:00</TrackDuration>', time.monotonic()
                if action == 'GetTransportInfo':
                    return True, '<CurrentTransportState>PLAYING</CurrentTransportState>', time.monotonic()
                return True, '', time.monotonic()

            def toggle_mute(self):
                self.muted = not self.muted
                return self.muted

        class StubMpv:
            speed = 1.0

            def running(self):
                return True

            def get(self, prop):
                return {'time-pos': 5.0, 'pause': False, 'eof-reached': False}.get(prop)

            def set(self, prop, val):
                pass

            def seek(self, sec):
                pass

            def set_speed(self, v):
                self.speed = v

            def call(self, cmd):
                pass

        while not tvsync.CMDS.empty():
            tvsync.CMDS.get_nowait()
        tvsync.CMDS.put('M')
        tvsync.CMDS.put('M')
        tvsync.CMDS.put('q')
        buf = io.StringIO()
        orig_out = sys.stdout
        sys.stdout = buf
        try:
            tvsync.follow(StubTV(), StubMpv(), 0.0, {}, types.SimpleNamespace(debug=False, exit_after=3.0))
        finally:
            sys.stdout = orig_out
        out = buf.getvalue()
        i1 = out.find('[电视静音]')
        i2 = out.find('[电视取消静音]')
        self.assertGreaterEqual(i1, 0, out)
        self.assertGreater(i2, i1, out)


class AudioAndAdbTests(unittest.TestCase):
    def test_audio_state_events_bounded(self):
        with mock.patch.object(tvsync.AudioState, '_loop', lambda self: None):
            st = tvsync.AudioState('192.168.1.8')
            for i in range(80):
                st._add_event('事件%d' % i)
            self.assertEqual(len(st.events), 50)
            self.assertEqual(st.events[-1][1], '事件79')
            st.close()

    def test_adb_cleanup_protects_other_devices(self):
        with tvsync._ADB_LOCK:
            tvsync._ADB_TOUCHED.clear()
        tvsync._mark_adb_touched('192.168.1.8:5555')

        cmds = []

        def fake_run(cmd, **kw):
            cmds.append(cmd)
            if cmd[1] == 'devices':
                return subprocess.CompletedProcess(
                    cmd, 0, b'List of devices attached\nemulator-5554\tdevice\n', b'')
            return subprocess.CompletedProcess(cmd, 0, b'', b'')

        with mock.patch.object(subprocess, 'run', side_effect=fake_run):
            tvsync.adb_cleanup()

        self.assertTrue(any(c[1:] == ['disconnect', '192.168.1.8:5555'] for c in cmds))
        self.assertFalse(any(c[1:] == ['kill-server'] for c in cmds))

        # 没有其他设备时，应该调用 kill-server
        cmds.clear()
        tvsync._mark_adb_touched('192.168.1.8:5555')

        def fake_run_empty(cmd, **kw):
            cmds.append(cmd)
            if cmd[1] == 'devices':
                return subprocess.CompletedProcess(cmd, 0, b'List of devices attached\n\n', b'')
            return subprocess.CompletedProcess(cmd, 0, b'', b'')

        with mock.patch.object(subprocess, 'run', side_effect=fake_run_empty):
            tvsync.adb_cleanup()

        self.assertTrue(any(c[1:] == ['kill-server'] for c in cmds))


class GuiPureLogicTests(unittest.TestCase):
    def test_png_generators(self):
        png_sig = b'\x89PNG\r\n\x1a\n'
        self.assertTrue(tvsync_gui.shape_png(80, 32, 16, (40, 40, 46), (30, 30, 36)).startswith(png_sig))
        self.assertTrue(tvsync_gui.mask_png(120, 140, 20).startswith(png_sig))
        self.assertTrue(tvsync_gui.surface_png(100, 40, 12, 0, (255, 255, 255, 20)).startswith(png_sig))
        self.assertTrue(tvsync_gui.group_png(120, 120, 12, 40, (255, 255, 255, 14), (255, 255, 255, 28),
                                             20, 100, (255, 255, 255, 22)).startswith(png_sig))
        for kind in ('play', 'follow', 'mirror', 'cast', 'seek_back', 'seek_fwd',
                     'play_pause', 'vol_up', 'vol_down', 'vol_on', 'vol_mute'):
            self.assertTrue(tvsync_gui.icon_png(kind, 18, (240, 240, 245)).startswith(png_sig))

    def test_liquid_glass_v32_formula_tokens_and_surfaces(self):
        png_sig = b'\x89PNG\r\n\x1a\n'
        stops = tvsync_gui.liquid_glass_shade_stops()
        self.assertEqual(len(stops), 27)
        self.assertAlmostEqual(stops[0][0], 0.0, places=4)
        self.assertAlmostEqual(stops[0][1], 1.0, places=4)
        self.assertAlmostEqual(stops[1][0], 0.369, places=2)
        self.assertAlmostEqual(stops[1][1], 1.0, places=4)
        self.assertAlmostEqual(stops[-2][0], 0.855, places=2)
        self.assertAlmostEqual(stops[-2][1], 0.18, places=4)
        self.assertAlmostEqual(stops[-1][0], 1.0, places=4)
        self.assertAlmostEqual(stops[-1][1], 0.18, places=4)

        # 验证分段线性插值在关键节点上精确匹配附录 A.3 且严格平滑单调递减
        self.assertEqual(tvsync_gui.liquid_glass_shade_opacity(0.0), 1.0)
        self.assertEqual(tvsync_gui.liquid_glass_shade_opacity(0.36), 1.0)
        self.assertAlmostEqual(tvsync_gui.liquid_glass_shade_opacity(0.430), 0.943, places=2)
        self.assertAlmostEqual(tvsync_gui.liquid_glass_shade_opacity(0.491), 0.800, places=2)
        self.assertAlmostEqual(tvsync_gui.liquid_glass_shade_opacity(0.551), 0.618, places=2)
        self.assertAlmostEqual(tvsync_gui.liquid_glass_shade_opacity(0.612), 0.441, places=2)
        self.assertAlmostEqual(tvsync_gui.liquid_glass_shade_opacity(0.673), 0.303, places=2)
        self.assertAlmostEqual(tvsync_gui.liquid_glass_shade_opacity(0.734), 0.218, places=2)
        self.assertAlmostEqual(tvsync_gui.liquid_glass_shade_opacity(0.794), 0.185, places=2)
        self.assertAlmostEqual(tvsync_gui.liquid_glass_shade_opacity(0.86), 0.18, places=4)
        self.assertAlmostEqual(tvsync_gui.liquid_glass_shade_opacity(1.0), 0.18, places=4)

        ys = [0.369 + i * (0.855 - 0.369) / 100.0 for i in range(101)]
        ops = [tvsync_gui.liquid_glass_shade_opacity(y) for y in ys]
        for a, b in zip(ops, ops[1:]):
            self.assertGreaterEqual(a, b)
            self.assertLess(a - b, 0.03)

        # 验证 v3.2 色阶与语义色
        self.assertEqual(tvsync_gui.STATUS_DONE, '#57D98F')
        self.assertEqual(tvsync_gui.QUOTA_OK, '#73F94C')
        self.assertEqual(tvsync_gui.QUOTA_WARN, '#FFCC00')
        self.assertEqual(tvsync_gui.QUOTA_CRIT, '#FF453A')
        self.assertEqual(tvsync_gui.TEXT_HEADING, '#E0E0E0')
        self.assertEqual(tvsync_gui.TEXT_CHROME, '#DBDBDB')
        self.assertEqual(tvsync_gui.TEXT_PILL, '#BDBDBD')
        self.assertEqual(tvsync_gui.TEXT_MUTED, '#7D7D7D')
        self.assertEqual(tvsync_gui.ACCENT, tvsync_gui.TEXT)
        self.assertEqual(tvsync_gui.RED_DIM, tvsync_gui.TEXT_MUTED)

        # 验证白阶材质无多余全周边框
        self.assertEqual(tvsync_gui.STYLES['ghost']['normal'][0][3], 10)  # white 4%
        self.assertIsNone(tvsync_gui.STYLES['ghost']['normal'][1])
        self.assertIsNone(tvsync_gui.STYLES['plain']['normal'][1])
        self.assertIsNone(tvsync_gui.STYLES['plain']['normal'][2])  # 纯平无 top_hl
        self.assertIsNone(tvsync_gui.STYLES['plain']['normal'][3])  # 纯平无 bot_hl

        # 验证 _render_status 不把二级状态整行染成红/黄
        fake_app = types.SimpleNamespace(
            status_tid=9, _raw_status='播放中 · 00:52 / 41:00', _on=True,
            power_timer_at=time.time() + 600, power_after_ep=False,
            pause_timer_at=time.time() + 300, pause_after_ep=False,
            _timer_summary=lambda now=None: '10:00 后关机',
            status=types.SimpleNamespace(set=lambda _t: None),
            cv=mock.MagicMock(),
        )
        tvsync_gui.App._render_status(fake_app)
        fake_app.cv.itemconfig.assert_called_with(9, fill=tvsync_gui.DIM)

        hl_surf = tvsync_gui.surface_png(
            120, 40, 14, 14, (255, 255, 255, 19),
            top_hl=(255, 255, 255, 31), bot_hl=(255, 255, 255, 13),
        )
        self.assertTrue(hl_surf.startswith(png_sig))

    def test_live_frost_engine_and_capture_exclusion(self):
        eng = tvsync_gui._LiveFrost()
        try:
            ppm1 = eng.capture_ppm(0, 0, 80, 120, force=True)
            header = b'P6\n80 120\n255\n'
            self.assertIsNotNone(ppm1)
            self.assertTrue(ppm1.startswith(header))
            self.assertEqual(len(ppm1), len(header) + 80 * 120 * 3)

            # 同位置同画面跳过重复渲染，force=True 或坐标变化必须重新生成
            import ctypes
            def fake_blt(dst_dc, *args):
                if dst_dc == eng._dc_q:
                    n = eng._q_stride * eng._qh
                    buf = (b'\x28\x50\x78' * (n // 3 + 1))[:n]
                    ctypes.memmove(eng._bits_q, buf, n)
                return 1

            with mock.patch.object(tvsync_gui._gdi, 'StretchBlt', side_effect=fake_blt):
                first = eng.capture_ppm(0, 0, 80, 120, force=True)
                self.assertIsNotNone(first)
                self.assertIsNone(eng.capture_ppm(0, 0, 80, 120, force=False))
                self.assertIsNotNone(eng.capture_ppm(0, 0, 80, 120, force=True))
                self.assertIsNotNone(eng.capture_ppm(10, 0, 80, 120, force=False))
                self.assertIsNone(eng.capture_ppm(10, 0, 80, 120, force=False))
                ppm_resized = eng.capture_ppm(10, 0, 96, 140, force=False)
                self.assertIsNotNone(ppm_resized)
                self.assertTrue(ppm_resized.startswith(b'P6\n96 140\n255\n'))
        finally:
            eng.close()
            eng.close()  # 幂等

        # set_capture_excluded 在异常/不支持环境下安全返回 False
        bad_root = types.SimpleNamespace(winfo_id=lambda: (_ for _ in ()).throw(RuntimeError('no hwnd')))
        self.assertFalse(tvsync_gui.set_capture_excluded(bad_root, True))

    def test_gui_stream_and_virtual_bounds(self):
        q = queue.Queue()
        gs = tvsync_gui.GuiStream(q)
        gs.write('状态1\r状态2\r正常消息\n尾部')
        items = []
        while not q.empty():
            items.append(q.get_nowait())
        self.assertEqual(items, [('status', '状态1'), ('status', '状态2'), ('log', '正常消息')])
        self.assertEqual(gs.drain(), ['尾部'])

        # 副屏在主屏左侧（负坐标）也应当被接受
        bounds = (-1920, 0, 3840, 1080)
        self.assertTrue(tvsync_gui._valid_window_pos(-1200, 120, 300, 520, bounds))
        self.assertTrue(tvsync_gui._valid_window_pos(100, 0, 300, 520, bounds))
        self.assertFalse(tvsync_gui._valid_window_pos(-2500, 120, 300, 520, bounds))
        self.assertFalse(tvsync_gui._valid_window_pos(1900, 120, 300, 520, bounds))

    def test_dirty_check_and_bounded_log_lines(self):
        fake = types.SimpleNamespace(
            _mode_text=None, _status_text=None, _vol_text=None,
            mode_tid=1, status_tid=2, vol_tid=3,
            mode_f=None, status_f=None, inner=200, s=1.0, msg_f=None, msg_tid=4,
            log_lines=[], log_text=None,
            cv=mock.MagicMock(),
            _wrap=lambda t, f, w: t,
            _fit=lambda t, f, w: t,
        )
        tvsync_gui.App._set_mode(fake, '播放中')
        tvsync_gui.App._set_mode(fake, '播放中')
        tvsync_gui.App._set_status(fake, '0:01 / 1:00')
        tvsync_gui.App._set_status(fake, '0:01 / 1:00')
        tvsync_gui.App._set_vol(fake, '25')
        tvsync_gui.App._set_vol(fake, '25')
        self.assertEqual(fake.cv.itemconfig.call_count, 3)

        for i in range(tvsync_gui.MAX_LOG_LINES + 50):
            tvsync_gui.App._log(fake, 'line-%d' % i)
        self.assertEqual(len(fake.log_lines), tvsync_gui.MAX_LOG_LINES)
        self.assertEqual(fake.log_lines[-1], 'line-%d' % (tvsync_gui.MAX_LOG_LINES + 49))


class TestPlaylistAndAutoNext(unittest.TestCase):
    def test_natural_sort_and_siblings(self):
        self.assertLess(tvsync.natural_sort_key('第2集.mp4'), tvsync.natural_sort_key('第10集.mp4'))
        self.assertLess(tvsync.natural_sort_key('EP2.mkv'), tvsync.natural_sort_key('EP10.mkv'))
        with tempfile.TemporaryDirectory() as td:
            names = ['EP10.mp4', 'EP2.mkv', 'EP1.mp4', 'readme.txt', 'subdir']
            for n in names:
                p = os.path.join(td, n)
                if n == 'subdir':
                    os.makedirs(p)
                else:
                    open(p, 'wb').close()
            sibs = tvsync.list_sibling_videos(os.path.join(td, 'EP2.mkv'))
            self.assertEqual([os.path.basename(p) for p in sibs], ['EP1.mp4', 'EP2.mkv', 'EP10.mp4'])
            self.assertEqual(os.path.basename(tvsync.neighbor_video(os.path.join(td, 'EP2.mkv'), -1)), 'EP1.mp4')
            self.assertEqual(os.path.basename(tvsync.neighbor_video(os.path.join(td, 'EP2.mkv'), 1)), 'EP10.mp4')
            self.assertIsNone(tvsync.neighbor_video(os.path.join(td, 'EP1.mp4'), -1))
            self.assertIsNone(tvsync.neighbor_video(os.path.join(td, 'EP10.mp4'), 1))

    def test_follow_auto_next_on_natural_finish(self):
        with tempfile.TemporaryDirectory() as td:
            ep1 = os.path.join(td, 'S01E01.mp4')
            ep2 = os.path.join(td, 'S01E02.mp4')
            open(ep1, 'wb').close()
            open(ep2, 'wb').close()

            class StubEndTV:
                def __init__(self):
                    self.n = 0

                def avt(self, action, args=''):
                    if action == 'GetPositionInfo':
                        self.n += 1
                        if self.n == 1:
                            rel = '0:01:38'
                        elif self.n in (2, 3):
                            rel = '0:01:39'
                        else:
                            rel = '0:00:00'
                        return True, '<RelTime>%s</RelTime><TrackDuration>0:01:40</TrackDuration>' % rel, time.monotonic()
                    if action == 'GetTransportInfo':
                        st = 'PLAYING' if self.n <= 3 else 'STOPPED'
                        return True, '<CurrentTransportState>%s</CurrentTransportState>' % st, time.monotonic()
                    return True, '', time.monotonic()

            class StubMpv:
                speed = 1.0

                def running(self):
                    return True

                def get(self, prop):
                    return {'time-pos': 99.0, 'pause': False, 'eof-reached': False}.get(prop)

                def set(self, prop, val):
                    pass

                def seek(self, sec):
                    pass

                def set_speed(self, v):
                    self.speed = v

                def call(self, cmd):
                    pass

            while not tvsync.CMDS.empty():
                tvsync.CMDS.get_nowait()

            orig_cfg = tvsync.CFG_PATH
            tvsync.CFG_PATH = os.path.join(td, 'cfg.json')
            try:
                cfg = {'auto_next': True, 'remember_resume': True}
                tvsync.update_resume_pos(cfg, ep1, 40.0, 100.0)
                with mock.patch('sys.stdout', new=io.StringIO()):
                    ret = tvsync.follow(StubEndTV(), StubMpv(), 0.0, cfg,
                                        types.SimpleNamespace(debug=False, exit_after=4.0, no_auto_next=False),
                                        video_path=ep1)
                self.assertEqual(ret, 'auto_next')
                self.assertIsNone(tvsync.get_resume_pos(cfg, ep1))

                # 关闭 auto_next 后不再返回 auto_next
                with mock.patch('sys.stdout', new=io.StringIO()):
                    ret2 = tvsync.follow(StubEndTV(), StubMpv(), 0.0, {'auto_next': False},
                                         types.SimpleNamespace(debug=False, exit_after=1.5, no_auto_next=False),
                                         video_path=ep1)
                self.assertEqual(ret2, 'quit')
            finally:
                tvsync.CFG_PATH = orig_cfg


class TestResumeMemory(unittest.TestCase):
    def test_resume_thresholds_eviction_and_clear(self):
        cfg = {}
        ep = os.path.join(os.path.abspath(os.sep), 'videos', 'movie.mp4')
        # 小于 5 秒不记录
        self.assertFalse(tvsync.update_resume_pos(cfg, ep, 3.5, 120.0))
        self.assertIsNone(tvsync.get_resume_pos(cfg, ep))

        # 正常中间断点写入并可读取
        self.assertTrue(tvsync.update_resume_pos(cfg, ep, 45.2, 120.0))
        self.assertAlmostEqual(tvsync.get_resume_pos(cfg, ep), 45.2)

        # 关闭开关时不读取
        cfg['remember_resume'] = False
        self.assertIsNone(tvsync.get_resume_pos(cfg, ep))
        cfg['remember_resume'] = True

        # 临近片尾 15 秒内自动清除
        self.assertTrue(tvsync.update_resume_pos(cfg, ep, 108.0, 120.0))
        self.assertIsNone(tvsync.get_resume_pos(cfg, ep))

        # 超过 100 条淘汰最旧条目
        for i in range(105):
            p = os.path.join(os.path.abspath(os.sep), 'videos', 'ep_%03d.mp4' % i)
            tvsync.update_resume_pos(cfg, p, 30.0, 300.0)
            cfg['resume'][tvsync._resume_key(p)]['updated'] = 1000 + i
        self.assertEqual(len(cfg['resume']), 100)
        self.assertNotIn(tvsync._resume_key(os.path.join(os.path.abspath(os.sep), 'videos', 'ep_000.mp4')),
                         cfg['resume'])
        self.assertIn(tvsync._resume_key(os.path.join(os.path.abspath(os.sep), 'videos', 'ep_104.mp4')),
                      cfg['resume'])

        tvsync.clear_resume(cfg, None)
        self.assertEqual(cfg['resume'], {})


class TestWindowGeometry(unittest.TestCase):
    def test_load_save_geom_and_mpv_negative_coords(self):
        cfg = {}
        self.assertFalse(tvsync.save_window_geom(cfg, 'mpv_window', (0, 0, 50, 50)))  # 太小
        self.assertTrue(tvsync.save_window_geom(cfg, 'mpv_window', (-1200, 80, 640, 360)))
        self.assertEqual(tvsync.load_window_geom(cfg, 'mpv_window', (480, 270)), ((640, 360), (-1200, 80)))

        cfg['remember_window'] = False
        self.assertEqual(tvsync.load_window_geom(cfg, 'mpv_window', (480, 270)), ((480, 270), (40, 60)))

        mpv = tvsync.Mpv()
        try:
            with mock.patch.object(subprocess, 'Popen') as popen_mock:
                mpv.launch('demo.mp4', (640, 360), True, pos=(-1200, 80))
                cmd = popen_mock.call_args[0][0]
                self.assertIn('--geometry=-1200+80', cmd)
                self.assertIn('--autofit=640x360', cmd)
        finally:
            mpv.close()


class TestMultiDeviceAndManualIp(unittest.TestCase):
    def test_remember_device_dedup_and_cap(self):
        cfg = {}
        for i in range(12):
            tv = tvsync.TV('TV-%d' % i, '192.168.1.%d' % (10 + i),
                           'http://192.168.1.%d:38400/desc.xml' % (10 + i), 'avt', None)
            tvsync.remember_device(cfg, tv)
        devs = tvsync.list_saved_devices(cfg)
        self.assertEqual(len(devs), 10)
        self.assertEqual(devs[0]['ip'], '192.168.1.21')

        # 重复 IP 置顶更新名称
        tvsync.remember_device(cfg, tvsync.TV('客厅海信', '192.168.1.15', 'http://192.168.1.15:38400/desc.xml', 'avt', None))
        self.assertEqual(tvsync.list_saved_devices(cfg)[0]['name'], '客厅海信')
        self.assertEqual(len(tvsync.list_saved_devices(cfg)), 10)

    def test_probe_tv_by_ip_and_find_tv_priority(self):
        tv_url = tvsync.TV('URL电视', '192.168.1.20', 'http://192.168.1.20:38400/desc.xml', 'avt', None)
        with mock.patch.object(tvsync, 'parse_renderer', return_value=tv_url) as pr:
            got = tvsync.probe_tv_by_ip('http://192.168.1.20:38400/desc.xml')
            self.assertEqual(got.name, 'URL电视')
            pr.assert_called_once()

        tv_port = tvsync.TV('端口电视', '192.168.1.30', 'http://192.168.1.30:49152/description.xml', 'avt', None)
        with mock.patch.object(tvsync, '_ssdp_probe_host', return_value=[]), \
                mock.patch.object(tvsync, 'parse_renderer',
                                  side_effect=lambda ip, url, timeout=2: tv_port if ':49152/' in url else None):
            got2 = tvsync.probe_tv_by_ip('192.168.1.30')
            self.assertEqual(got2.name, '端口电视')

        # selected_tv 优先级高于 manual_tv_ip
        cfg = {
            'devices': [{'name': '卧室电视', 'ip': '192.168.1.50', 'location': 'http://192.168.1.50:38400/d.xml'}],
            'selected_tv': '192.168.1.50',
            'manual_tv_ip': '192.168.1.60',
        }
        tv_sel = tvsync.TV('卧室电视', '192.168.1.50', 'http://192.168.1.50:38400/d.xml', 'avt', None)
        with mock.patch.object(tvsync, 'parse_renderer', return_value=tv_sel), \
                mock.patch.object(tvsync, 'discover_tvs', side_effect=AssertionError('不应触发全网扫描')):
            found = tvsync.find_tv(types.SimpleNamespace(tv=None), cfg, '192.168.1.2')
            self.assertEqual(found.ip, '192.168.1.50')


class TestMirrorPresetsAndNav(unittest.TestCase):
    def test_mirror_presets_nav_keys_and_reconnect_policy(self):
        cmd_default = tvsync.mirror_command('192.168.1.8', (480, 270))
        self.assertIn('--max-size=1024', cmd_default)
        self.assertIn('--video-bit-rate=3M', cmd_default)
        self.assertIn('--max-fps=30', cmd_default)
        self.assertIn('--window-x=40', cmd_default)

        cmd_sharp = tvsync.mirror_command('192.168.1.8', (640, 360), preset='sharp', pos=(-900, 120))
        self.assertIn('--max-size=1440', cmd_sharp)
        self.assertIn('--video-bit-rate=6M', cmd_sharp)
        self.assertIn('--window-x=-900', cmd_sharp)
        self.assertIn('--window-y=120', cmd_sharp)

        for k in ('UP', 'DOWN', 'LEFT', 'RIGHT', 'OK', 'BACK', 'HOME', 'MENU', 'SOURCE'):
            self.assertIn(k, tvsync.TV_NAV_KEYS)

        # 正常关闭（退出码 0 且无断线错误）不重连
        self.assertFalse(tvsync_gui._should_reconnect_mirror(0, False, False, 0))
        # 手动停止不重连
        self.assertFalse(tvsync_gui._should_reconnect_mirror(1, True, True, 0))
        # 超过上限不重连
        self.assertFalse(tvsync_gui._should_reconnect_mirror(1, False, True, 3, max_retries=3))
        # 异常退出或断线错误应重连
        self.assertTrue(tvsync_gui._should_reconnect_mirror(1, False, False, 0))
        self.assertTrue(tvsync_gui._should_reconnect_mirror(0, False, True, 2, max_retries=3))


class TestGuiV12Features(unittest.TestCase):
    def test_switch_video_idle_and_queued(self):
        started = []
        stopped = []
        fake = types.SimpleNamespace(
            active=False, mirroring=False, _pending_video=None,
            mode=types.SimpleNamespace(set=lambda _t: None),
            _log=lambda _t: None,
            start=lambda p: started.append(p),
            stop=lambda: stopped.append(True),
        )
        # 空闲时直接启动
        tvsync_gui.App.switch_video(fake, 'a.mp4')
        self.assertEqual(started, ['a.mp4'])
        self.assertEqual(stopped, [])

        # 运行中先排队再停止
        fake.active = True
        tvsync_gui.App.switch_video(fake, 'b.mp4')
        self.assertEqual(fake._pending_video, 'b.mp4')
        self.assertEqual(stopped, [True])


class TestTimersAndIdempotentPause(unittest.TestCase):
    def test_format_countdown(self):
        self.assertEqual(tvsync.format_countdown(0), '00:00')
        self.assertEqual(tvsync.format_countdown(65), '01:05')
        self.assertEqual(tvsync.format_countdown(3661), '1:01:01')

    def test_idempotent_pause_and_after_ep_modes(self):
        class StubPausedTV:
            def __init__(self, state='PAUSED_PLAYBACK'):
                self.state = state
                self.actions = []
                self.n = 0

            def avt(self, action, args=''):
                self.actions.append(action)
                if action == 'GetPositionInfo':
                    self.n += 1
                    if self.state == 'STOPPED':
                        rel = '0:00:00'
                    elif self.n == 1:
                        rel = '0:01:38'
                    else:
                        rel = '0:01:39'
                    return True, '<RelTime>%s</RelTime><TrackDuration>0:01:40</TrackDuration>' % rel, time.monotonic()
                if action == 'GetTransportInfo':
                    return True, '<CurrentTransportState>%s</CurrentTransportState>' % self.state, time.monotonic()
                return True, '', time.monotonic()

        class StubMpv:
            speed = 1.0

            def running(self):
                return True

            def get(self, prop):
                return {'time-pos': 99.0, 'pause': True, 'eof-reached': False}.get(prop)

            def set(self, prop, val):
                pass

            def seek(self, sec):
                pass

            def set_speed(self, v):
                self.speed = v

            def call(self, cmd):
                pass

        # 1. 已暂停状态收到 PAUSE 命令不能发 Play，也不发重复 Pause
        while not tvsync.CMDS.empty():
            tvsync.CMDS.get_nowait()
        tvsync.CMDS.put('PAUSE')
        tv = StubPausedTV(state='PAUSED_PLAYBACK')
        with mock.patch('sys.stdout', new=io.StringIO()):
            tvsync.follow(tv, StubMpv(), 0.0, {}, types.SimpleNamespace(debug=False, exit_after=0.5))
        self.assertNotIn('Play', tv.actions)
        self.assertNotIn('Pause', tv.actions)

        # 2. after_ep='pause' 与 after_ep='power' 优先于自动连播
        with tempfile.TemporaryDirectory() as td:
            ep1 = os.path.join(td, 'E01.mp4')
            ep2 = os.path.join(td, 'E02.mp4')
            open(ep1, 'wb').close()
            open(ep2, 'wb').close()

            class StubEndTV:
                def __init__(self):
                    self.n = 0

                def avt(self, action, args=''):
                    if action == 'GetPositionInfo':
                        self.n += 1
                        rel = '0:01:38' if self.n == 1 else ('0:01:39' if self.n in (2, 3) else '0:00:00')
                        return True, '<RelTime>%s</RelTime><TrackDuration>0:01:40</TrackDuration>' % rel, time.monotonic()
                    if action == 'GetTransportInfo':
                        st = 'PLAYING' if self.n <= 3 else 'STOPPED'
                        return True, '<CurrentTransportState>%s</CurrentTransportState>' % st, time.monotonic()
                    return True, '', time.monotonic()

            orig_cfg = tvsync.CFG_PATH
            tvsync.CFG_PATH = os.path.join(td, 'cfg.json')
            try:
                tvsync.CURRENT['after_ep'] = 'pause'
                with mock.patch('sys.stdout', new=io.StringIO()):
                    r_pause = tvsync.follow(
                        StubEndTV(), StubMpv(), 0.0, {'auto_next': True},
                        types.SimpleNamespace(debug=False, exit_after=4.0, no_auto_next=False), video_path=ep1)
                self.assertEqual(r_pause, 'quit')
                self.assertIsNone(tvsync.CURRENT['after_ep'])

                tvsync.CURRENT['after_ep'] = 'power'
                with mock.patch('sys.stdout', new=io.StringIO()):
                    r_power = tvsync.follow(
                        StubEndTV(), StubMpv(), 0.0, {'auto_next': True},
                        types.SimpleNamespace(debug=False, exit_after=4.0, no_auto_next=False), video_path=ep1)
                self.assertEqual(r_power, 'power_off')
                self.assertIsNone(tvsync.CURRENT['after_ep'])
            finally:
                tvsync.CFG_PATH = orig_cfg
                tvsync.CURRENT['after_ep'] = None


class TestBannerProtocolAndDeploy(unittest.TestCase):
    def test_encode_commands_and_history(self):
        import base64
        txt = '晚餐好了 🍚 "请下楼"'
        b64 = tvsync.encode_banner_text(txt)
        self.assertEqual(base64.b64decode(b64).decode('utf-8'), txt)

        cmd = tvsync.banner_show_cmd('192.168.1.8:5555', txt, duration=30, font_size=34, speed='fast')
        self.assertIn('start-foreground-service', cmd)
        self.assertIn(tvsync.BANNER_SERVICE, cmd)
        self.assertIn(b64, cmd)
        self.assertIn('30', cmd)
        self.assertIn('34', cmd)
        self.assertIn('fast', cmd)

        hide_cmd = tvsync.banner_hide_cmd('192.168.1.8:5555')
        self.assertIn('com.tvsync.banner.HIDE', hide_cmd)

        cfg = {}
        for i in range(10):
            tvsync.add_banner_history(cfg, '短语-%d' % i, limit=8)
        tvsync.add_banner_history(cfg, '短语-2', limit=8)
        self.assertEqual(len(cfg['banner_history']), 8)
        self.assertEqual(cfg['banner_history'][0], '短语-2')

    def test_ensure_tv_banner_install_conflict_and_grant(self):
        with tempfile.TemporaryDirectory() as td:
            fake_apk = os.path.join(td, 'tv-banner.apk')
            with open(fake_apk, 'wb') as f:
                f.write(b'PK\x03\x04dummy')
            orig_apk = tvsync.BANNER_APK
            tvsync.BANNER_APK = fake_apk
            calls = []

            def fake_run(cmd, **kw):
                calls.append(cmd)
                if 'dumpsys' in cmd:
                    return subprocess.CompletedProcess(cmd, 0, b'Unable to find package', b'')
                if 'install' in cmd and '-r' in cmd:
                    return subprocess.CompletedProcess(cmd, 1, b'Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE]', b'')
                return subprocess.CompletedProcess(cmd, 0, b'Success', b'')

            try:
                with mock.patch.object(tvsync, 'debug_port_open', return_value=True), \
                        mock.patch.object(tvsync, 'adb_state', return_value=('ok', 'connected')), \
                        mock.patch.object(subprocess, 'run', side_effect=fake_run):
                    serial = tvsync.ensure_tv_banner('192.168.1.8')
                    self.assertEqual(serial, '192.168.1.8:5555')
            finally:
                tvsync.BANNER_APK = orig_apk

        self.assertTrue(any('uninstall' in c for c in calls))
        self.assertTrue(any('SYSTEM_ALERT_WINDOW' in c and 'allow' in c for c in calls))

    def test_prebuilt_banner_apk_valid_when_present(self):
        import zipfile
        if not os.path.isfile(tvsync.BANNER_APK):
            self.skipTest('云端构建尚未落盘 assets/tv-banner.apk')
        self.assertLess(os.path.getsize(tvsync.BANNER_APK), 200 * 1024)
        with zipfile.ZipFile(tvsync.BANNER_APK, 'r') as zf:
            names = set(zf.namelist())
            self.assertIn('AndroidManifest.xml', names)
            self.assertIn('classes.dex', names)
            dex = zf.read('classes.dex')
            self.assertIn(b'BannerService', dex)
            self.assertIn(b'ScreenActivity', dex)


class TestGuiV13Timers(unittest.TestCase):
    def test_pause_and_power_timers_tick_and_cancel(self):
        fired = []
        fake = types.SimpleNamespace(
            pause_timer_at=None, pause_after_ep=False,
            power_timer_at=None, power_after_ep=False,
            _power_warned=False, _raw_status='',
            status=types.SimpleNamespace(set=lambda t: fired.append(('status', t))),
            _log=lambda t: fired.append(('log', t)),
            _fire_timed_pause=lambda: fired.append(('pause', True)),
            _trigger_timed_power_off=lambda: fired.append(('power', True)),
        )
        fake._timer_summary = lambda now=None: tvsync_gui.App._timer_summary(fake, now)
        fake._render_status = lambda now=None: tvsync_gui.App._render_status(fake, now)

        tvsync_gui.App.set_pause_timer(fake, minutes=10)
        self.assertIsNotNone(fake.pause_timer_at)
        self.assertIn('后暂停', fake._timer_summary())
        tvsync_gui.App._tick_timers(fake, now=fake.pause_timer_at + 0.1)
        self.assertIn(('pause', True), fired)
        self.assertIsNone(fake.pause_timer_at)

        tvsync_gui.App.set_power_timer(fake, minutes=1)
        t_target = fake.power_timer_at
        tvsync_gui.App._tick_timers(fake, now=t_target - 10)
        self.assertTrue(fake._power_warned)
        tvsync_gui.App._tick_timers(fake, now=t_target + 0.1)
        self.assertIn(('power', True), fired)

        tvsync_gui.App.set_pause_timer(fake, after_ep=True)
        self.assertEqual(tvsync.CURRENT['after_ep'], 'pause')
        tvsync_gui.App.cancel_pause_timer(fake)
        self.assertIsNone(tvsync.CURRENT['after_ep'])
        tvsync.CURRENT['after_ep'] = None


class TestTvConnector(unittest.TestCase):
    def test_device_info_uri_and_arp_parse(self):
        dev = tv_connector.TvDeviceInfo(
            ip='192.168.1.66',
            name='客厅海信',
            alias='主卧大屏',
            mac='aa-bb-cc-dd-ee-ff',
            manufacturer='Hisense',
            model='VIDAA TV',
            dlna_location='http://192.168.1.66:38400/MediaServer/rendererdevicedesc.xml',
            avt_url='http://192.168.1.66:38400/AVTransport/ctrl',
            key_port=7778,
        )
        self.assertEqual(dev.mac, 'AA:BB:CC:DD:EE:FF')
        uri = dev.to_connect_uri()
        self.assertTrue(uri.startswith('tvsync://tv?v=1&data='))
        parsed = tv_connector.parse_connect_uri(uri)
        self.assertEqual(parsed.ip, '192.168.1.66')
        self.assertEqual(parsed.mac, 'AA:BB:CC:DD:EE:FF')
        self.assertEqual(parsed.alias, '主卧大屏')
        self.assertEqual(parsed.key_port, 7778)

        parsed_ip = tv_connector.parse_connect_uri('192.168.10.22')
        self.assertEqual(parsed_ip.ip, '192.168.10.22')
        with self.assertRaises(ValueError):
            tv_connector.parse_connect_uri('not_an_ip')

        arp_txt = (
            '接口: 192.168.1.5 --- 0x6\n'
            '  Internet 地址         物理地址              类型\n'
            '  192.168.1.66          aa-bb-cc-dd-ee-ff     动态\n'
            '  224.0.0.22            01-00-5e-00-00-16     静态\n'
            '  192.168.1.255         ff-ff-ff-ff-ff-ff     静态\n'
            '  127.0.0.1             00-00-00-00-00-00     静态\n'
        )
        arp = tv_connector.parse_arp_output(arp_txt)
        self.assertEqual(arp, {'192.168.1.66': 'AA:BB:CC:DD:EE:FF'})

    def test_scan_mac_relocate_diagnose_and_bundle_paths(self):
        conn = tv_connector.TvConnector(adb_path=None)
        dlna_xml = (
            '<root><device><friendlyName>客厅电视</friendlyName>'
            '<manufacturer>Hisense</manufacturer><modelName>HZ65</modelName>'
            '<serviceList><service>'
            '<serviceType>urn:schemas-upnp-org:service:AVTransport:1</serviceType>'
            '<controlURL>/AVT</controlURL>'
            '</service></serviceList></device></root>'
        )
        with mock.patch.object(tv_connector, 'read_arp_table', return_value={
            '192.168.1.66': 'AA:BB:CC:DD:EE:FF',
            '192.168.1.99': '11:22:33:44:55:66',
        }), mock.patch.object(conn, '_ssdp_discover', return_value=[
            ('192.168.1.66', 'http://192.168.1.66:38400/desc.xml', 'ssdp'),
        ]), mock.patch.object(conn, '_probe_host_ports', side_effect=lambda ip, timeout=0.4: (
            {'ip': ip, 'open_ports': [5555, 7778], 'adb_open': True, 'key_port': 7778, 'latency_ms': 4.2}
            if ip == '192.168.1.66' else None
        )), mock.patch.object(tv_connector, '_fetch_text', return_value=dlna_xml), \
                mock.patch.object(tv_connector, '_tcp_probe', return_value=(True, 3.5)):
            found = conn.scan_lan(deep=False, enrich_adb=False)
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0].ip, '192.168.1.66')
            self.assertEqual(found[0].mac, 'AA:BB:CC:DD:EE:FF')
            self.assertEqual(found[0].key_port, 7778)
            diag = conn.diagnose(found[0])
            self.assertEqual(len(diag), 5)
            self.assertTrue(all(x['ok'] for x in diag[:3]))

            cfg = {}
            dev, cfg = conn.connect('192.168.1.66', cfg=cfg)
            self.assertEqual(cfg['last_tv_ip'], '192.168.1.66')
            self.assertIn('192.168.1.66', cfg['tv_profiles'])
            self.assertEqual(cfg['devices'][0]['ip'], '192.168.1.66')

        # 模拟路由器重分配 IP 后通过 MAC 找回新 IP
        with mock.patch.object(tv_connector, 'read_arp_table', return_value={'192.168.1.88': 'AA:BB:CC:DD:EE:FF'}):
            self.assertEqual(conn.resolve_ip_by_mac('aa:bb:cc:dd:ee:ff'), '192.168.1.88')

        # PyInstaller 冻结路径解析验证
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(sys, 'frozen', True, create=True), \
                    mock.patch.object(sys, '_MEIPASS', td, create=True), \
                    mock.patch.object(sys, 'executable', os.path.join(td, 'TVSync.exe')):
                self.assertTrue(tv_connector.is_frozen())
                self.assertEqual(tv_connector.bundle_dir(), os.path.abspath(td))
                self.assertEqual(tv_connector.app_dir(), os.path.abspath(td))


class TestDisplayTopology(unittest.TestCase):
    def test_virtual_name_and_topology_switch_restore(self):
        self.assertTrue(tvsync_display.is_virtual_adapter_name('IddSampleDriver Device HDR'))
        self.assertTrue(tvsync_display.is_virtual_adapter_name('Virtual Display Driver'))
        self.assertFalse(tvsync_display.is_virtual_adapter_name('NVIDIA GeForce RTX 4070'))

        m_pri = tvsync_display.MonitorInfo(0, 'DISPLAY1', 'Dell Primary', 0, 0, 1920, 1080, True, False)
        m_virt = tvsync_display.MonitorInfo(1, 'DISPLAY2', 'Virtual Display Driver', 1920, 0, 1920, 1080, False, True)

        # 单屏 + 未安装 VDD 时，extend 抛出 VddRequiredError
        ctrl_missing = tvsync_display.DisplayTopologyController(
            monitor_lister=lambda: [m_pri],
            vdd_detector=lambda _m=None: tvsync_display.VddStatus(False, False, hint='未安装 VDD'),
        )
        sel_dup = ctrl_missing.prepare_for_mode('duplicate')
        self.assertEqual(sel_dup.device_name, 'DISPLAY1')
        with self.assertRaises(tvsync_display.VddRequiredError):
            ctrl_missing.prepare_for_mode('extend')

        # 单屏 + 已装 VDD：extend 自动切换拓扑，并在 restore 时切回仅主屏
        state = {'mons': [m_pri], 'calls': []}

        def fake_apply(flag, switch_arg):
            state['calls'].append((flag, switch_arg))
            if switch_arg == '/extend':
                state['mons'] = [m_pri, m_virt]
            else:
                state['mons'] = [m_pri]
            return True

        ctrl_vdd = tvsync_display.DisplayTopologyController(
            monitor_lister=lambda: state['mons'],
            vdd_detector=lambda _m=None: tvsync_display.VddStatus(True, False, driver_name='Virtual Display Driver'),
            topology_applier=fake_apply,
        )
        target = ctrl_vdd.prepare_for_mode('extend')
        self.assertEqual(target.device_name, 'DISPLAY2')
        self.assertTrue(target.is_virtual)
        self.assertTrue(ctrl_vdd.restore())
        self.assertFalse(ctrl_vdd.restore())  # 幂等
        self.assertEqual(state['calls'][0][1], '/extend')
        self.assertEqual(state['calls'][1][1], '/internal')


class TestPcScreenCast(unittest.TestCase):
    def test_protocol_h264_splitter_cmd_and_audio_convert(self):
        hdr = tvsync_cast.pack_stream_header(1280, 720, flags=3, audio_rate=48000, audio_channels=2)
        self.assertEqual(len(hdr), 16)
        unpacked = tvsync_cast.unpack_stream_header(hdr)
        self.assertEqual(unpacked, {'version': 1, 'flags': 3, 'width': 1280, 'height': 720,
                                      'audio_rate': 48000, 'audio_channels': 2})

        pkt = tvsync_cast.pack_frame(tvsync_cast.FRAME_VIDEO, 123456, b'\x00\x00\x00\x01\x65AB')
        fh = tvsync_cast.unpack_frame_header(pkt[:13])
        self.assertEqual(fh, {'ftype': 1, 'pts_us': 123456, 'length': 7})

        splitter = tvsync_cast.H264AnnexBSplitter()
        stream = (
            b'\x00\x00\x01\x67SPSDATA'
            b'\x00\x00\x00\x01\x68PPS'
            b'\x00\x00\x01\x65IDRFRAME'
            b'\x00\x00\x00\x01\x41PFRAME'
        )
        aus = splitter.feed(stream) + splitter.flush()
        self.assertEqual(len(aus), 2)
        self.assertIn(b'\x00\x00\x00\x01\x67SPSDATA', aus[0])
        self.assertIn(b'\x00\x00\x00\x01\x68PPS', aus[0])
        self.assertIn(b'\x00\x00\x00\x01\x65IDRFRAME', aus[0])
        self.assertEqual(aus[1], b'\x00\x00\x00\x01\x41PFRAME')

        self.assertEqual(tvsync_cast.compute_cast_size(1921, 1081, 1280, 720), (1278, 720))
        mon = tvsync_display.MonitorInfo(1, 'DISPLAY2', 'VDD', 1920, 0, 1920, 1080, False, True)
        cmd, w, h, fps = tvsync_cast.build_video_ffmpeg_cmd('ffmpeg.exe', mon, preset='sharp')
        self.assertEqual((w, h, fps), (1920, 1080, 30))
        self.assertIn('1920', cmd)
        self.assertIn('1920x1080', cmd)

        # Float32 44.1kHz 单声道 -> 48kHz 立体声 S16LE
        import array as _arr
        src_f = _arr.array('f', [0.5] * 441)
        out_pcm = tvsync_cast.convert_audio_to_s16le_stereo_48k(src_f.tobytes(), 44100, 1, is_float=True, bits_per_sample=32)
        self.assertEqual(len(out_pcm), 480 * 2 * 2)

    def test_cast_session_loopback_end_to_end(self):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(('127.0.0.1', 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        received = bytearray()
        srv_done = threading.Event()

        def accept_loop():
            try:
                conn, _ = srv.accept()
                with conn:
                    while True:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        received.extend(chunk)
            finally:
                srv_done.set()

        t = threading.Thread(target=accept_loop, daemon=True)
        t.start()

        with tempfile.TemporaryDirectory() as td:
            fake_ff = os.path.join(td, 'ffmpeg.exe')
            with open(fake_ff, 'wb') as f:
                f.write(b'stub')

            audio_sent = threading.Event()

            class SlowVideoStdout:
                def __init__(self):
                    self._chunks = [
                        b'\x00\x00\x00\x01\x67SPS\x00\x00\x00\x01\x68PPS\x00\x00\x00\x01\x65IDR',
                        b'',
                    ]

                def read(self, _n):
                    if len(self._chunks) == 1:
                        audio_sent.wait(timeout=1.0)
                    return self._chunks.pop(0) if self._chunks else b''

            class FakeProc:
                def __init__(self):
                    self.stdout = SlowVideoStdout()

                def terminate(self):
                    pass

                def wait(self, timeout=None):
                    return 0

            class FakeAudio:
                def __init__(self, on_pcm, stop_event, on_warn=None):
                    self.on_pcm = on_pcm

                def run(self):
                    self.on_pcm(b'\x01\x02' * 100)
                    audio_sent.set()

            mon = tvsync_display.MonitorInfo(0, 'DISPLAY1', 'Primary', 0, 0, 1280, 720, True, False)
            topo = tvsync_display.DisplayTopologyController(monitor_lister=lambda: [mon])
            stop_calls = []

            sess = tvsync_cast.PcScreenCastSession(
                tv_ip='127.0.0.1',
                mode='duplicate',
                preset='smooth',
                audio_enabled=True,
                port=port,
                ffmpeg_path=fake_ff,
                topology=topo,
                ensure_companion_fn=lambda ip: f'{ip}:5555',
                start_receiver_fn=lambda ip, p, lbl: f'{ip}:{p}',
                stop_receiver_fn=lambda ip: stop_calls.append(ip),
                audio_capture_cls=FakeAudio,
            )
            sess.start(launch_proc_fn=lambda _cmd: FakeProc())
            sess.wait(timeout=3.0)
            sess.stop()
            srv_done.wait(timeout=3.0)
            srv.close()

        self.assertEqual(stop_calls, ['127.0.0.1'])
        hdr = tvsync_cast.unpack_stream_header(bytes(received[:16]))
        self.assertEqual((hdr['width'], hdr['height']), (1280, 720))
        # 验证至少收到视频帧与音频帧（或 STOP 帧）
        pos = 16
        ftypes = set()
        while pos + 13 <= len(received):
            fh = tvsync_cast.unpack_frame_header(bytes(received[pos:pos + 13]))
            pos += 13 + fh['length']
            ftypes.add(fh['ftype'])
        self.assertIn(tvsync_cast.FRAME_VIDEO, ftypes)
        self.assertIn(tvsync_cast.FRAME_AUDIO, ftypes)

    def test_h264_splitter_merges_multi_slice_frames(self):
        # 构造：1 帧 3-slice IDR + 1 帧 3-slice P + AUD + 1 帧单 slice P
        # 切片首字节为 NAL header (0x65 / 0x41)，第 2 字节最高位 0x80 表示 first_mb_in_slice == 0
        splitter = tvsync_cast.H264AnnexBSplitter()
        stream = (
            b'\x00\x00\x00\x01\x67SPS0'
            b'\x00\x00\x00\x01\x68PPS0'
            b'\x00\x00\x00\x01\x65\x88IDR_S1'
            b'\x00\x00\x00\x01\x65\x20IDR_S2'
            b'\x00\x00\x00\x01\x65\x10IDR_S3'
            b'\x00\x00\x00\x01\x41\x9aP1_S1'
            b'\x00\x00\x00\x01\x41\x20P1_S2'
            b'\x00\x00\x00\x01\x41\x10P1_S3'
            b'\x00\x00\x00\x01\x09\xf0'
            b'\x00\x00\x00\x01\x41\x88P2_S1'
        )
        aus = splitter.feed(stream) + splitter.flush()
        self.assertEqual(len(aus), 3)
        # IDR AU 内 SPS/PPS 仅前置一次，且包含全部 3 个 IDR 切片
        self.assertEqual(aus[0].count(b'\x00\x00\x00\x01\x67SPS0'), 1)
        self.assertEqual(aus[0].count(b'\x00\x00\x00\x01\x68PPS0'), 1)
        for tag in (b'IDR_S1', b'IDR_S2', b'IDR_S3'):
            self.assertIn(tag, aus[0])
        for tag in (b'P1_S1', b'P1_S2', b'P1_S3'):
            self.assertIn(tag, aus[1])
        self.assertIn(b'P2_S1', aus[2])

    def test_build_video_ffmpeg_cmd_single_slice_bt709(self):
        mon = tvsync_display.MonitorInfo(1, 'DISPLAY2', 'VDD', 0, 0, 2560, 1600, True, False)
        cmd, w, h, fps = tvsync_cast.build_video_ffmpeg_cmd('ffmpeg.exe', mon, preset='sharp', encoder='libx264')
        self.assertEqual((w, h, fps), (1728, 1080, 30))
        x264_idx = cmd.index('-x264-params')
        x264_val = cmd[x264_idx + 1]
        self.assertIn('sliced-threads=0', x264_val)
        self.assertIn('slices=1', x264_val)
        self.assertIn('repeat-headers=1', x264_val)
        self.assertEqual(cmd[cmd.index('-threads') + 1], '1')
        self.assertEqual(cmd[cmd.index('-g') + 1], str(fps))
        self.assertEqual(cmd[cmd.index('-colorspace') + 1], 'bt709')
        self.assertIn('out_color_matrix=bt709', cmd[cmd.index('-vf') + 1])

    def test_hevc_splitter_merges_multi_slice_and_prepends_vps_sps_pps(self):
        # HEVC NALU type = (byte0 >> 1) & 0x3F:
        # VPS=32 (0x40), SPS=33 (0x42), PPS=34 (0x44), AUD=35 (0x46), IDR_W_RADL=19 (0x26), TRAIL_R=1 (0x02)
        # byte2 最高位 0x80 表示 first_slice_segment_in_pic_flag == 1
        splitter = tvsync_cast.H264AnnexBSplitter(codec='hevc')
        stream = (
            b'\x00\x00\x00\x01\x40\x01VPS0'
            b'\x00\x00\x00\x01\x42\x01SPS0'
            b'\x00\x00\x00\x01\x44\x01PPS0'
            b'\x00\x00\x00\x01\x26\x01\x80IRAP_S1'
            b'\x00\x00\x00\x01\x26\x01\x00IRAP_S2'
            b'\x00\x00\x00\x01\x02\x01\x80P1_S1'
            b'\x00\x00\x00\x01\x02\x01\x00P1_S2'
            b'\x00\x00\x00\x01\x46\x01\x00'
            b'\x00\x00\x00\x01\x02\x01\x80P2_S1'
        )
        aus = splitter.feed(stream) + splitter.flush()
        self.assertEqual(len(aus), 3)
        self.assertEqual(aus[0].count(b'\x00\x00\x00\x01\x40\x01VPS0'), 1)
        self.assertEqual(aus[0].count(b'\x00\x00\x00\x01\x42\x01SPS0'), 1)
        self.assertEqual(aus[0].count(b'\x00\x00\x00\x01\x44\x01PPS0'), 1)
        self.assertIn(b'IRAP_S1', aus[0])
        self.assertIn(b'IRAP_S2', aus[0])
        self.assertIn(b'P1_S1', aus[1])
        self.assertIn(b'P1_S2', aus[1])
        self.assertIn(b'P2_S1', aus[2])

    def test_resolve_cast_pipeline_and_hw_commands(self):
        mon = tvsync_display.MonitorInfo(0, 'DISPLAY1', 'Primary', 0, 0, 3840, 2160, True, False)
        p_perf = tvsync_cast.resolve_cast_pipeline(
            'ffmpeg.exe', mon, preset='perf',
            probe_enc_fn=lambda enc: enc == 'h264_nvenc',
            probe_dda_fn=lambda: True,
        )
        self.assertEqual((p_perf['capture'], p_perf['encoder'], p_perf['codec']), ('ddagrab', 'h264_nvenc', 'h264'))
        cmd_p, w_p, h_p, fps_p = tvsync_cast.build_video_ffmpeg_cmd(
            'ffmpeg.exe', mon, preset='perf', capture=p_perf['capture'], encoder=p_perf['encoder']
        )
        self.assertEqual((w_p, h_p, fps_p), (1920, 1080, 60))
        self.assertIn('-filter_complex', cmd_p)
        self.assertIn('h264_nvenc', cmd_p)
        self.assertIn('high', cmd_p)

        # 极限 4K60 HEVC：有 hevc_nvenc 用 HEVC；无 HEVC 硬编时自动回落 H.264
        p_ultra = tvsync_cast.resolve_cast_pipeline(
            'ffmpeg.exe', mon, preset='ultra',
            probe_enc_fn=lambda enc: enc in ('hevc_nvenc', 'h264_nvenc'),
            probe_dda_fn=lambda: True,
        )
        self.assertEqual((p_ultra['encoder'], p_ultra['codec']), ('hevc_nvenc', 'hevc'))
        cmd_u, w_u, h_u, fps_u = tvsync_cast.build_video_ffmpeg_cmd(
            'ffmpeg.exe', mon, preset='ultra', capture=p_ultra['capture'], encoder=p_ultra['encoder']
        )
        self.assertEqual((w_u, h_u, fps_u), (3840, 2160, 60))
        self.assertEqual(cmd_u[cmd_u.index('-f') + 1], 'hevc')

        p_fallback = tvsync_cast.resolve_cast_pipeline(
            'ffmpeg.exe', mon, preset='ultra',
            probe_enc_fn=lambda enc: enc == 'h264_qsv',
            probe_dda_fn=lambda: False,
        )
        self.assertEqual((p_fallback['capture'], p_fallback['encoder'], p_fallback['codec']),
                         ('gdigrab', 'h264_qsv', 'h264'))

    def test_build_video_ffmpeg_cmd_amf_forces_periodic_keyframes(self):
        # AMD AMF 在 ultralowlatency 用法下不按 -g 周期出关键帧，命令里必须显式强制，否则电视端丢帧后无法自愈
        mon = tvsync_display.MonitorInfo(0, 'DISPLAY1', 'Primary', 0, 0, 1920, 1080, True, False)
        for encoder, preset in (('h264_amf', 'perf'), ('hevc_amf', 'ultra')):
            cmd, w, h, fps = tvsync_cast.build_video_ffmpeg_cmd(
                'ffmpeg.exe', mon, preset=preset, capture='ddagrab', encoder=encoder
            )
            idx = cmd.index('-force_key_frames')
            # 强制间隔（1 秒）要与 -g（fps 帧 = 1 秒）一致，且必须出现在输出之前
            self.assertEqual(cmd[idx + 1], 'expr:gte(t,n_forced*1)')
            self.assertEqual(cmd[cmd.index('-g') + 1], str(fps))
            self.assertLess(idx, len(cmd) - 3)


class TestGuiV15Redesign(unittest.TestCase):
    def test_three_sources_deck_mute_mirror_nav_and_timer_dots(self):
        if not tvsync_gui.HAVE_TK:
            self.skipTest('Tk unavailable')
        import tkinter as tk
        orig_out, orig_err = sys.stdout, sys.stderr
        try:
            root = tk.Tk()
        except tk.TclError as e:
            self.skipTest('Display unavailable: %s' % e)
        try:
            app = tvsync_gui.App(root, base_args=None, video=None)
            self.assertEqual([r.cget('text') for r in app.sources], ['投播', '电视镜像', '电脑投屏'])
            self.assertLessEqual(app.H_collapsed, round(560 * app.s))
            self.assertIn(app.mute_key, app.volume_keys)
            self.assertEqual(app.nav_btn.state(), 'disabled')

            # 仅开启电视镜像时解锁电视键，结束后自动锁回
            app.mirroring = True
            app.active_row = 1
            app._busy(True)
            self.assertEqual(app.nav_btn.state(), 'normal')
            app._vol = 35
            app._set_tv_muted(True)
            self.assertEqual(app.mute_key.cget('text'), '取消静音')
            self.assertEqual(app.mute_key.style, 'muted')
            app._set_tv_muted(False)
            self.assertEqual(app.mute_key.cget('text'), '静音')
            self.assertEqual(app.mute_key.style, 'pad')
            app.mirroring = False
            app.active_row = None
            app._busy(False)
            self.assertEqual(app.nav_btn.state(), 'disabled')

            # 定时暂停与定时关机指示点联动
            self.assertFalse(app.pause_key._dot_visible)
            self.assertFalse(app.power_key._dot_visible)
            app.set_pause_timer(minutes=15)
            app.set_power_timer(minutes=30)
            self.assertTrue(app.pause_key._dot_visible)
            self.assertTrue(app.power_key._dot_visible)
            app.cancel_pause_timer()
            app.cancel_power_timer()
            self.assertFalse(app.pause_key._dot_visible)
            self.assertFalse(app.power_key._dot_visible)

            # 主面板「性能」开关：不增加窗口高度，配置在标准与性能档间正常切换，运行中禁用
            orig_cfg = tvsync.CFG_PATH
            with tempfile.TemporaryDirectory() as td:
                tvsync.CFG_PATH = os.path.join(td, 'cfg.json')
                try:
                    tvsync.save_cfg({'cast_preset': 'smooth'})
                    app._sync_perf_btn()
                    self.assertEqual(app.perf_btn.cget('text'), '性能')
                    self.assertEqual(app.perf_btn.style, 'plain')
                    app.toggle_cast_perf()
                    self.assertEqual(app.perf_btn.style, 'perf')
                    self.assertEqual(tvsync.load_cfg().get('cast_preset'), 'perf')
                    app._busy(True)
                    self.assertEqual(app.perf_btn.state(), 'disabled')
                    app._busy(False)
                    self.assertEqual(app.perf_btn.state(), 'normal')
                    app.toggle_cast_perf()
                    self.assertEqual(app.perf_btn.style, 'plain')
                    self.assertEqual(tvsync.load_cfg().get('cast_preset'), 'smooth')
                finally:
                    tvsync.CFG_PATH = orig_cfg

            app.root.after_cancel(app._poll_id)
            app._stop_evt.set()
            app._mirror_keys.close(drain=False, timeout=0.5)
        finally:
            sys.stdout, sys.stderr = orig_out, orig_err
            try:
                root.destroy()
            except Exception:
                pass


if __name__ == '__main__':
    unittest.main()
