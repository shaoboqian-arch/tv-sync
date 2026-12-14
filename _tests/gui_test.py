"""遥控器界面测试：启动 → 跟随电视 → 静音/音量键 → 关闭；出错提示；镜像；拖动；关机键。

    python gui_test.py

不在电视上播放任何内容。静音/音量键会短暂改变电视的真实状态，测完立即恢复原样。
关机键只发给替身，绝不真的关电视（顶部有一道拦截）。
运行时会弹出遥控器、一个空闲的小窗，以及（调试口可用时）一个镜像小窗，约 2 分钟后自动关闭。
"""
import ctypes
import os
import re
import subprocess
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import tvsync  # noqa: E402
import tvsync_gui  # noqa: E402

# 测试绝不真的关电视：关机指令一律发给替身；万一哪条路径漏了替身，在这里直接拦下
_orig_press, power_guard_hits = tvsync.TV.press_key, []


def press_key(self, key, times=1):
    if key == tvsync.POWER_KEY:
        power_guard_hits.append(key)
        raise AssertionError('测试试图给真电视发关机键')
    return _orig_press(self, key, times)


tvsync.TV.press_key = press_key

TESTS = os.path.join(ROOT, '_tests')
SDK_ADB = os.path.expandvars(r'%LOCALAPPDATA%\Android\Sdk\platform-tools\adb.exe')
TV_IP = os.environ.get('TVSYNC_TV_IP', '192.168.1.100')
OUT = sys.stdout  # App 会把标准输出接到消息记录，测试自己的输出要用原来这个
tvsync_gui.GUI_JSON = TESTS + r'\_gui_test.json'  # 别把测试时的位置记成用户上次放的位置
ctypes.windll.shcore.SetProcessDpiAwareness(1)


def shot(name, process='python'):
    # 截图要等目标窗口响应，所以必须在界面线程之外做，否则会互相等待
    cmd = ['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', TESTS + r'\capture_window.ps1',
           '-Out', os.path.join(TESTS, name + '.png')]
    cmd += ['-ProcId', str(os.getpid())] if process == 'python' else ['-Title', '电视屏幕镜像', '-Process', process]
    try:
        subprocess.run(cmd, check=True, capture_output=True)
    except subprocess.CalledProcessError as e:  # 截图只是给人看的，失败不影响结论
        OUT.write('  (截图 %s 没成功：%s)' % (name, e.stderr.decode('gbk', 'replace').strip()[:80]) + chr(10))


def shot_async(name, process='python'):
    threading.Thread(target=shot, args=(name, process), daemon=True).start()


def alive(pid):
    return subprocess.run(['powershell.exe', '-NoProfile', '-Command',
                           '@(Get-Process -Id %d -ErrorAction SilentlyContinue).Count' % pid],
                          capture_output=True, text=True).stdout.strip() != '0'


def real_audio():
    """用调试口读电视此刻真实的 (是否静音, 音量)。读不到返回 None。"""
    try:
        out = subprocess.run([SDK_ADB, '-s', '%s:5555' % TV_IP, 'shell',
                              "dumpsys audio | grep -A4 -- '- STREAM_MUSIC:' | grep -E 'Muted|Current'"],
                             capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=15).stdout
    except Exception:
        return None
    m = re.search(r'\(default\):\s*(\d+)', out)
    return ('Muted: true' in out, int(m.group(1))) if m else None


def restore_audio():
    """测试中途出错时的兜底：把电视的音量和静音恢复成测试前的样子。返回是否做了修正。"""
    before, now = seen.get('audio_before'), real_audio()
    if not ADB_ON or not before or now is None or now == before:
        return False
    tv = tvsync.parse_renderer(TV_IP, 'http://%s:38400/MediaServer/rendererdevicedesc.xml' % TV_IP)
    step = now[1] - before[1]  # 先调音量（音量＋会解除静音），最后再处理静音
    tv.press_key('KEY_VOLUMEUP' if step < 0 else 'KEY_VOLUMEDOWN', abs(step))
    if now[0] != before[0]:
        tv.press_key('KEY_MUTE')
    time.sleep(3)
    seen['restore_result'] = real_audio()
    return True


