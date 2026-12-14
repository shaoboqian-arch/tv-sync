"""离线仿真：用假的电视和假的小窗按真实时间跑 tvsync.follow，验证跟随/转发逻辑，不碰真电视。

    python sim.py               推送模式 3 个场景 + 跟随模式 2 个场景
    python sim.py --watch-only  只跑跟随模式
    python sim.py --stress      加大慢响应的比例和幅度
    python sim.py --dump        打印各场景的调试行
"""
import contextlib
import io
import os
import random
import re
import subprocess
import sys
import threading
import time
import types
from xml.sax.saxutils import escape

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import tvsync  # noqa: E402

DURATION = 120.0
RUN = 32.0
DUMP = '--dump' in sys.argv
STRESS = '--stress' in sys.argv
WATCH_ONLY = '--watch-only' in sys.argv

URIA = 'http://cdn.example/a.mp4'
URIB = 'http://cdn.example/b.mp4'
URIBAD = 'http://cdn.example/bad.mp4'
URIFILE = 'file:///storage/usb/x.mp4'
URILIVE = 'http://cdn.example/live.m3u8'


def ensure_clip(seconds, path):
    """生成带秒数计数器和轻微测试音的测试片（不存在时）。"""
    if not os.path.isfile(path):
        subprocess.run([
            os.path.join(ROOT, 'mpv', 'mpv.com'), '--no-config', '--msg-level=all=error', '--o=' + path,
            '--of=mp4', '--ovc=libx264', '--ovcopts=crf=26,preset=veryfast', '--oac=aac',
            '--length=%d' % seconds, 'av://lavfi:testsrc2=s=1280x720:r=30',
            '--audio-file=av://lavfi:aevalsrc=0.05*sin(2*PI*440*t):s=48000'], check=True)
    return path


class FakeTV:
    """按真实时间走的假电视：进度整秒上报，偶发慢响应，跳转后要缓冲 1.5 秒。

    脚本事件：'Pause'/'Play'/'Stop'/'Stall'；('media', (地址, 标题, 起始秒, 时长)) 模拟别的设备投屏新内容；
    ('live', 地址) 模拟直播流。
    """

    def __init__(self, script):
        self.script = sorted(script, key=lambda e: e[0])
        self.pos, self.playing, self.state = 0.0, False, 'NO_MEDIA_PRESENT'
        self.anchor = self.t0 = time.monotonic()
        self.until = self.pending_seek = None
        self.report_target_immediately = True
        self.calls = []
        self.uri = self.title = ''
        self.duration = DURATION

    def now(self):
        return time.monotonic() - self.t0

    def cur(self):
        p = self.pos + (time.monotonic() - self.anchor) if self.playing else self.pos
        limit = DURATION if self.duration is None else self.duration
        if self.playing and p >= limit:
            self.pos, self.playing, self.state = float(limit), False, 'STOPPED'
            return float(limit)
        return p

    def apply(self, action):
        if isinstance(action, tuple):
            kind, payload = action
            if kind == 'media':
                self.uri, self.title, self.duration = payload[0], payload[1], payload[3]
                self.pos = self.cur()
                self.state, self.playing = 'TRANSITIONING', False
                self.until, self.pending_seek = time.monotonic() + 0.8, float(payload[2])
                if self.report_target_immediately:
                    self.pos = float(payload[2])
                return
            self.uri, self.title, self.duration, self.pos = payload, 'live', None, 0.0
            action = 'Play'
        if action == 'Play':
            self.anchor = time.monotonic()
            self.playing, self.state, self.until = True, 'PLAYING', None
        elif action == 'Pause':
            self.pos = self.cur()
            self.playing, self.state = False, 'PAUSED_PLAYBACK'
        elif action == 'Stall':  # 卡顿：缓冲中，进度不走
            self.pos = self.cur()
            self.playing, self.state = False, 'TRANSITIONING'
        elif action == 'Stop':
            self.pos, self.playing, self.state = 0.0, False, 'STOPPED'

    def tick(self):
        while self.script and self.now() >= self.script[0][0]:
            self.apply(self.script.pop(0)[1])
        if self.until and time.monotonic() >= self.until:
            self.pos = self.pending_seek
            self.apply('Play')

    def seek(self, sec):
        return self.avt('Seek', '<Unit>REL_TIME</Unit><Target>%s</Target>' % tvsync.hms(sec))

    def avt(self, action, args=''):
        t0 = time.monotonic()
        self.tick()
        delay = random.uniform(0.012, 0.04)
        if action == 'GetPositionInfo' and random.random() < (0.3 if STRESS else 0.08):
            delay += random.uniform(0.2, 0.7 if STRESS else 0.45)  # 模拟偶发慢响应
        time.sleep(delay)
        if action == 'GetPositionInfo':
            xml = ('<TrackDuration>%s</TrackDuration><TrackURI>%s</TrackURI><TrackMetaData>%s</TrackMetaData>'
                   '<RelTime>%s</RelTime>' % (
                       tvsync.hms(self.duration) if self.duration else 'NOT_IMPLEMENTED', self.uri,
                       escape('<DIDL-Lite><dc:title>%s</dc:title></DIDL-Lite>' % self.title),
                       tvsync.hms(int(self.cur()))))
        elif action == 'GetTransportInfo':
            xml = '<CurrentTransportState>%s</CurrentTransportState>' % self.state
        else:
            m = re.search(r'<Target>(.*?)</Target>', args)
            self.calls.append((round(self.now(), 2), action, m[1] if m else ''))
            if action == 'Seek':
                self.pos = self.cur()
                self.state, self.playing = 'TRANSITIONING', False
                self.until, self.pending_seek = time.monotonic() + 1.5, tvsync.parse_hms(m[1])
                if self.report_target_immediately:
                    self.pos = self.pending_seek
            else:
                self.apply(action)
            xml = '<ok/>'
        return True, xml, t0 + (time.monotonic() - t0) / 2


