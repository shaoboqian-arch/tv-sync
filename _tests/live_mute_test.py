"""真机听音测试：在电视上播一段 30 秒带声音的测试片，分段做"调音量 / 静音 / 取消静音"，
记录每一步电视的读数。电视是否真的出声，需要人在旁边听，测试结束后由用户报告。

    python live_mute_test.py

通过真实的遥控器界面（tvsync_gui.App）操作，顺便验证"在电视上播放视频"这条路径。
"""
import ctypes
import os
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, '_tests'))
import sim  # noqa: E402
import tvsync  # noqa: E402
import tvsync_gui  # noqa: E402

OUT = sys.stdout
clip = sim.ensure_clip(30, os.path.join(ROOT, '_tests', 'sync-test.mp4'))
tvsync_gui.GUI_JSON = os.path.join(ROOT, '_tests', '_live_gui.json')  # 别改用户记住的遥控器位置
tvsync_gui.messagebox.showerror = lambda title, msg, **kw: OUT.write('弹窗：%s\n' % msg)
ctypes.windll.shcore.SetProcessDpiAwareness(1)

root = tvsync_gui.tk.Tk()
app = tvsync_gui.App(root)
sys.stdout = sys.stderr = OUT  # 这个测试要把过程直接打出来
timeline, t_play = [], None


def tv():
    return tvsync.CURRENT.get('tv')


def log(step, note):
    t = tv()
    ok, xml, _ = t.avt('GetPositionInfo') if t else (False, '', None)
    ok2, x2, _ = t.avt('GetTransportInfo') if t else (False, '', None)
    line = '%-22s 电视进度 %s  状态 %-16s 读数 %s   %s' % (
        step, tvsync.tag(xml, 'RelTime') or '-', tvsync.tag(x2, 'CurrentTransportState') or '-',
        t.volume_state() if t else '-', note)
    timeline.append(line)
    OUT.write(line + '\n')


def wait_playing():
    """等电视真正开始走进度，再从那一刻起排后面的步骤。"""
    global t_play
    t = tv()
    ok, xml, _ = t.avt('GetPositionInfo') if t else (False, '', None)
    rel = tvsync.parse_hms(tvsync.tag(xml, 'RelTime')) if ok else None
    if rel is None or rel < 1:
        root.after(400, wait_playing)
        return
    t_play = time.monotonic()
    log('电视已起播', '从这里开始计时')
    for delay, step, keys, note in (
            (2, 'A 段开始', [], '音量保持原样（0）——请听：A 段有没有声音？'),
            (7, 'B 段开始', ['UP'] * 3, '按了 3 次音量＋——请听：B 段有没有声音？'),
            (12, 'C 段开始', ['M'], '按了「静音」——请听：C 段有没有声音？'),
            (17, 'D 段开始', ['M'], '再按一次「静音」（取消）——请听：D 段有没有声音？'),
            (22, 'E 段开始', ['DOWN'] * 3, '按了 3 次音量－，回到 0——请听：E 段有没有声音？'),
            (26, '结束', None, None)):
        if keys is None:
            root.after(int(delay * 1000), app.close)
            break
        for k in keys:
            root.after(int(delay * 1000), app.send, k)
        root.after(int(delay * 1000) + 900, log, step, note)


def started():
    """等遥控器连上电视（推送时它自己会发播放指令，这里只观察）。"""
    if tv() and app.active:
        wait_playing()
    else:
        root.after(400, started)


root.after(300, app.start, clip)
root.after(1500, started)
root.after(70000, root.destroy)  # 兜底
root.mainloop()

OUT.write('\n===== 时间线（按执行顺序）=====\n')
for line in timeline:
    OUT.write(line + '\n')
try:
    os.remove(tvsync_gui.GUI_JSON)
except OSError:
    pass
try:
    os.remove(clip)
except OSError:
    pass