calls, seen, errors = [], {}, []
WATCH, timeline = {'t0': time.monotonic(), 'beat': 0.0, 'id': 0}, []  # 盯着软件里那条"读电视真实音量"的通道


def watch_audio():
    """每 0.2 秒看一眼那条通道的读数，记下每次变化；每 5 秒报一次"还在盯"，免得它悄悄停了都不知道。"""
    last, since = object(), time.monotonic()
    while True:
        try:
            audio = WATCH.get('audio')
            try:
                now = audio.latest() if audio is not None else None
            except Exception as e:
                now = '读取出错 %r' % e
            if now != last or id(audio) != WATCH['id']:
                timeline.append((round(time.monotonic() - WATCH['t0'], 1), now, round(time.monotonic() - since, 1)))
                last, since = now, time.monotonic()
                WATCH['id'] = id(audio)
            if time.monotonic() - WATCH['beat'] > 5:
                WATCH['beat'] = time.monotonic()
                timeline.append((round(time.monotonic() - WATCH['t0'], 1),
                                 '（还在盯：对象 %x，读数 %r）' % (id(audio) & 0xFFFF, now), None))
        except Exception as e:
            timeline.append((round(time.monotonic() - WATCH['t0'], 1), '监视线程出错 %r' % e, None))
        time.sleep(0.2)


def mark(text):  # 在时间线上记一笔"这里按了键"
    timeline.append((round(time.monotonic() - WATCH['t0'], 1), text, None))


_orig_avt = tvsync.TV.avt


def avt(self, action, args=''):  # 记录工具发给电视的播放类指令（不含查询）
    ok, res, tm = _orig_avt(self, action, args)
    if action not in ('GetPositionInfo', 'GetTransportInfo'):
        calls.append(action)
    return ok, res, tm


tvsync.TV.avt = avt
tvsync_gui.messagebox.showerror = lambda title, msg, **kw: errors.append((title, msg))

TV_ONLINE = bool(tvsync.parse_renderer(TV_IP, 'http://%s:38400/MediaServer/rendererdevicedesc.xml' % TV_IP,
                                       timeout=2)) or bool(tvsync.discover_tvs(tvsync.local_ip_for('223.5.5.5')))
ADB_ON = TV_ONLINE and tvsync.debug_port_open(TV_IP, 1.5) and tvsync.adb_state(TV_IP)[0] == 'ok' \
    and real_audio() is not None  # 先像软件那样连接一次，才读得到
OUT.write('电视投屏服务在线: %s；调试口可用: %s\n' % (TV_ONLINE, ADB_ON))
if ADB_ON:
    threading.Thread(target=watch_audio, daemon=True).start()
if TV_ONLINE:  # 记下测试前的状态，结束后核对没有被改动
    _tv = tvsync.parse_renderer(TV_IP, 'http://%s:38400/MediaServer/rendererdevicedesc.xml' % TV_IP)
    ok, xml, _ = _tv.avt('GetTransportInfo')
    seen['tv_state_before'] = tvsync.tag(xml, 'CurrentTransportState')
    seen['audio_before'] = real_audio() if ADB_ON else None

# ---------- 第一段：空闲 → 跟随电视 → 静音/音量键 → 关闭窗口 ----------
root = tvsync_gui.tk.Tk()
app = tvsync_gui.App(root)
seen['size'] = (app.W, app.H)