class FakeMpv:
    """假小窗：按真实时间走，按脚本模拟用户在小窗里的操作；idle=True 时模拟空窗口待命。"""

    def __init__(self, script, tv, idle=False):
        self.script, self.tv = sorted(script), tv
        self.pos, self.speed, self.pause, self.eof = 0.0, 1.0, True, False
        self.anchor = self.t0 = time.monotonic()
        self.alive = True
        self.seeks, self.events, self.samples, self.loads = [], [], [], []
        self.idle, self.loaded, self.limit = idle, None, DURATION

    def now(self):
        return time.monotonic() - self.t0

    def cur(self):
        return self.pos + (0.0 if self.pause else (time.monotonic() - self.anchor) * self.speed)

    def _set(self, pos=None, pause=None, speed=None):
        c = self.cur()
        self.pos = c if pos is None else pos
        self.pause = self.pause if pause is None else pause
        self.speed = self.speed if speed is None else speed
        self.anchor = time.monotonic()

    def _script(self):
        while self.script and self.now() >= self.script[0][0]:
            kind, arg = self.script.pop(0)[1]
            if kind == 'user_pause':
                self._set(pause=True)
            elif kind == 'user_resume':
                self._set(pause=False)
            elif kind == 'user_seek':
                self._set(pos=self.cur() + arg)
            self.events.append((round(self.now(), 2), kind, arg))

    def get(self, prop):
        self._script()
        if self.idle:
            return {'time-pos': None, 'pause': False, 'eof-reached': False, 'idle-active': True}[prop]
        c = self.cur()
        if c >= self.limit:  # 时长取小窗自己加载的那个内容，不随电视换片而变
            self._set(pos=self.limit, pause=True)
            self.eof, c = True, self.limit
        if prop == 'time-pos':
            self.samples.append((self.now(), self.tv.cur(), c if not self.pause else None,
                                 self.tv.playing, self.tv.state))
        return {'time-pos': c, 'pause': self.pause, 'eof-reached': self.eof, 'idle-active': False}[prop]

    def set(self, prop, val):
        self._set(**{prop: val})

    def seek(self, sec):
        self._set(pos=sec)
        self.seeks.append((round(self.now(), 2), round(sec, 2)))

    def set_speed(self, v):
        if abs(v - self.speed) > 1e-3:
            self._set(speed=v)

    def load(self, uri):  # 地址里带 "bad" 的模拟打不开：回到空闲状态
        self.loads.append((round(self.now(), 2), uri))
        if 'bad' in uri:
            self.idle, self.loaded = True, None
            return
        self.idle, self.loaded = False, uri
        self.limit = (self.tv.duration or DURATION) if self.tv.uri == uri else DURATION
        self._set(pos=0.0, pause=True, speed=1.0)
        self.eof = False

    def stop(self):
        self.idle, self.loaded = True, None

    def call(self, cmd, timeout=2.0):
        return None

    def running(self):
        return self.alive

    def close(self):
        self.alive = False


