<div align="center">

# 电视同步小窗（tv-sync）

**让家里的电视播放视频，同时电脑上有个小窗和它同步；也是一个能真正控制电视的中文小遥控器。**

投播 · 电视镜像 · 电脑投屏 · 遥控 · 弹幕

![Version](https://img.shields.io/badge/version-V1.5.4-19c8b9.svg)
![Platform](https://img.shields.io/badge/platform-Windows-brightgreen.svg)
![TV](https://img.shields.io/badge/TV-%E6%B5%B7%E4%BF%A1%20VIDAA%20Android%209-orange.svg)
![Python](https://img.shields.io/badge/Python-3.13-3776ab.svg)

</div>

---

## 项目简介

在 Windows + 海信 VIDAA 电视（Android 9）上开发并实测，当前版本 **V1.5.4**。

| 空闲 | 投播进行中 |
| --- | --- |
| ![空闲](docs/idle.png) | ![进行中](docs/running.png) |

### 原理

- 推送和同步走 DLNA：电脑临时起一个 HTTP 服务把视频提供给电视，电视自己解码（画质无损）；电脑上的 mpv 小窗不断读取电视上报的播放进度并跟随。
- 音量、静音、关机走电视自带的按键服务（端口 7778/7779），等同按实体遥控器。投屏接口自带的音量和静音在这台电视上是另一套，数字会变、电视却照常出声，所以没有用它。
- 镜像用 [scrcpy](https://github.com/Genymobile/scrcpy)，经电视的安卓调试接口取画面。

## 主要功能

### 📺 在电视上播放视频

选电脑上的一个视频，电视播放，电脑小窗同步跟播。两边可以互相操作——在小窗里暂停、拖进度条，电视跟着变；用遥控器在电视上暂停或换内容，小窗也跟着变。支持播放中无缝换片、同目录「上集 / 下集」与播完自动连播、以及断点续播记忆（按 `0` 可从头播放）。

### 🔁 跟随电视正在播放的内容

电视在播什么（投屏到电视的），小窗就跟什么，电视换了内容自动跟上。

### 🪞 镜像电视的全部画面

电视自带 App、直播、外接设备的画面都能镜像到电脑上，不只是投屏内容。支持三档画质预设（省流 / 流畅 / 清晰）和意外断线自动重连。

### 🖥️ 电脑投到电视（复制屏 / 扩展屏 + 系统声音）

把电脑主屏幕或第二块扩展屏的实时画面，连同 Windows 系统声音一起低延迟投送到电视端（内置伴侣端 `ScreenActivity` 原生硬解，无需在电视装第三方接收软件）。画质分五档：流畅 (720p30)、高清 (1080p30)、极速 (720p60) 是标准档，性能 (1080p60)、极限 (4K60 HEVC) 是性能档。点「电脑投屏」打开面板可以选显示模式和画质；主界面「电脑投屏」行右侧的「性能」开关在标准档和性能档之间一键切换，并记住两侧各自上次用的档位（第一次点切到性能 1080p60）；右键菜单里还有「立即极限 4K60 HEVC 投屏」。有显卡硬编（NVIDIA / Intel / AMD）时优先用它，没有就用 CPU 编码；性能档在主屏上还优先用 DXGI 抓屏，环境不支持时自动回落。状态栏会显示实际用上的分辨率、帧率和编码通道。**复制屏开箱免驱；扩展屏搭配开源 Virtual Display Driver (VDD) 使用**，停止时自动安全切回单屏防止窗口停留在虚拟屏上。

### 🔗 独立电视信息链接模块 (`tv_connector.py`)

遥控器顶栏「连接」可打开「电视连接中心」，支持多网卡 SSDP + ARP + 高并发端口探测极速扫描同网段电视、5 项联机体检、DHCP 换 IP 后按 MAC 自动重定位、以及生成/导入 `tvsync://tv?...` 快速连接码；同时适配 PyInstaller 封装打包。

### 🎛️ 遥控电视 & 定时暂停/定时关机（V1.5.4 实时液态玻璃）

主界面遵循深色液态玻璃视觉基线（`24` 阶 smoothstep 上黑下透背景遮罩、18px 光学微折射浮窗轮廓、纯白透明度阶梯玻璃卡片、`#73F94C / #FFCC00 / #FF453A` 三段语义色、`6px` 分段式真实音量进度条）：包含横排媒控舱（快退 10 秒 / 暂停继续 / 快进 10 秒）、音量控制行（静音图标 / 音量− / 分段音量条 / 音量+）、后台自动对齐状态、3 行极简模式入口（`投播` / `电视镜像` / `电脑投屏`，行内右侧自带「性能」一键开关胶囊）与悬浮说明；右键或长按 0.4 秒「暂停/继续」或「关机」可设定时并弹出双色语义倒计时胶囊；仅开启「电视镜像」时解锁底部「电视键▾」（方向/确认/返回/主页/菜单/信号源），避免无画面时盲操。

### 💬 电视顶部滚动弹幕

点「弹幕」输入任意中文或提醒，首次会自动静默部署约 20 KB 无桌面图标伴侣微应用（`android-banner/` 开源构建）并自动授悬浮窗权限，电视播自带 App 或投屏时会在顶部平滑滚动显示，支持设置时长、字号、速度及最近短语一键重发。

### 🪟 小窗与多设备记忆

记住同步小窗与镜像小窗的位置/尺寸，支持在「设置」里切换多台 DLNA 电视或手动输入电视 IP 直连。

## 技术栈

| 层级 | 技术选型 |
|:---:|:---|
| 桌面端与界面 | Python 3.13 + Tkinter（液态玻璃中文小遥控器） |
| 投播与同步 | DLNA / HTTP Range + mpv（`mpv-conf/menu.conf`） |
| 镜像与电脑投屏 | scrcpy + FFmpeg（DXGI / 硬编 / WASAPI Loopback）+ 可选 VDD |
| 电视伴侣端 | Android 原生 Java（`android-banner/` → `tv-banner.apk`） |
| 构建与测试 | GitHub Actions CI + 离线单测 / 9 场景仿真（`_tests/`） |

## 下载安装

### 需要什么

- 电脑：Windows，Python 3.13（安装时勾选 tcl/tk），以及下面两个第三方程序。
- 电视：支持 DLNA 投屏。要用镜像和真实音量读数，还得在电视上打开 **USB 调试**（设置 → 关于本机 → 连按几次“版本号” → 开发者选项），并在电视上允许这台电脑调试。

### 安装

1. 取得本仓库。
2. 下载 [mpv](https://mpv.io/)（Windows 版）放进 `mpv\`，保证 `mpv\mpv.exe` 和 `mpv\mpv.com` 在。实测用的是 v0.42.0。
3. 下载 [scrcpy](https://github.com/Genymobile/scrcpy)（Windows 版）解压到 `scrcpy\`。实测用的是 5.0.1。
4. 若需使用「电脑投到电视」，下载 [FFmpeg](https://ffmpeg.org/download.html)（Windows Essentials 版）将 `ffmpeg.exe` 放进 `ffmpeg\` 或加入系统 `PATH`；若需单物理屏启用「扩展屏」，安装开源 [Virtual Display Driver (VDD)](https://github.com/MikeTheTech/Virtual-Display-Driver/releases/latest)（程序内也可直接引导安装）。
5. 镜像、弹幕与电脑投屏要用到 adb：把 [Android 平台工具](https://developer.android.com/tools/releases/platform-tools)装到 `%LOCALAPPDATA%\Android\Sdk\platform-tools\`（程序优先用这里的 `adb.exe`，找不到才用 `scrcpy\` 里自带的）。

`mpv\`、`scrcpy\`、`ffmpeg\` 不在仓库里，它们体积大，各有自己的许可。

## 操作说明

- 把视频拖到 `拖动视频到这里.bat` 上：直接开始推送（也可以给它建个桌面快捷方式）。
- 直接打开 `拖动视频到这里.bat`：打开遥控器，从里面选。
- 命令行：`python tvsync.py 视频.mp4`，或 `python tvsync.py` 不带参数进入跟随模式；加 `--console` 用命令行方式操作，`--no-resume` 跳过续播，`--no-auto-next` 关闭自动连播，`--version` 看版本。

## 使用边界

- 跟随模式只能跟上“投屏”到电视的内容；电视自带 App、机顶盒/直播、U 盘里的内容读不到，那些要用镜像。
- 镜像没有声音（这台电视是 Android 9，不支持声音转发），声音由电视出。
- 镜像的流畅度取决于电视的编码能力和网络。现在的参数（30 帧、3 Mbps）是保守值，还没有针对具体机型调优。
- 电视自带 App 里带版权保护的视频，镜像出来可能是黑屏，没有验证过。
- 电脑投屏的输出分辨率不会超过电脑屏幕本身的分辨率：屏幕不到 4K 时，「极限」档输出的就是屏幕的分辨率。
- 「极限」档用 HEVC 编码，需要电视支持 HEVC 硬解；电脑没有 HEVC 硬编时会自动改用 H.264。
- 关机后电视进入待机，网络服务会停，这个软件联系不上它：开机要用实体遥控器。

## 开发指南

### 封装与独立链接模块用法

- **单独使用连接模块 CLI**（可用于快速接入或体检同一局域网下的电视）：
  - `python tv_connector.py scan [--deep]`：扫描同网段电视与可用能力
  - `python tv_connector.py link 192.168.1.66`：生成可复制的 `tvsync://tv?...` 快速连接码
  - `python tv_connector.py info <IP 或 tvsync://>`：查看电视档案与 5 项联机体检
- **PyInstaller 封装建议**：`pyinstaller --noconfirm --windowed --name TVSync --add-data "assets;assets" --add-data "mpv-conf;mpv-conf" tvsync.py`，再把 `mpv\`、`scrcpy\`、`ffmpeg\`（及可选 `vdd\`）放到生成的程序同级目录即可运行，`tv_connector` 会自动识别 `_MEIPASS` 与便携配置目录。

### 测试

| 脚本 | 测什么 | 需要电视开着吗 |
| --- | --- | --- |
| `_tests/unit_test.py` | 离线单元测试：协议解析、原子配置与日志滚动、TUN 网卡过滤、HTTP Range/DLNA、mpv 回收、串行按键、ADB 安全清理、GUI 纯逻辑 | 不需要 |
| `_tests/sim.py` | 离线仿真：假电视 + 假小窗，跟随、跳转、卡顿、暂停、音量按键、结束镜像共 9 个场景 | 不需要 |
| `_tests/sim_real.py`、`sim_watch_real.py`、`sim_kill_real.py` | 真播放器配假电视的补充场景 | 不需要 |
| `_tests/gui_test.py` | 遥控器界面的全流程：静音/音量真实生效、镜像启停、关机键 | 需要；关机指令只发给替身，不会真的关电视 |
| `_tests/live_*.py` | 在真电视上实际播放的联调 | 需要，会出声 |

真机联调测试默认连接占位地址 `192.168.1.100`，实际联调时请通过环境变量 `TVSYNC_TV_IP` 指定你家电视的局域网 IP。

### 版本

版本号写在 `tvsync.py` 的 `__version__` 里，和 git 标签一一对应（`V1.0.0` ↔ `v1.0.0`）。

## 项目结构

```
tv-sync/
├── tvsync.py            # 核心：找电视、推送、同步循环、按键、镜像与伴侣端部署
├── tv_connector.py      # 独立电视信息链接模块：极速扫描、MAC 防漂移、tvsync:// 连接码、封装路径
├── tvsync_display.py    # Windows 显示器枚举、VDD 虚拟显示器驱动检测与拓扑安全切换
├── tvsync_cast.py       # 电脑画面（FFmpeg H.264）+ 系统声音（WASAPI Loopback）推流会话
├── tvsync_gui.py        # 中文图形界面（磨砂小遥控器 + 连接中心/电脑投屏/定时/弹幕/设置窗口）
├── android-banner/      # 电视无图标伴侣微应用源码（顶部弹幕服务 + TVSC 硬解接收端，纯原生 Java）
├── assets/              # 内置云端编译签名的 tv-banner.apk
├── 拖动视频到这里.bat    # 启动入口
├── mpv-conf/
│   └── menu.conf        # 小窗的中文右键菜单（由 mpv 自带的菜单文件翻译而来）
├── _tests/              # 测试和辅助脚本
└── docs/                # 截图
```

## 来源与致谢

- 播放器：[mpv](https://mpv.io/)；`mpv-conf/menu.conf` 由 mpv 自带的菜单文件翻译而来，沿用它的许可。
- 镜像：[scrcpy](https://github.com/Genymobile/scrcpy)。
- 电视按键服务：键名和关机的做法来自电视自带应用里的键名表和它的网页遥控器；另参考了 [hassbian 社区的讨论](https://bbs.hassbian.com/thread-33446-1-1.html)。

## 许可证

本项目源码采用 [MIT License](LICENSE) 开源；`mpv-conf/menu.conf` 翻译自 mpv 内置菜单文件并沿用其许可；用户自行下载的 `mpv`、`scrcpy`、`ffmpeg`、`VDD` 遵循各自原协议。