def steps(i):
    if i == 0:
        shot_async('gui-1-idle')
    elif i == 1:
        app.sources[1].invoke()  # 「跟随电视正在播放的内容」
    elif i == 2:
        shot_async('gui-2-following')
    elif i == 3:
        seen.update(active=app.active, vol=app._vol_text,
                    controls=[b.state() for b in app.controls[:2]], mode_text=app._mode_text,
                    status_text=app._status_text, mute_label=app.mute_key.cget('text'))
        seen['mpv_pid'] = tvsync.CURRENT['mpv'].proc.pid if tvsync.CURRENT['mpv'] else None
        if tvsync.CURRENT['tv'] is not None:  # 电视不在线时还没有电视对象（后面会报"没有找到电视"）
            WATCH['audio'] = tvsync.CURRENT['tv'].audio
            seen['audio_follow'] = WATCH['audio']
        if ADB_ON:
            seen['real0'] = real_audio()
            mark('第一段：点静音（此刻读数 %r）' % (WATCH['audio'].latest(),))
            app.mute_key.invoke()  # 点一下「静音」
    elif i == 4:
        if ADB_ON:  # 界面应当显示"取消静音"，电视真实状态应当是已静音
            time.sleep(0.5)
            seen['real_muted'] = real_audio()
            seen['mute_label_after'] = app.mute_key.cget('text')
            mark('第一段：再点静音（此刻读数 %r，界面 %s）' % (WATCH['audio'].latest(), seen['mute_label_after']))
            app.mute_key.invoke()  # 再点一下：恢复
    elif i == 5:
        if ADB_ON:
            time.sleep(0.5)
            seen['real_restored'] = real_audio()
            seen['vol_before_key'] = app._vol_text
            mark('第一段：点音量＋（此刻读数 %r）' % (WATCH['audio'].latest(),))
            app.controls[1].invoke()  # 音量＋（方向键的上键）
    elif i == 6:
        if ADB_ON:
            time.sleep(0.5)
            seen['real_after_up'] = real_audio()
            seen['vol_after_up'] = app._vol_text
            mark('第一段：点音量－（此刻读数 %r）' % (WATCH['audio'].latest(),))
            app.controls[2].invoke()  # 音量－：恢复
    elif i == 7:
        if ADB_ON:
            time.sleep(0.5)
            seen['real_after_down'] = real_audio()
        app.toggle_sound()
        seen['sound_label'] = app.sound_btn.cget('text')
        root.after_cancel(fallback_id)
        app.close()  # 等同点遥控器右上角的 ×


for ms, i in ((1200, 0), (3200, 1), (7800, 2), (10000, 3), (14000, 4), (18000, 5), (22000, 6), (26000, 7)):
    root.after(ms, steps, i)


def fallback():  # 兜底：万一没关掉
    seen['fallback_used'] = True
    root.destroy()


fallback_id = root.after(34000, fallback)
root.mainloop()
seen['active_after_close'] = app.active
OUT.write('--- 第一段消息记录 ---\n' + '\n'.join(app.log_lines[1:]))
if TV_ONLINE:
    _tv = tvsync.parse_renderer(TV_IP, 'http://%s:38400/MediaServer/rendererdevicedesc.xml' % TV_IP)
    ok, xml, _ = _tv.avt('GetTransportInfo')
    seen['tv_state'] = tvsync.tag(xml, 'CurrentTransportState')
    seen['audio_after'] = real_audio() if ADB_ON else None
    seen['restore_fixed'] = restore_audio()

# ---------- 第二段：出错时的提示 ----------
root = tvsync_gui.tk.Tk()
app = tvsync_gui.App(root)
root.after(400, app.start, TESTS + r'\不存在的视频.mp4')
root.after(2500, app._finish)  # 和点 × 一样：先把事件处理完再关
root.mainloop()
seen['error'] = errors[-1] if errors else None
seen['active_after_error'] = app.active
OUT.write('--- 第二段消息记录 ---\n' + '\n'.join(app.log_lines[1:]))

# ---------- 第三段：镜像（调试口可用 → 真的起镜像窗口，镜像时静音键照常可用，点"停止"要收干净；没开 → 中文提示）；拖动 ----------
root = tvsync_gui.tk.Tk()
app = tvsync_gui.App(root)
errors.clear()
WATCH['audio'] = None
mark('第三段开始：点镜像')
PS = ['powershell.exe', '-NoProfile', '-Command']
ready, st = threading.Event(), {}
t3 = time.monotonic()