def true_errs(samples, lo, hi):
    """两边都在播放时的真实偏差（小窗 - 电视）。"""
    return [l - t for ts, t, l, tv_playing, _ in samples
            if lo <= ts <= hi and l is not None and tv_playing and 0 <= t < DURATION * 10]


def max_abs(samples, lo, hi):
    errs = true_errs(samples, lo, hi)
    return max((abs(e) for e in errs), default=float('inf'))


def true_error(samples, lo, hi):
    errs = true_errs(samples, lo, hi)
    if not errs:
        return '无样本'
    return 'n=%d  平均 %+.2f  最大绝对 %.2f' % (len(errs), sum(errs) / len(errs), max(abs(e) for e in errs))


def paused_through(samples, lo, hi):
    return all(s[2] is None for s in samples if lo <= s[0] <= hi)


def idle_through(samples, lo, hi):
    return all(s[2] is None for s in samples if lo <= s[0] <= hi)


def run(name, tv_script, report_target_immediately, extra, watch=False, run_for=RUN, windows=None,
        mpv_script=None):
    random.seed(11)
    tv = FakeTV(tv_script)
    tv.report_target_immediately = report_target_immediately
    script = mpv_script if mpv_script is not None else (
        [] if watch else [(5, ('user_pause', None)), (8, ('user_resume', None)), (12, ('user_seek', 60.0))])
    mpv = FakeMpv(script, tv, idle=watch)
    if not watch:
        tv.apply('Play')  # 真实流程里 main() 先推送并 Play
    captured = io.StringIO()
    with contextlib.redirect_stdout(captured):
        tvsync.follow(tv, mpv, 0.0, {}, types.SimpleNamespace(debug=True, exit_after=run_for), watch=watch)
    if DUMP:
        print('\n'.join(l for l in captured.getvalue().splitlines() if 'debug]' in l or '跟上电视' in l
                        or '读不到' in l or '打不开' in l))
    print('\n=== %s ===' % name)
    print('电视收到的指令:', tv.calls)
    if watch:
        print('小窗加载记录:  ', mpv.loads)
    print('小窗跳转记录:  ', mpv.seeks)
    for lo, hi, label in (windows if windows is not None else
                          [(2, 5, '稳定跟播 2-5s'), (8.5, 12, '小窗继续后 8.5-12s'),
                           (15, 20, '小窗跳转后 15-20s'), (24.5, 32, '电视暂停恢复后 24.5-32s')]):
        print('  真实偏差 %-22s %s' % (label, true_error(mpv.samples, lo, hi)))
    checks = extra(tv, mpv)
    for label, ok in checks:
        print('  [%s] %s' % ('通过' if ok else '失败', label))
    return all(ok for _, ok in checks)


def pause_checks(tv, mpv):
    after = [s for s in mpv.samples if s[0] > 13 and s[2] is not None]
    return [
        ('小窗暂停被转发到电视', any(c[1] == 'Pause' and 4.9 <= c[0] <= 6 for c in tv.calls)),
        ('小窗继续被转发到电视', any(c[1] == 'Play' and 7.9 <= c[0] <= 10.5 for c in tv.calls)),
        ('小窗跳转被转发到电视', any(c[1] == 'Seek' and 11.9 <= c[0] <= 13.5 for c in tv.calls)),
        ('等电视跳转期间小窗定格', paused_through(mpv.samples, 12.3, 13.3)),
        ('小窗跳转后没有被拉回旧位置', bool(after) and all(s[2] > 60 for s in after)),
        ('稳定段没有跳转风暴', sum(1 for a, b in mpv.seeks if 15 <= a <= 20) <= 1),
        ('电视暂停期间小窗跟着定格', paused_through(mpv.samples, 20.6, 22.5)),
        ('定格没有误发给电视', not any(c[1] in ('Pause', 'Play') and c[0] > 19 for c in tv.calls)),
    ]


