"""跟随模式 + 真实 mpv 小窗 + 假电视：验证真实播放器的加载/换片/清空/加载失败行为（不碰真电视）。"""
import os
import sys
import threading
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))
import sim  # noqa: E402
import tvsync  # noqa: E402

clip = sim.ensure_clip(30, HERE + r'\sync-test.mp4')
srv, port = tvsync.start_server(clip, 'video/mp4', '127.0.0.1', 8392)
url_a = 'http://127.0.0.1:%d/media.mp4' % port
url_b = url_a + '?next=1'  # 同一个文件的另一个地址，模拟"下一集"
url_bad = 'http://127.0.0.1:9/bad.mp4'
url_file = 'file:///storage/usb/x.mp4'

mpv = tvsync.Mpv()
mpv.launch(None, (320, 180), True)  # 空窗口待命
if not mpv.connect():
    sys.exit('mpv 启动失败')
tv = sim.FakeTV([(2, ('media', (url_a, '片名A', 5, 30))), (13, ('media', (url_b, '片名B', 20, 30))),
                 (21, ('media', (url_file, 'U盘', 0, 30))), (25, ('media', (url_bad, '打不开', 0, 30))),
                 (29, ('media', (url_a, '片名A', 3, 30)))])

RUN = 38.0
t0 = time.monotonic()
samples, stop = [], threading.Event()


def sampler():  # 同时记录小窗和"电视"的位置
    while not stop.is_set():
        try:
            local, paused, idle, path = (mpv.get('time-pos'), mpv.get('pause'), mpv.get('idle-active'), mpv.get('path'))
        except Exception:
            break
        samples.append((time.monotonic() - t0, tv.cur(), None if paused or idle else local, tv.playing, idle, path))
        time.sleep(0.1)


threading.Thread(target=sampler, daemon=True).start()
try:
    tvsync.follow(tv, mpv, 0.0, {}, types.SimpleNamespace(debug=True, exit_after=RUN), watch=True)
finally:
    stop.set()
    mpv.close()
    srv.shutdown()


def max_abs(lo, hi):
    return max((abs(l - t) for ts, t, l, p, _, _ in samples if lo <= ts <= hi and l is not None and p), default=float('inf'))


def idle_through(lo, hi):
    return all(i for ts, _, _, _, i, _ in samples if lo <= ts <= hi)


paths = []
for s in samples:  # 小窗依次加载过的地址（去重、保持顺序）
    if not paths or paths[-1] != s[5]:
        paths.append(s[5])
short = lambda p: (p or '空闲').rsplit('/', 1)[-1]  # noqa: E731

print('\n=== 跟随模式 + 真实 mpv 小窗 ===')
print('小窗依次加载:', [short(p) for p in paths])
for lo, hi, label in [(4, 12, '第一个内容 4-12s'), (15.5, 20.5, '第二个内容 15.5-20.5s'), (31, 37.5, '换回来后 31-37.5s')]:
    print('  真实偏差 %-22s 最大绝对 %.2f' % (label, max_abs(lo, hi)))
checks = [
    ('先空窗口待命，电视开播后加载第一个地址', paths[0] is None and url_a in paths[:3] and url_b in paths),
    ('自动跟上第一个内容', max_abs(4, 12) < 0.5),
    ('电视换内容后自动跟上第二个内容', max_abs(15.5, 20.5) < 0.5),
    ('U 盘内容：小窗清空', idle_through(21.6, 24.5)),
    ('打不开的地址：小窗保持空闲', idle_through(25.6, 28.5)),
    ('电视换回能打开的内容后再次跟上', max_abs(31, 37.5) < 0.5 and paths[-1] == url_a),
    ('跟随模式从不向电视发 Stop', not any(c[1] == 'Stop' for c in tv.calls)),
]
for label, ok in checks:
    print('  [%s] %s' % ('通过' if ok else '失败', label))
print('总体: ' + ('全部通过' if all(ok for _, ok in checks) else '有失败项'))
sys.exit(0 if all(ok for _, ok in checks) else 1)