def mirror_windows():
    """镜像窗口出现了没有（看 scrcpy 进程有没有主窗口）。"""
    r = subprocess.run(PS + ['@(Get-Process scrcpy -ErrorAction SilentlyContinue | '
                             'Where-Object { $_.MainWindowTitle }).Count'], capture_output=True, text=True)
    return r.stdout.strip() not in ('', '0')


def leftovers():
    """（电脑上还剩的镜像相关进程数, 电视上还剩的镜像服务数）——都应该是 0。"""
    r = subprocess.run(PS + ["@(Get-CimInstance Win32_Process -Filter \"Name='adb.exe' or Name='scrcpy.exe'\" | "
                             "Where-Object { $_.CommandLine -match 'scrcpy' }).Count"], capture_output=True, text=True)
    try:
        out = subprocess.run([SDK_ADB, '-s', '%s:5555' % TV_IP, 'shell', 'ps | grep -c "[s]crcpy"'],
                             capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=15).stdout.strip()
    except Exception:
        out = '?'
    return r.stdout.strip(), out


def wait_window():  # 后台线程：等镜像窗口出现，截图，再通知界面线程
    deadline = time.monotonic() + 25
    while app.mirroring and not mirror_windows() and time.monotonic() < deadline:
        time.sleep(0.3)
    seen['window_after'] = round(time.monotonic() - t3 - 1.5, 1)
    if mirror_windows():
        time.sleep(1.5)
        shot('gui-3-mirror', 'scrcpy')
    ready.set()


def mirror_keys():
    return [b.state() for b in (app.controls[1], app.controls[2], app.mute_key, app.controls[0])]


def wait_ready():  # 等镜像窗口起来（或出错结束）再往下
    if not ready.is_set():
        root.after(300, wait_ready)
        return
    seen['mirror'] = (app.mirroring, app._mode_text, app.mirror.poll() if app.mirror else None,
                      errors[-1][1] if errors else '')
    seen['mirror_keys'] = mirror_keys()
    if ADB_ON and app.mirroring:
        shot_async('gui-4-mirroring')
        WATCH['audio'] = app.mirror_tv.audio if app.mirror_tv else None  # 等它把电视报上来
        root.after(2500, mirror_during)  # 等真实音量读数上来
    else:
        drag_step()


def mirror_during():  # 镜像当中：静音键应当可用，而且按的是电视的真实静音
    seen['mirror_vol'] = app._vol_text
    seen['audio_mirror'] = WATCH['audio']
    seen['real_m0'] = real_audio()
    mark('镜像中：点静音（此刻读数 %r）' % (WATCH['audio'].latest(),))
    app.mute_key.invoke()
    root.after(4000, mirror_unmute)


def mirror_unmute():
    seen['mirror_muted'] = (real_audio(), app.mute_key.cget('text'))
    try:  # 镜像期间电视报出来的原始内容：看版面有没有变
        seen['raw'] = subprocess.run([SDK_ADB, '-s', '%s:5555' % TV_IP, 'shell',
                                      "dumpsys audio | grep -A6 -- '- STREAM_MUSIC:'"], capture_output=True,
                                     text=True, encoding='utf-8', errors='replace', timeout=15).stdout.strip()
    except Exception as e:
        seen['raw'] = repr(e)
    mark('镜像中：再点静音（此刻读数 %r，界面 %s）' % (WATCH['audio'].latest(), app.mute_key.cget('text')))
    app.mute_key.invoke()
    root.after(4000, stop_step)


def stop_step():
    seen['mirror_restored'] = real_audio()
    st['t'] = time.monotonic()
    mark('点停止')
    app.stop_mirror()  # 等同点遥控器上的"停止"
    stop_tick()