def stall_checks(tv, mpv):
    after = [s for s in mpv.samples if s[0] > 13 and s[2] is not None]
    return [
        ('小窗暂停被转发到电视', any(c[1] == 'Pause' and 4.9 <= c[0] <= 6 for c in tv.calls)),
        ('小窗跳转被转发到电视', any(c[1] == 'Seek' and 11.9 <= c[0] <= 13.5 for c in tv.calls)),
        ('小窗跳转后没有被拉回旧位置', bool(after) and all(s[2] > 60 for s in after)),
        # 电视 22.0s 已恢复播放，下一整秒约 22.6s 上报，原 22.9s 越过了恢复时刻
        ('电视卡顿时小窗跟着定格', any(21.8 <= s[0] <= 22.3 for s in mpv.samples) and paused_through(mpv.samples, 21.8, 22.3)),
        ('电视恢复后小窗继续播放', any(s[2] is not None for s in mpv.samples if s[0] > 24)),
        ('定格没有误发给电视', not any(c[1] in ('Pause', 'Play') and c[0] > 19 for c in tv.calls)),
    ]


WATCH_VOD = [(2, ('media', (URIA, '片名A', 0, 120))), (12, ('media', (URIB, '片名B', 300, 600))),
             (20, ('media', (URIFILE, 'U盘', 0, 100))), (24, ('media', (URIBAD, '打不开', 0, 100))),
             (28, ('media', (URIA, '片名A', 10, 120)))]
WATCH_LIVE = [(2, ('live', URILIVE))]


def watch_vod_checks(tv, mpv):
    s = mpv.samples
    return [
        ('按顺序加载了电脑能打开的地址', [u for _, u in mpv.loads] == [URIA, URIB, URIBAD, URIA]),
        ('电视开始播放之前不加载', bool(mpv.loads) and mpv.loads[0][0] >= 2),
        ('自动跟上第一个内容', max_abs(s, 5, 11) < 0.4),
        ('电视换内容后自动跟上第二个内容', max_abs(s, 15, 19) < 0.4
         and all(l > 290 for ts, _, l, p, _ in s if 15 <= ts <= 19 and l is not None and p)),
        ('U 盘内容：小窗清空，且不被拖到新进度', idle_through(s, 20.6, 23.5)
         and not [x for x in mpv.seeks if 20 <= x[0] <= 28]),
        ('打不开的地址：小窗保持空闲', idle_through(s, 24.6, 27.5)),
        ('电视换回能打开的内容后再次跟上', max_abs(s, 29.5, 36.5) < 0.4),
        ('跟随模式从不向电视发 Stop', not any(c[1] == 'Stop' for c in tv.calls)),
    ]


def watch_live_checks(tv, mpv):
    playing = [l for ts, _, l, p, _ in mpv.samples if ts > 4.5 and l is not None and p]
    return [
        ('加载了直播地址', [u for _, u in mpv.loads] == [URILIVE]),
        ('直播小窗直接播放', bool(playing) and min(playing) > 0),
        ('直播不做进度对齐', not mpv.seeks),
        ('跟随模式从不向电视发 Stop', not any(c[1] == 'Stop' for c in tv.calls)),
    ]


def seek_after_align_checks(tv, mpv):
    """电视卡顿后小窗刚重新对齐，用户马上在小窗里拖进度条：必须转发给电视，不能被撤销。"""
    forwarded = [c[2] for c in tv.calls if c[1] == 'Seek' and 12.8 <= c[0] <= 14.5]
    undone = [s for s in mpv.seeks if s[0] > 12.9 and s[1] < 60]  # 对齐之后又被拉回旧位置的跳转
    return [
        ('对齐后 1 秒内的用户跳转也被转发到电视',
         bool(forwarded) and 68 <= (tvsync.parse_hms(forwarded[0]) or -1) <= 74),
        ('这次跳转没有被工具撤销',
         not undone and all(s[2] > 60 for s in mpv.samples if s[0] > 13.2 and s[2] is not None)),
        ('之后正常跟在新位置', max_abs(mpv.samples, 16, 20) < 0.5),
    ]


def seek_paused_checks(tv, mpv):
    """小窗暂停状态下拖进度条：也要转发给电视，并跟到新位置。"""
    forwarded = [c[2] for c in tv.calls if c[1] == 'Seek' and 7.9 <= c[0] <= 9.5]
    return [
        ('暂停状态下的跳转被转发到电视', bool(forwarded) and 62 <= (tvsync.parse_hms(forwarded[0]) or -1) <= 68),
        ('之后跟在新位置', max_abs(mpv.samples, 12, 16) < 0.5
         and all(s[2] > 60 for s in mpv.samples if s[0] > 9 and s[2] is not None)),
    ]


