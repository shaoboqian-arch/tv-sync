"""由 mpv 官方默认菜单 etc/menu.conf 生成中文版菜单：只替换每行的"显示文字"列，命令和条件原样保留。

    python make_menu_conf.py <官方 menu.conf> <输出 menu.conf>

官方文件取自 https://github.com/mpv-player/mpv/blob/master/etc/menu.conf
"""
import re
import sys

# 原标题（去掉快捷键标记 & 之后的文字）→ 中文
ZH = {
    'Play': '播放', 'Pause': '暂停', 'Stop': '停止',
    'Open': '打开', 'Clipboard': '打开剪贴板里的地址', 'History': '播放历史', 'Watch later': '稍后再看',
    'Playlist': '播放列表', 'Tracks': '音轨与字幕', 'Playback': '播放选项',
    'Display duration': '图片显示时长', '1 second': '1 秒', '2 seconds': '2 秒', '5 seconds': '5 秒',
    '10 seconds': '10 秒', 'Infinite': '一直显示',
    'Speed': '播放速度',
    'Set/clear A-B loop points': '设置/清除 A-B 循环点', 'Loop file': '单个文件循环', 'Loop playlist': '整个列表循环',
    'Seek 10 seconds forward': '快进 10 秒', 'Seek 10 seconds backward': '快退 10 秒',
    'Seek 10 minutes forward': '快进 10 分钟', 'Seek 10 minutes backward': '快退 10 分钟',
    'Reload': '重新载入当前文件', 'Next file': '下一个文件', 'Previous file': '上一个文件',
    'Next sub-playlist': '下一个子列表', 'Previous sub-playlist': '上一个子列表',
    'Shuffle': '打乱列表顺序', 'Unshuffle': '恢复原顺序',
    'Chapters': '章节', 'Editions/Titles': '版本/标题',
    'Video': '画面', 'Track': '轨道', 'Fill': '填满窗口', 'Stretch': '拉伸铺满', 'Unscaled': '原始大小（不缩放）',
    'Zoom': '画面缩放', 'Aspect ratio': '画面比例', 'Default': '默认', 'Center': '画面居中',
    'Rotate clockwise': '顺时针旋转 90°', 'Rotate counterclockwise': '逆时针旋转 90°',
    'Deband': '去色带', 'Deinterlace': '去交错', 'Screenshot': '截图', 'Screenshot without subtitles': '截图（不含字幕）',
    'Audio': '声音', 'Devices': '输出设备', 'Channels': '声道', 'Auto': '自动', 'Stereo': '立体声', 'Mono': '单声道',
    'Increase volume': '音量 +', 'Decrease volume': '音量 −', 'Mute': '静音',
    'Increase delay': '声音延后 0.1 秒', 'Decrease delay': '声音提前 0.1 秒',
    'Subtitle': '字幕', 'Visible': '显示字幕', 'Scale up': '字幕放大', 'Scale down': '字幕缩小',
    'Lines': '跳到某一句', 'Secondary subtitle': '第二字幕',
    'Window': '窗口', 'Fullscreen': '全屏', 'Border': '显示边框', 'Title bar': '显示标题栏',
    'Always on top': '窗口置顶', 'Window scale': '窗口大小', 'Screenshot window': '窗口截图',
    'View': '查看', 'Playback statistics': '播放统计', 'File information': '文件信息', 'Key bindings': '快捷键列表',
    'Time OSD': '显示时间信息', 'Cycle OSC visibility': '切换控制条的显示方式', 'OSC layout': '控制条样式',
    'Bottom bar': '底部条', 'Top bar': '顶部条', 'Floating': '悬浮条', 'Box': '方框', 'Slimbox': '细方框',
    'Slim bottom bar': '细底条', 'Slim top bar': '细顶条',
    'Profiles': '配置方案',
    'Tools': '工具', 'Copy path': '复制文件路径', 'Copy subtitle': '复制当前字幕', 'Copy title': '复制标题',
    'Hardware decoding': '硬件解码', 'Properties': '查看/修改属性', 'Console': '命令控制台',
    'Edit config file': '编辑配置文件', 'Edit key bindings': '编辑快捷键', 'Online documentation': '在线文档',
    'Support': '帮助与交流',
    'Quit': '退出', 'Quit and save position': '退出并记住进度',
}
# 标题相同但含义随位置不同（视频/音频/字幕下的"轨道"），按上级菜单区分
BY_PARENT = {('Video', 'Track'): '视频轨道', ('Audio', 'Track'): '音轨', ('Subtitle', 'Track'): '字幕轨',
             ('Subtitle', 'Increase delay'): '字幕延后 0.1 秒', ('Subtitle', 'Decrease delay'): '字幕提前 0.1 秒',
             ('Subtitle', 'Lines'): '跳到某一句字幕',
             ('Secondary subtitle', 'Track'): '第二字幕的轨道', ('Secondary subtitle', 'Visible'): '显示第二字幕',
             ('Secondary subtitle', 'Increase delay'): '第二字幕延后 0.1 秒',
             ('Secondary subtitle', 'Decrease delay'): '第二字幕提前 0.1 秒',
             ('Secondary subtitle', 'Lines'): '跳到某一句字幕',
             ('Tools', 'Key bindings'): '搜索快捷键'}

src, dst = sys.argv[1], sys.argv[2]
out, parents, missing, translated = [], [], [], 0
for line in open(src, encoding='utf-8').read().splitlines():
    if not line.strip():
        out.append('')
        continue
    indent = len(line) - len(line.lstrip('\t'))
    fields = line.split('\t')[indent:]
    raw = fields[0].replace('&', '')
    while len(parents) > indent:
        parents.pop()
    title = BY_PARENT.get((parents[-1] if parents else None, raw)) or ZH.get(raw)
    if title is None:
        if re.fullmatch(r'[\d.:]+%|[\d.]+:\d+', raw):  # "25%"、"16:9" 这类数字标签不用翻译
            title = raw
        else:
            missing.append(raw)
            title = raw
    else:
        translated += 1
    rest = line.split('\t', indent + 1)[indent + 1] if len(fields) > 1 else ''
    out.append('\t' * indent + title + ('\t' + rest if rest else ''))
    if len(fields) == 1 or (len(fields) > 1 and not rest.strip()):
        parents.append(raw)
text = '\n'.join(out) + '\n'
text = text.replace('show-text "Reloading current file..."', 'show-text "正在重新载入当前文件…"')
open(dst, 'w', encoding='utf-8', newline='\n').write(text)
print('%d menu lines: %d titles translated to Chinese, %d not translated: %r'
      % (sum(1 for l in out if l.strip()), translated, len(missing), missing))
sys.exit(1 if missing else 0)