def stop_tick():
    if app.mirroring and time.monotonic() - st['t'] < 8:
        root.after(100, stop_tick)
        return
    seen['stop_wait'] = round(time.monotonic() - st['t'], 1)
    seen['mirror_stopped'] = not app.mirroring
    seen['mode_after'] = app._mode_text
    seen['vol_after_mirror'] = app._vol_text
    seen['keys_after'] = [b.state() for b in (app.controls[1], app.mute_key)]

    def check_leftovers():
        time.sleep(1.5)  # 给它们一点退出的时间
        seen['leftovers'] = leftovers()

    threading.Thread(target=check_leftovers, daemon=True).start()
    drag_step()


def drag_step():
    # 拖动：按住"电视遥控"标题处，移动 60 像素再松开
    cv, x0, y0 = app.cv, root.winfo_rootx(), root.winfo_rooty()
    px, py = round(40 * app.s), round(16 * app.s)
    cv.event_generate('<ButtonPress-1>', x=px, y=py, rootx=x0 + px, rooty=y0 + py)
    cv.event_generate('<B1-Motion>', x=px + 30, y=py, rootx=x0 + px + 30, rooty=y0 + py)
    cv.event_generate('<B1-Motion>', x=px + 60, y=py, rootx=x0 + px + 60, rooty=y0 + py)
    cv.event_generate('<ButtonRelease-1>', x=px + 60, y=py, rootx=x0 + px + 60, rooty=y0 + py)
    root.update()  # 等窗口真的挪过去再量位置
    seen['moved'] = (root.winfo_rootx() - x0, root.winfo_rooty() - y0)
    root.after(600, wait_leftovers)


def wait_leftovers():
    if 'leftovers' not in seen and ADB_ON and time.monotonic() - t3 < 60:
        root.after(300, wait_leftovers)
        return
    help_step()


def help_step():
    root.after_cancel(fallback2)
    app.help_key.invoke()   # 「说明」：打开使用说明与消息记录

    def opened():
        seen['log_win'] = bool(app.log_win and app.log_win.winfo_exists())
        seen['audio_at_exit'] = real_audio() if ADB_ON else None  # 软件退出会收掉调试服务，所以要在退出前读
        app._finish()

    root.after(400, opened)


root.after(1500, lambda: app.sources[2].invoke())  # 「镜像电视的全部画面」
root.after(1800, lambda: threading.Thread(target=wait_window, daemon=True).start())
root.after(2500, wait_ready)
if ADB_ON:
    threading.Thread(target=watch_audio, daemon=True).start()


def bailout():  # 兜底：万一没走到头，也要把镜像和调试服务收掉
    app._finish()


fallback2 = root.after(75000, bailout)
root.mainloop()
OUT.write('--- 第三段消息记录 ---\n' + '\n'.join(app.log_lines[1:]))
seen['audio_final'] = seen.pop('audio_at_exit', None)

# ---------- 第四段：关机键。绝不真的关电视：关机指令一律发给替身 ----------
root = tvsync_gui.tk.Tk()
app = tvsync_gui.App(root)
errors.clear()
sent, ready2 = [], threading.Event()  # sent：发给替身的关机指令


def no_real_tv():  # 双保险：没换上替身就去连真电视，直接报错
    raise AssertionError('测试不该去找真电视')


app._power_tv = no_real_tv


class FakePower:
    """关机指令的替身：只记下收到了什么。"""

    def __init__(self, ok):
        self.ok = ok

    def press_key(self, key, times=1):
        sent.extend([key] * times)
        return self.ok