def run_volume_test():
    """音量/静音按键发给电视的指令序列（假电视，不联网）。

    现在音量和静音都走电视的"按键"通道：每按一下音量键发 5 个真实按键，静音键发 1 个 KEY_MUTE。
    """
    class FakeVolTV(FakeTV):
        real_muted, audio = False, None

        def __init__(self):
            super().__init__([])
            self.keys = []

        def press_key(self, key, times=1):  # 记下每一次按键
            self.keys.extend([key] * times)
            return True

        def volume_state(self):  # 调试口没开：读不到真实音量
            return None, self.real_muted

        toggle_mute = tvsync.TV.toggle_mute
        volume_step = tvsync.TV.volume_step

    tv, mpv = FakeVolTV(), FakeMpv([], FakeVolTV())
    tv.apply('Play')
    box = {}

    def worker():
        try:
            tvsync.follow(tv, mpv, 0.0, {}, types.SimpleNamespace(debug=False, exit_after=0), watch=False)
        except BaseException as e:
            box['error'] = repr(e)

    th = threading.Thread(target=worker, daemon=True)
    th.start()
    time.sleep(2.0)
    for key in ['M', 'UP', 'UP', 'DOWN'] + ['DOWN'] * 30 + ['M', 'M', 'LEFT', 'RIGHT', ' ', 'r']:
        tvsync.CMDS.put(key)
        time.sleep(0.25)
    tvsync.CMDS.put('q')
    th.join(timeout=10)
    keys = tv.keys
    vol_up = [i for i, k in enumerate(keys) if k == 'KEY_VOLUMEUP']
    checks = [
        ('worker ended cleanly without exception', 'error' not in box and not th.is_alive()),
        ('静音键：发一个 KEY_MUTE', keys[0] == 'KEY_MUTE'),
        ('音量＋：每按一下发 5 个 KEY_VOLUMEUP，连按两下共 10 个', keys[1:11] == ['KEY_VOLUMEUP'] * 10),
        ('音量－：每按一下发 5 个 KEY_VOLUMEDOWN', keys[11:] == ['KEY_VOLUMEDOWN'] * 155 + ['KEY_MUTE'] * 2),
        ('音量－在 0 处不会少发：31 下共 155 个', keys.count('KEY_VOLUMEDOWN') == 155),
        ('没有残留对旧接口的调用', not hasattr(tvsync.TV, 'get_volume')),
    ]
    print()
    print('=== 场景 H：音量与静音按键（指令序列） ===')
    print('按键总数 %d：KEY_MUTE %d，KEY_VOLUMEUP %d，KEY_VOLUMEDOWN %d' % (
        len(keys), keys.count('KEY_MUTE'), keys.count('KEY_VOLUMEUP'), keys.count('KEY_VOLUMEDOWN')))
    for label, ok in checks:
        print('  [%s] %s' % ('通过' if ok else '失败', label))
    return all(ok for _, ok in checks)


# 镜像工具的替身：开一个窗口，再开一个继承了自己输出管道的子进程（scrcpy 就是这样维持与电视的连接的）。
# "讲理"的替身收到关窗口的请求后，先结束自己的子进程再退出；"赖着"的替身不理会。
STANDIN = '''
import subprocess, sys, tkinter as tk
mode, life = sys.argv[1], float(sys.argv[2])
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], stdout=sys.stdout)
print('CHILD', child.pid, flush=True)
root = tk.Tk()
root.title('mirror stand-in')
root.geometry('200x100+0+0')


def bye():
    if mode == 'stubborn':
        return
    child.terminate()
    child.wait()
    root.destroy()


root.protocol('WM_DELETE_WINDOW', bye)
root.after(int(life * 1000), root.destroy)
root.mainloop()
child.terminate()
'''


