"""真实 mpv 小窗在运行中被强行关掉：同步循环不能崩溃。

    python sim_kill_real.py

推送式跟随：关掉小窗后循环继续跑到 exit_after；跟随模式：关掉小窗后循环立即返回。不碰真电视。
"""
import os
import subprocess
import sys
import threading
import time
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, '_tests'))
import sim  # noqa: E402
import tvsync  # noqa: E402

clip = sim.ensure_clip(30, ROOT + r'\_tests\sync-test.mp4')
results = []


def run_case(watch):
    tv = sim.FakeTV([])
    mpv = tvsync.Mpv()
    mpv.launch(None if watch else clip, (240, 135), True)
    assert mpv.connect(), 'mpv 启动失败'
    if not watch:
        tv.apply('Play')
    box = {}

    def worker():
        try:
            tvsync.follow(tv, mpv, 0.0, {}, types.SimpleNamespace(debug=False, exit_after=8), watch=watch)
            box['result'] = 'returned'
        except BaseException as e:  # noqa: B036 - 测试里什么异常都算失败
            box['result'] = 'raised %s: %s' % (type(e).__name__, e)

    t0 = time.monotonic()
    th = threading.Thread(target=worker, daemon=True)
    th.start()
    time.sleep(4.0)  # 等它稳定跟上一会儿
    pid = mpv.proc.pid
    subprocess.run(['taskkill', '/PID', str(pid), '/F'], capture_output=True)  # 模拟用户点小窗的关闭按钮
    th.join(timeout=15)
    took = time.monotonic() - t0
    results.append(('跟随模式：关掉小窗后循环马上结束' if watch else '推送模式：关掉小窗后循环继续工作到结束',
                    box.get('result') == 'returned' and (took < 6.5 if watch else 7.5 < took < 15)))


run_case(watch=False)
run_case(watch=True)
for label, ok in results:
    print('  [%s] %s' % ('通过' if ok else '失败', label))
print('总体: ' + ('全部通过' if all(ok for _, ok in results) else '有失败项'))
sys.exit(0 if all(ok for _, ok in results) else 1)