def power_step(i):
    if i == 0:
        seen['power_label0'] = app.power_key.cget('text')
        app.power_key.invoke()
        app.power_key.invoke()  # 手滑紧接着又点一下：不该算确认
        seen['armed'] = (app.power_key.cget('text'), app.power_armed)
        shot_async('gui-5-power-armed')
    elif i == 1:
        seen['armed_after_double'] = app.power_armed
        seen['sent_while_idle'] = list(sent)
    elif i == 2:  # 3 秒过去了：应当自己收回
        seen['disarmed'] = (app.power_key.cget('text'), app.power_armed)
        if TV_ONLINE:
            app.start(None)  # 跟随电视（不播任何内容）：关机前要先把会话收掉
    elif i == 3:
        seen['active_before_power'] = app.active
        fake = FakePower(True)
        app._power_tv = lambda: fake
        app.power_key.invoke()
    elif i == 4:
        app.power_key.invoke()  # 0.5 秒后再点一下：确认关机
    elif i == 5:
        seen.update(active_after_power=app.active, sent_in_session=list(sent), mode_after_power=app._mode_text)
        fake = FakePower(False)
        app._power_tv = lambda: fake
        app.power_key.invoke()
    elif i == 6:
        app.power_key.invoke()
    elif i == 7:
        seen['sent_fail'] = list(sent)
        seen['power_error'] = errors[-1][1] if errors else ''
        errors.clear()
        if ADB_ON:  # 镜像起来之后再关机：镜像应当先被收干净
            app.sources[2].invoke()
            threading.Thread(target=wait_window2, daemon=True).start()
            root.after(300, wait_ready2)
        else:
            root.after(300, bailout3)


def wait_window2():
    deadline = time.monotonic() + 25
    while app.mirroring and not mirror_windows() and time.monotonic() < deadline:
        time.sleep(0.3)
    ready2.set()


def wait_ready2():
    if not ready2.is_set():
        root.after(300, wait_ready2)
        return
    seen['mirroring_before_power'] = app.mirroring
    fake = FakePower(True)
    app._power_tv = lambda: fake
    app.power_key.invoke()
    root.after(500, confirm2)


def confirm2():
    app.power_key.invoke()
    root.after(3500, after_mirror_power)


def after_mirror_power():
    seen.update(mirroring_after_power=app.mirroring, sent_total=list(sent), mode_after_mirror_power=app._mode_text)

    def check_leftovers():
        time.sleep(1.5)
        seen['leftovers_power'] = leftovers()

    threading.Thread(target=check_leftovers, daemon=True).start()
    root.after(2500, bailout3)


def bailout3():
    root.after_cancel(fallback3)
    app._finish()


for ms, i in ((1200, 0), (1700, 1), (5200, 2), (9800, 3), (10300, 4), (14500, 5), (15000, 6), (18500, 7)):
    root.after(ms, power_step, i)
fallback3 = root.after(75000, bailout3)
root.mainloop()
OUT.write('--- 第四段消息记录 ---\n' + '\n'.join(app.log_lines[1:]))

seen['adb_left'] = subprocess.run(['powershell.exe', '-NoProfile', '-Command',
                                   '@(Get-Process adb,scrcpy,mpv -ErrorAction SilentlyContinue).Count'],
                                  capture_output=True, text=True).stdout.strip()
if ADB_ON:  # 这条通道的诊断记录：读数每次变化的时刻、什么时候读不到、没认出来的输出
    def latency(prefix, want):  # 从"按了键"到读数变成想要的样子，用了几秒
        t_press = next((t for t, v, _k in timeline if isinstance(v, str) and v.startswith(prefix)), None)
        hit = next((t for t, v, _k in timeline if t_press is not None and t > t_press and v == want), None)
        return None if hit is None else round(hit - t_press, 1)

    seen['mute_latency'] = latency('第一段：点静音', (seen['real0'][1], True))
    seen['vol_latency'] = latency('第一段：点音量＋', (seen['real_after_up'][1], False))
    seen['mirror_mute_latency'] = latency('镜像中：点静音', (seen['real_m0'][1], True))
    OUT.write('--- 读数时间线（第几秒, 读数, 上一个读数保持了几秒） ---\n')
    for t, value, kept in timeline:
        OUT.write('  %6.1fs  %s\n' % (t, value if kept is None else '%-14r 保持了 %4.1fs' % (value, kept)))
    for name in ('audio_follow', 'audio_mirror'):
        audio = seen.get(name)
        if audio is not None:
            t0 = audio.events[0][0] if audio.events else 0
            OUT.write('%s 启动/断开：%s\n' % (name, [(round(t - t0, 1), e) for t, e in audio.events]))
            OUT.write('%s 没认出来的输出：%r\n' % (name, [(round(t - t0, 1), e) for t, e in audio.odd][-6:]))
