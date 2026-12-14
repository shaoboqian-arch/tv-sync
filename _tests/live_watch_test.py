"""真机联调（跟随模式）：另一个"投屏方"（模拟手机）把测试片推给电视，tvsync 不带文件启动，应自动跟上。

    python live_watch_test.py

时间线：5 秒推第一集，20 秒推第二集（换片），32 秒投屏方停止，40 秒工具退出。
"""
import os
import sys
import threading
import time
import types
from xml.sax.saxutils import escape

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, '_tests'))
import sim  # noqa: E402
import tvsync  # noqa: E402

clip = sim.ensure_clip(60, os.path.join(ROOT, '_tests', 'sync-test-60.mp4'))
my_ip = tvsync.local_ip_for(os.environ.get('TVSYNC_TV_IP', '192.168.1.100'))
srv, port = tvsync.start_server(clip, 'video/mp4', my_ip, 8394)
url_a = 'http://%s:%d/media.mp4' % (my_ip, port)
url_b = url_a + '?next=1'  # 同一个文件的另一个地址，模拟"下一集"

tv = tvsync.find_tv(types.SimpleNamespace(tv=None), tvsync.load_cfg(), my_ip)
mpv = tvsync.Mpv()
mpv.launch(None, (320, 180), True)  # 空窗口待命
if not mpv.connect():
    sys.exit('mpv 启动失败')

t0 = time.monotonic()
calls, samples, stop = [], [], threading.Event()
_orig_avt = tvsync.TV.avt


def avt(self, action, args=''):  # 记录发给电视的每条控制指令，并标明是哪个线程发的
    ok, res, tm = _orig_avt(self, action, args)
    if action not in ('GetPositionInfo', 'GetTransportInfo'):
        calls.append((round(time.monotonic() - t0, 2), threading.current_thread().name, action, ok,
                      '' if ok else res))
    return ok, res, tm


tvsync.TV.avt = avt


def push(url, title):  # 模拟手机 App 的"投屏"
    meta = escape(
        '<DIDL-Lite xmlns="urn:schemas-upnp-org/metadata-1-0/DIDL-Lite/" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/" '
        'id="0" parentID="-1" restricted="1"><upnp:class>object.item.videoItem</upnp:class>'
        '<dc:title>%s</dc:title><res protocolInfo="http-get:*:video/mp4:*">%s</res></DIDL-Lite>'
        % (escape(title), escape(url)))
    tv.avt('SetAVTransportURI',
           '<CurrentURI>%s</CurrentURI><CurrentURIMetaData>%s</CurrentURIMetaData>' % (escape(url), meta))
    time.sleep(0.5)
    tv.avt('Play', '<Speed>1</Speed>')


def sender():
    start = time.monotonic()

    def at(sec):
        time.sleep(max(0, sec - (time.monotonic() - start)))

    at(5)
    print('\n[联调 t=5] 投屏方推送第一集', flush=True)
    push(url_a, '手机投屏 A')
    at(20)
    print('\n[联调 t=20] 投屏方推送第二集（换片）', flush=True)
    push(url_b, '手机投屏 B')
    at(32)
    print('\n[联调 t=32] 投屏方停止播放', flush=True)
    tv.avt('Stop')


def sampler():  # 同时记录电视上报的进度和小窗的位置
    while not stop.is_set():
        try:
            ok, xml, _ = _orig_avt(tv, 'GetPositionInfo')
            rel = tvsync.parse_hms(tvsync.tag(xml, 'RelTime')) if ok else None
            local, idle, path = mpv.get('time-pos'), mpv.get('idle-active'), mpv.get('path')
        except Exception:
            break
        samples.append((time.monotonic() - t0, rel, None if idle else local, path, tvsync.tag(xml, 'TrackURI')))
        time.sleep(0.15)


threading.Thread(target=sender, name='sender', daemon=True).start()
threading.Thread(target=sampler, name='sampler', daemon=True).start()
try:
    sys.argv = ['tvsync.py', '--console', '--debug', '--exit-after', '40']
    tvsync.main()
finally:
    stop.set()
    srv.shutdown()

short = lambda u: (u or '空闲').split('/media')[-1]  # noqa: E731
print('\n[联调] 小窗依次加载:', [short(p) for p in dict.fromkeys(s[3] for s in samples)])
print('[联调] 发给电视的控制指令（时刻, 线程, 动作, 成功）:')
for c in calls:
    print('   ', c)


def err(lo, hi):  # 电视进度按整秒上报，理想情况下 小窗 - (电视进度 + 0.5) 约为 0
    e = [l - (r + 0.5) for ts, r, l, _, _ in samples if lo <= ts <= hi and l is not None and r is not None]
    return (max(abs(x) for x in e), sum(e) / len(e), len(e)) if e else (float('inf'), 0.0, 0)


paths = list(dict.fromkeys(s[3] for s in samples))


def tracked(lo, hi):  # 只要求"没有持续漂移、没有大的瞬时偏差"
    mid = (lo + hi) / 2
    a, b = err(lo, mid), err(mid, hi)
    return abs(a[1]) < 0.6 and abs(b[1]) < 0.6 and abs(a[1] - b[1]) < 0.4 and max(a[0], b[0]) < 1.6


# 电视进度按整秒上报，"小窗 - (进度 + 0.5)" 本身就有 ±0.5 秒的锯齿；电视内部的上报延迟还会带来一个
# 远程测不出来的固定偏移。所以这里不检查绝对快慢（只能靠人眼，用 [ / ] 键微调），只检查是否跟住了。
checks = [
    ('投屏方推第一集后小窗自动加载了同一地址', url_a in paths),
    ('跟住了第一集（无漂移）', tracked(9, 19)),
    ('换片后自动加载了第二集的地址', url_b in paths and paths[-1] == url_b),
    ('跟住了第二集（无漂移）', tracked(24.5, 31)),
    ('工具自己没有向电视发过 Stop/Play/Seek',
     not any(c[2] in ('Stop', 'Play', 'Seek', 'Pause', 'SetAVTransportURI') and c[1] != 'sender' for c in calls)),
]
print('\n=== 跟随模式真机联调 ===')
for lo, hi, label in [(9, 19, '第一集 9-19s'), (24, 31, '第二集 24-31s')]:
    print('  偏差 %-18s 最大 %.2f  平均 %+.2f  样本 %d' % ((label,) + err(lo, hi)))
for label, ok in checks:
    print('  [%s] %s' % ('通过' if ok else '失败', label))
print('总体: ' + ('全部通过' if all(ok for _, ok in checks) else '有失败项'))
sys.exit(0 if all(ok for _, ok in checks) else 1)
