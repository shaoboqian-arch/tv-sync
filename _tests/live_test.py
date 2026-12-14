"""真机联调：真实电视 + 真实 mpv 小窗，走 tvsync.main() 的完整流程，并按脚本模拟用户操作。"""
import os
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, '_tests'))
import sim  # noqa: E402
import tvsync  # noqa: E402

t0 = time.monotonic()
calls, box = [], {}

_orig_avt = tvsync.TV.avt


def avt(self, action, args=''):  # 记录发给电视的每条控制指令
    t = time.monotonic()
    ok, res, tm = _orig_avt(self, action, args)
    if action not in ('GetPositionInfo', 'GetTransportInfo'):
        calls.append((round(t - t0, 2), round(time.monotonic() - t, 2), action, ok, '' if ok else res))
    return ok, res, tm


tvsync.TV.avt = avt
_orig_connect = tvsync.Mpv.connect


def connect(self, timeout=15):
    ok = _orig_connect(self, timeout)
    if ok:
        box['mpv'] = self
    return ok


tvsync.Mpv.connect = connect
_orig_follow = tvsync.follow


def follow(tv, mpv, offset, cfg, args):
    box['tv'] = tv
    box['mpv'] = mpv
    print('\n[联调] follow 开始')
    return _orig_follow(tv, mpv, offset, cfg, args)


tvsync.follow = follow


def script():
    while 'tv' not in box:
        time.sleep(0.05)
    start = time.monotonic()

    def at(sec):
        time.sleep(max(0, sec - (time.monotonic() - start)))

    at(6)
    box['mpv'].set('pause', True)
    print('\n[联调 t=6] 用户在小窗按暂停')
    at(9)
    box['mpv'].set('pause', False)
    print('\n[联调 t=9] 用户在小窗按继续')
    at(14)
    m = box['mpv']
    m.seek(m.get('time-pos') + 20)
    print('\n[联调 t=14] 用户在小窗拖进度条 +20 秒')
    at(22)
    box['tv'].avt('Pause')
    print('\n[联调 t=22] 遥控器在电视端暂停')
    at(24.5)
    box['tv'].avt('Play', '<Speed>1</Speed>')
    print('\n[联调 t=24.5] 遥控器在电视端继续')


threading.Thread(target=script, daemon=True).start()
sys.argv = ['tvsync.py', sim.ensure_clip(60, ROOT + r'\_tests\sync-test-60.mp4'),
            '--console', '--debug', '--exit-after', '40']
try:
    tvsync.main()
finally:
    print('\n[联调] 发给电视的控制指令（时刻, 耗时, 动作, 成功, 错误）:')
    for c in calls:
        print('   ', c)