seen['restore_fixed'] = seen.get('restore_fixed') or restore_audio()  # 兜底（它会再起调试服务，所以放在最后）
tvsync.adb_kill_server()  # 把兜底顺手拉起来的调试服务收掉，别留后台进程
try:
    os.remove(tvsync_gui.GUI_JSON)
except OSError:
    pass

for k, v in seen.items():
    OUT.write('%-20s %r\n' % (k, v if not isinstance(v, str) else v[:60]))
OUT.write('发给电视的播放类指令: %r\n' % calls)
checks = [  # (说明, 是否通过, 0=总能测, 1=需要电视投屏服务, 2=还需要调试口, 3=需要调试口没开)
    ('点「跟随电视」后会话开始', seen.get('active') is True and 'normal' in seen.get('controls', ['disabled']), 1),
    ('标题显示跟随模式和电视名', '跟随模式' in seen.get('mode_text', '') and '客厅电视' in seen.get('mode_text', ''), 1),
    ('状态栏有中文状态', '电视：' in seen.get('status_text', ''), 1),
    ('显示的是电视的真实音量（调试口没开时显示 —）', (seen.get('vol', '').isdigit()) if ADB_ON else seen.get('vol') == '—', 1),
    ('「小窗声音」按键切换', seen.get('sound_label') == '小窗声音：开', 0),
    ('关闭窗口后会话结束', seen.get('active_after_close') is False, 0),
    ('自己开的小窗已被关闭', bool(seen.get('mpv_pid')) and not alive(seen['mpv_pid']), 1),
    ('全程没有向电视发播放/停止/跳转指令', not calls, 0),
    ('电视播放状态没有变化', seen.get('tv_state') == seen.get('tv_state_before'), 1),
    ('出错时弹出中文提示', bool(seen.get('error')) and '找不到文件' in seen['error'][1], 0),
    ('出错后回到空闲状态', seen.get('active_after_error') is False, 0),
    ('静音键：电视真的静音了，界面显示"取消静音"', seen.get('real_muted', (None,))[0] is True
     and seen.get('mute_label_after') == '取消静音', 2),
    ('再点一下：电视恢复未静音', seen.get('real_restored', (True,))[0] is False, 2),
    ('音量＋：电视真实音量多了 5，界面数字跟着变', seen.get('real_after_up', (None, -5))[1] == seen.get('real0', (None, 0))[1] + 5
     and seen.get('vol_after_up') == str(seen['real_after_up'][1]), 2),
    ('音量－：电视音量恢复原样', seen.get('real_after_down') == seen.get('real0'), 2),
    ('测试前后电视的音量和静音完全一致', seen.get('audio_after') == seen.get('audio_before'), 2),
    ('正常流程就已恢复，没用到兜底', seen.get('restore_fixed') is False, 2),
    ('镜像：调试口可用时真的起了镜像窗口', seen.get('mirror', (False, '', 1, ''))[0] is True
     and seen.get('mirror', (False, '', 1, ''))[2] is None and '正在镜像' in seen['mirror'][1]
     and seen.get('window_after', 99) < 20, 2),
    ('镜像：调试口没开时给出中文提示', seen.get('mirror', (True, '', None, 'USB 调试'))[0] is False
     and 'USB 调试' in seen['mirror'][3], 3),
    ('镜像时音量/静音键可用，播放键不可用', seen.get('mirror_keys') == ['normal', 'normal', 'normal', 'disabled'], 2),
    ('镜像时显示电视的真实音量', seen.get('mirror_vol') == str(seen.get('real_m0', (None, -1))[1]), 2),
    ('镜像时点静音：电视真的静音了，界面显示"取消静音"',
     seen.get('mirror_muted') == ((True, seen.get('real_m0', (None, -1))[1]), '取消静音'), 2),
    ('镜像时再点一下：电视恢复', seen.get('mirror_restored') == seen.get('real_m0'), 2),
    ('点"停止"后 8 秒内回到"已结束"', seen.get('mirror_stopped') is True and seen.get('stop_wait', 99) < 8
     and '已结束' in seen.get('mode_after', ''), 2),
    ('镜像结束后音量读数回到 —，音量/静音键收起', seen.get('vol_after_mirror') == '—'
     and seen.get('keys_after') == ['disabled', 'disabled'], 2),
    ('镜像结束后电脑上没有残留的镜像进程', seen.get('leftovers', ('1',))[0] == '0', 2),
    ('镜像结束后电视上的镜像服务也退出了', seen.get('leftovers', ('', '1'))[1] == '0', 2),
    ('全部测完后电视的音量和静音和测试前一致', seen.get('audio_final') == seen.get('audio_before'), 2),
    ('关机键平时是"关机"，点一下变红成"确认关机"，不发指令', seen.get('power_label0') == '关机'
     and seen.get('armed') == ('确认关机', True) and seen.get('sent_while_idle') == [], 0),
    ('手滑连点两下不会被当成确认', seen.get('armed_after_double') is True, 0),
    ('3 秒内没有再点：自动收回', seen.get('disarmed') == ('关机', False), 0),
    ('有会话时关机：先结束会话，再发一个关机指令', seen.get('active_before_power') is True
     and seen.get('active_after_power') is False and seen.get('sent_in_session') == [tvsync.POWER_KEY]
     and '关机指令已发出' in seen.get('mode_after_power', ''), 1),
    ('电视没有应答时给出中文提示', seen.get('sent_fail') == [tvsync.POWER_KEY] * 2
     and '没有应答' in seen.get('power_error', ''), 0),
    ('镜像时关机：镜像先被收干净，再发关机指令', seen.get('mirroring_before_power') is True
     and seen.get('mirroring_after_power') is False and seen.get('sent_total') == [tvsync.POWER_KEY] * 3
     and seen.get('leftovers_power', ('1', '1')) == ('0', '0'), 2),
    ('测试全程没有向真电视发过关机键', not power_guard_hits, 0),
    ('按静音后 2 秒内读到电视的新状态（跟随模式 / 镜像）', seen.get('mute_latency') is not None
     and seen['mute_latency'] < 2 and seen.get('mirror_mute_latency') is not None and seen['mirror_mute_latency'] < 2, 2),
    ('按音量＋后 3 秒内读到最终音量', seen.get('vol_latency') is not None and seen['vol_latency'] < 3, 2),
    ('没有残留的播放器/调试进程', seen.get('adb_left') == '0', 0),
    ('遥控器能拖着走', seen.get('moved') == (60, 0), 0),
    ('「说明」能打开消息记录窗口', seen.get('log_win') is True, 0),
    ('遥控器尺寸合理（宽 300–460 像素，高不超过屏幕）',
     300 <= seen.get('size', (0, 0))[0] <= 460 and seen['size'][1] <= 1000, 0),
]
bad = []
for label, ok, need in checks:
    applies = need == 0 or (need == 1 and TV_ONLINE) or (need == 2 and ADB_ON) or (need == 3 and TV_ONLINE and not ADB_ON)
    if not ok and applies:
        bad.append(label)
for label, ok, need in checks:
    applies = need == 0 or (need == 1 and TV_ONLINE) or (need == 2 and ADB_ON) or (need == 3 and TV_ONLINE and not ADB_ON)
    skip = not applies
    OUT.write('  [%s] %s\n' % ('跳过' if skip else '通过' if ok else '失败', label))
OUT.write('总体: ' + ('全部通过' if not bad else '有失败项: %r' % bad) + '\n')
sys.exit(0 if not bad else 1)