def run_mirror_stop_test():
    """结束镜像的办法：请它自己关窗口，不行再连子进程一起强制结束（用替身，不开真镜像）。"""
    import ctypes
    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.restype = ctypes.c_void_p

    def running(pid):
        """某个进程号还活着没有。"""
        h = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not h:
            return False
        try:
            return kernel32.WaitForSingleObject(ctypes.c_void_p(h), 0) != 0  # 0 = WAIT_OBJECT_0：已退出
        finally:
            kernel32.CloseHandle(ctypes.c_void_p(h))

    def start(mode):
        proc = subprocess.Popen([sys.executable, '-c', STANDIN, mode, '40'], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=tvsync.NO_WINDOW)
        box = {}

        def read():
            for raw in iter(proc.stdout.readline, b''):
                if raw.startswith(b'CHILD'):
                    box['child'] = int(raw.split()[1])
            box['eof'] = True  # 输出管道关了：界面靠这个知道镜像结束了

        threading.Thread(target=read, daemon=True).start()
        deadline = time.monotonic() + 15
        while 'child' not in box and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.1)
        time.sleep(1.0)  # 等窗口真的显示出来
        return proc, box

    def settled(box, seconds=4):
        """输出管道关了、替身的子进程也退了，才算收干净。"""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline and ('eof' not in box or running(box['child'])):
            time.sleep(0.1)
        return 'eof' in box and not running(box['child'])

    checks = []
    proc, box = start('polite')
    t0 = time.monotonic()
    tvsync.close_mirror(proc)
    checks += [
        ('讲理的替身：被请去自己退出（退出码 0，不是被强杀的）', proc.poll() is not None and proc.returncode == 0),
        ('讲理的替身：8 秒内结束', time.monotonic() - t0 < 8),
        ('讲理的替身：输出管道关闭、它的子进程也退了', settled(box)),
    ]
    proc, box = start('stubborn')
    tvsync.close_mirror(proc, timeout=1.5)
    checks += [
        ('赖着的替身：超时后被强制结束', proc.poll() is not None),
        ('赖着的替身：连它的子进程一起结束，输出管道关闭', settled(box)),
    ]
    t0 = time.monotonic()
    tvsync.close_mirror(proc)  # 已经结束的进程：立刻返回，不会等
    checks += [
        ('对已经结束的进程调用不会等', time.monotonic() - t0 < 1),
        ('本进程没有可见窗口时，不会误发关闭消息', tvsync.close_window(os.getpid()) == 0),
    ]
    cmd = tvsync.mirror_command('192.168.1.8', (480, 270))
    checks += [
        ('镜像窗口是能拖动、能关的普通小窗（不再无边框）', '--window-borderless' not in cmd
         and '--window-title=电视屏幕镜像' in cmd),
        ('镜像仍然只读、无声', '--no-control' in cmd and '--no-audio' in cmd),
    ]
    print()
    print('=== 场景 I：结束镜像（替身） ===')
    for label, ok in checks:
        print('  [%s] %s' % ('通过' if ok else '失败', label))
    return all(ok for _, ok in checks)


def main():
    only = next((a.split('=', 1)[1] for a in sys.argv if a.startswith('--only=')), None)
    on = lambda k: only in (None, k)  # noqa: E731
    results = []
    if on('A'):
        results.append(run('场景 A：电视跳转后立即上报新进度', [(20, 'Pause'), (22.5, 'Play')], True, pause_checks))
    if on('B'):
        results.append(run('场景 B：电视跳转后缓冲期间仍上报旧进度', [(20, 'Pause'), (22.5, 'Play')], False,
                           pause_checks))
    if on('C'):
        results.append(run('场景 C：电视中途卡顿 2 秒后恢复', [(20, 'Stall'), (22, 'Play')], False, stall_checks))
    if on('F'):
        results.append(run('场景 F：刚重新对齐后马上拖进度条', [(10, 'Stall'), (11.5, 'Play')], True,
                           seek_after_align_checks, run_for=20, windows=[(16, 20, '新位置 16-20s')],
                           mpv_script=[(12.9, ('user_seek', 60.0))]))
    if on('G'):
        results.append(run('场景 G：暂停状态下拖进度条', [], True, seek_paused_checks, run_for=16,
                           windows=[(12, 16, '新位置 12-16s')],
                           mpv_script=[(5, ('user_pause', None)), (8, ('user_seek', 60.0))]))
    if on('H'):
        results.append(run_volume_test())
    if on('I'):
        results.append(run_mirror_stop_test())
    if on('D'):
        results.append(run('场景 D：跟随模式（点播、换内容、U 盘、打不开的地址）', WATCH_VOD, True, watch_vod_checks,
                           watch=True, run_for=37,
                           windows=[(5, 11, '第一个内容 5-11s'), (15, 19, '第二个内容 15-19s'), (29.5, 36.5, '换回来后 29.5-36.5s')]))
    if on('E'):
        results.append(run('场景 E：跟随模式（直播流）', WATCH_LIVE, True, watch_live_checks, watch=True, run_for=12,
                           windows=[]))
    print('\n总体: ' + ('全部通过' if all(results) else '有失败项'))
    sys.exit(0 if all(results) else 1)


if __name__ == '__main__':
    main()
