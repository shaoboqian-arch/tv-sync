"""用真实的 mpv 小窗 + 假电视跑主循环，验证真实播放器的行为（不碰真电视）。"""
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

sim.DURATION = 30.0  # 测试片长度
RUN = 36.0

mpv = tvsync.Mpv()
mpv.launch(sim.ensure_clip(30, HERE + r'\sync-test.mp4'), (480, 270), muted=True)
if not mpv.connect():
    sys.exit('mpv 启动失败')
tv = sim.FakeTV([(20, 'Pause'), (22.5, 'Play')])  # 小窗就绪后再让"电视"起播，时间线才对得上
tv.apply('Play')  # 真实流程里 main() 先推送并 Play

t0 = time.monotonic()


def user():  # 模拟用户在小窗上的操作：暂停、继续、前进 10 秒
    time.sleep(5)
    mpv.set('pause', True)
    time.sleep(3)
    mpv.set('pause', False)
    time.sleep(4)
    mpv.seek(mpv.get('time-pos') + 10)


samples, stop = [], threading.Event()


def sampler():  # 同时记录小窗和"电视"的真实位置
    while not stop.is_set():
        try:
            local, paused = mpv.get('time-pos'), mpv.get('pause')
        except Exception:
            break
        samples.append((time.monotonic() - t0, tv.cur(), None if paused else local, tv.playing, tv.state))
        time.sleep(0.1)


threading.Thread(target=user, daemon=True).start()
threading.Thread(target=sampler, daemon=True).start()
try:
    tvsync.follow(tv, mpv, 0.0, {}, types.SimpleNamespace(debug=True, exit_after=RUN))
except Exception:
    import traceback
    traceback.print_exc()
finally:
    stop.set()
    mpv.close()

print('\n=== 真实 mpv 小窗 + 假电视 ===')
print('电视收到的指令:', tv.calls)
for lo, hi, label in [(2, 5, '稳定跟播 2-5s'), (9.5, 12, '小窗继续后 9.5-12s'),
                      (15, 20, '小窗跳转后 15-20s'), (24.5, 28, '电视暂停恢复后 24.5-28s')]:
    print('  真实偏差 %-22s %s' % (label, sim.true_error(samples, lo, hi)))
after = [s for s in samples if s[0] > 13 and s[2] is not None]
tail = [s for s in samples if s[0] > RUN - 1]
checks = [
    ('小窗暂停被转发到电视', any(c[1] == 'Pause' and 4.9 <= c[0] <= 6 for c in tv.calls)),
    ('小窗继续被转发到电视', any(c[1] == 'Play' and 7.9 <= c[0] <= 10.5 for c in tv.calls)),
    ('小窗跳转被转发到电视', any(c[1] == 'Seek' and 11.9 <= c[0] <= 13.5 for c in tv.calls)),
    ('小窗跳转后没有被拉回旧位置', bool(after) and all(s[2] > 18 for s in after)),
    ('电视暂停期间小窗定格', sim.paused_through(samples, 20.6, 22.4)),
    ('播完后电视为 STOPPED、小窗停在片尾', bool(tail) and all(s[4] == 'STOPPED' for s in tail[-5:])
     and all(s[2] is None for s in tail[-5:])),
]
for label, ok in checks:
    print('  [%s] %s' % ('通过' if ok else '失败', label))
print('总体: ' + ('全部通过' if all(ok for _, ok in checks) else '有失败项'))
sys.exit(0 if all(ok for _, ok in checks) else 1)
