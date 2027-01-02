# B站多功能下载器 | BiliGet

一个原生桌面版 B 站视频下载工具：粘贴链接 → 勾选视频 → 选编码/清晰度 → 进队列 → 实时看进度。界面用 **PySide6（Qt）**，不依赖浏览器、不占端口、不起 HTTP 服务；下载引擎基于 **yt-dlp + ffmpeg**。

![BiliGet 界面截图](assets/screenshot.png)

## 功能

- **多种链接一次解析**：单视频（`BV` / `av` / 分 P）、收藏夹、合集、系列、UP 主投稿、`b23.tv` 短链，支持多行批量粘贴、自动去重
- **单个视频属于合集时**，弹窗询问是否展开整个合集
- **勾选表格**：全选 / 反选 / 仅有效 / 清空、按标题筛选、失效视频置灰，实时显示「已选 N / 总数」
- **下载选项**：视频编码（自动 / H.264 / H.265 / AV1）、清晰度（8K ~ 360P）、Cookies 配置、并发数 1–8、保存目录、文件名模板、多 P 下载全部；可勾选「跳过已存在」「记录下载存档」「嵌入字幕」「嵌入封面」「写入元数据」「仅音频（M4A/MP3）」
- **下载队列**：实时进度 / 速度 / 剩余时间 / 大小；单任务暂停 / 继续 / 取消 / 重试，右键菜单（暂停继续、取消、重新下载覆盖、打开所在文件夹、上移下移、删除）；全局暂停会连正在下载的任务一起停掉并保留断点；队列持久化到 `data/queue.json`
- **重新下载**：右键或已完成任务「重下」会强制覆盖旧文件，并绕过「跳过已存在 / 下载存档」
- **分类标签**：全部 / 下载中 / 已暂停 / 排队中 / 已完成 / 失败·取消
- **下载记录**：完成的下载写入 `data/history.json`，可在「下载记录」里回看、打开所在文件夹或清空
- **完成提醒**：下载完成会响铃、状态栏提示，窗口不在前台时弹系统托盘通知并闪烁任务栏
- **低速自动暂停**：总速度持续低于阈值时自动暂停，休息后自动恢复（阈值、持续时间、休息时长可调）
- **解析进度条**：批量链接、分页收藏夹/合集均显示解析进度
- **Cookies 管理**：界面内导入 Netscape 格式 cookies、后台一键测试登录状态与大会员
- **输入便利**：支持拖拽链接/文本到窗口、一键从剪贴板粘贴、剪贴板链接提示；自动记住窗口大小位置和下载选项
- **命令行 CLI**：不启动界面即可解析/下载/管理 cookies，所有命令支持 `--json`，stdout 只输出一份 JSON，方便 AI 与脚本调用

## 环境要求

- Python 3.9+
- [ffmpeg](https://ffmpeg.org/)（源码运行时需在 `PATH` 中，或放到项目目录下的 `ffmpeg.exe`；Windows 发行版已内置，可忽略）
- Python 依赖见 `requirements.txt`：`PySide6`、`yt-dlp`、`requests`

## 快速开始

### 直接下载 Windows 版

到 [Releases](https://github.com/ImLaPiGe/BiliGet/releases) 下载，均**已内置 FFmpeg / ffprobe**，无需另装：

- **单文件版** `BiliGet.exe`（v1.3.0，约 137 MB）：单个 exe，首次启动解压到临时目录，适合随手下载携带。
- **快速启动版** `BiliGet-QuickStart.zip`（v1.3.0，压缩包约 142 MB，解压后约 349 MB）：解压后运行文件夹里的 `BiliGet.exe`，不写临时目录、启动更快，适合经常使用。

两种版本首次运行数据都保存在 `%LOCALAPPDATA%\BiliGet`。

### 从源码运行

```bash
git clone https://github.com/ImLaPiGe/BiliGet.git
cd BiliGet
python -m venv .venv
.venv\Scripts\activate        # Linux / macOS: source .venv/bin/activate
pip install -r requirements.txt
python bili_gui.py
```

Windows 下也可以直接**双击 `启动.bat`**：没有控制台窗口，首次运行会自动创建 `.venv` 并按 `requirements.txt` 安装 PySide6 / yt-dlp / requests。若没找到 ffmpeg，加入队列前会弹窗提示（仍可继续，但高清合并/字幕封面/仅音频会失败或受限）。

## 命令行 / CLI（供 AI 与脚本调用）

CLI 不加载界面（不导入 PySide6），所有命令支持 `--json`：**stdout 只输出一份 JSON**，进度/日志走 stderr，适合 AI 稳定解析。默认读取 GUI 保存的设置和 cookies，下载使用临时数据目录，不会污染 GUI 的队列和下载记录。

调用方式：

```powershell
# 源码运行（推荐 AI 直接用这个）
python cli.py env --json
python cli.py resolve "https://www.bilibili.com/video/BV1GJ411x7h7" --cookie none --json
python cli.py download "https://www.bilibili.com/video/BV1GJ411x7h7" --out "D:\Videos\bilibili" --quality 720p --json

# Windows 发行版（BiliGet.exe 是窗口程序，请通过子进程管道捕获 stdout/stderr）
BiliGet.exe cli resolve "BV1GJ411x7h7" --json
BiliGet.exe download "BV1GJ411x7h7" --out "D:\Videos\bilibili" --json
```

> `BiliGet.exe` 默认是 `--windowed` 构建，从资源管理器或终端直接运行看不到控制台输出；AI/脚本请用 `subprocess.run(..., capture_output=True, text=True, encoding="utf-8")` 捕获。若需要终端直接显示，可用 `.\build_exe.ps1 -Console` 构建控制台版。命令前的 `cli` 可以省略（`BiliGet.exe resolve ...` 等价）。

### 子命令

| 命令 | 作用 | 常用参数 |
|---|---|---|
| `env` | 检查运行环境（ffmpeg/ffprobe/yt-dlp/数据目录/cookies 数量） | `--json` |
| `resolve` | 解析视频/收藏夹/合集/系列/UP 投稿链接并列出条目 | `--cookie NAME\|路径\|none` |
| `download` | 解析链接并下载所有有效条目到本地目录 | `--out/-o`、`--quality`、`--codec`、`--cookie`、`--limit N`、`--bvid BV`、`--all-pages`、`--force`、`--audio-only`、`--audio-format m4a\|mp3`、`--progress` |
| `cookies list` | 列出可用 cookies（内置 `cookies.txt` 与 `data/cookies/*.txt`） | `--json` |
| `cookies add NAME FILE` | 导入 Netscape `cookies.txt`，保存为 `data/cookies/NAME.txt` | `--force` |
| `cookies test [NAME]` | 测试 cookies 登录状态（调用 nav 接口） | `--json` |
| `cookies remove NAME` | 删除已导入的 cookies（不会删除程序目录的 `cookies.txt`） | `--json` |

`download` 关键行为（与 GUI「加入队列」保持同一口径）：

- 默认下载解析结果中的**所有有效条目**（失效/不可用条目会跳过并在 `summary.invalid_skipped` 计数）；可用 `--bvid`、`--limit` 限定。
- 多 P 视频默认每个分 P 建一个任务；`--all-pages` 改为每个视频一条 playlist 任务，交给 yt-dlp 展开全部分 P（对应 GUI 的「多P 视频下载全部P」）。
- 收藏夹/合集/系列/UP 主投稿会按标题自动创建子目录；批量多链接若只来自一个来源用来源名作为子目录，否则统一放入「批量下载」。
- `--force` 强制重新下载：忽略「跳过已存在」和下载存档并覆盖旧文件。
- `--cookie` 省略时沿用 GUI 设置里的 cookies（为空则自动使用第一个可用 cookies）；`--cookie none` 强制匿名（最高 720P）。
- 仅音频（`--audio-only`）和显式要求嵌入字幕/封面时需要 ffmpeg；找不到 ffmpeg 会直接报错，普通下载则给出 `warnings` 后继续尝试。
- 默认并发数来自 GUI 设置（1–8），可用 `--concurrency` 覆盖；CLI 关闭 GUI 的「低速自动暂停」以免后台等待。

### JSON 输出约定

成功（`--json`）：

```json
{
  "ok": true,
  "command": "download",
  "version": "1.3.0",
  "data": {
    "kind": "video",
    "download_dir": "D:\\Videos\\bilibili",
    "summary": {"total": 1, "done": 1, "skipped": 0, "failed": 0, "canceled": 0, "invalid_skipped": 0, "dropped": 0, "invalid_or_pending": 0},
    "tasks": [
      {"id": "…", "bvid": "BV…", "page": 1, "title": "…", "status": "done", "filepath": "D:\\Videos\\bilibili\\…mp4", "files": ["…"], "error": "", "force": false}
    ],
    "errors": [],
    "warnings": [],
    "options": {"quality": "720p", "codec": "h264", "audio_only": false, "all_pages": false, "force": false, "concurrency": 3}
  }
}
```

失败/部分失败：`{"ok": false, "command": "...", "version": "...", "error": {"type": "...", "code": "...", "message": "..."}}`；`download` 有任一任务失败时 `ok=false` 且仍带 `data`（含 `summary` 与每个任务的 `status`/`error`）。

退出码：`0` 成功（`download` 要求所有任务为 `done` 或 `skipped`）；`1` 运行失败/部分下载失败；`2` 参数错误；`130` 被 Ctrl+C 中断。

`download --progress --json` 会每秒向 stderr 输出一行 JSON Lines 进度事件（`{"event":"progress","tasks":[...]}`），stdout 仍只在最后输出一份结果 JSON。

### 打包 Windows exe

```powershell
.\build_exe.ps1
```

生成 `dist\BiliGet.exe`（单文件，约 137 MB，内置 `ffmpeg.exe` / `ffprobe.exe`）。构建脚本首次会把 FFmpeg essentials 静态版下载到 `.cache\ffmpeg\`（约 114 MB 压缩包，不入库）；也可以 `.\build_exe.ps1 -FfmpegDir D:\ffmpeg\bin` 指定本地已有的 `ffmpeg.exe` / `ffprobe.exe`。冻结版数据保存在 `%LOCALAPPDATA%\BiliGet`，不会写进临时目录。

构建快速启动版（onedir，免解压启动）：

```powershell
.\build_exe.ps1 -QuickStart
```

生成 `dist\BiliGet-QuickStart\BiliGet.exe`（目录形式，约 349 MB）并自动打包为 `dist\BiliGet-QuickStart.zip`（约 148 MB）。

内置的 FFmpeg 采用 GPLv3 许可，详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) 与 [LICENSE-FFMPEG.txt](LICENSE-FFMPEG.txt)。

### 运行测试

```bash
python -m unittest discover -s tests -v
```

## 使用说明

### ① 解析地址

多行输入框，一次可粘贴多个链接（换行 / 空格 / 逗号分隔都行），自动去重。支持：

| 类型 | 支持的链接 |
|---|---|
| 单视频 | `bilibili.com/video/BV1xx…`、`BV1xx…`、`av123456`、带 `?p=3` 的分P |
| 收藏夹 | `space.bilibili.com/UID/favlist?fid=MEDIA_ID` |
| 合集 | `space.bilibili.com/UID/channel/collectiondetail?sid=SEASON_ID` |
| 系列 | `space.bilibili.com/UID/channel/seriesdetail?sid=SERIES_ID` |
| UP 主投稿 | `space.bilibili.com/UID` |
| 短链 | `b23.tv/xxxx`（自动跟随跳转） |

### ② 选择要下载的视频

表格列出标题、UP 主、时长，每行前有复选框，失效视频自动置灰。

### ③ 下载选项

- **视频编码**：自动 / H.264(AVC) / H.265(HEVC) / AV1（某编码在该分辨率不存在时自动回退）
- **清晰度**：8K / 4K / 1080P60 / 1080P / 720P60 / 720P / 480P / 360P / 最高
- **保存目录**：输出结构 `<保存目录>/<收藏夹或合集名>/<标题> [BV号].mp4`，单视频直接放在保存目录
- **文件名模板**：yt-dlp 语法，默认 `%(title).80B [%(id)s]`

### ④ 下载队列

进度条单调递增（音视频双流切换不倒退）。底部为运行日志，队列状态自动保存。

## Cookies（下载 1080P60 / 4K 必需）

1. 点右上角 **Cookies**；
2. 用浏览器扩展 *Get cookies.txt LOCALLY* 导出 `bilibili.com` 的 `cookies.txt`；
3. 粘贴到文本框，起个名字，点「保存并测试」——会直接告诉你是否登录成功、是否大会员；
4. 在「③ 下载选项 → Cookies」里选中它。

未登录时最高只能下 720P。cookies 只保存在本地 `data/cookies/`（已加入 `.gitignore`，不会被提交）。

## 目录结构

```
BiliGet/
├── 启动.bat             Windows 一键启动（保持纯 ASCII + CRLF）
├── build_exe.ps1        PyInstaller 单文件 exe 构建脚本（自动下载并内置 FFmpeg）
├── THIRD_PARTY_NOTICES.md  第三方组件说明（内置 FFmpeg GPLv3）
├── bili_gui.py          程序入口（无参数启动 GUI；带参数转 CLI / --run-ytdlp 隐藏入口）
├── cli.py               命令行入口（resolve/download/cookies/env，支持 --json，不依赖 PySide6）
├── ui_main.py           主窗口：解析区 / 选择区 / 选项区 / 队列 / 日志 / Cookies 对话框
├── theme.py             浅蓝白主题（QSS + 调色板）
├── core/
│   ├── bili_api.py      B站接口：URL 解析、收藏夹/合集/系列/投稿枚举、WBI 签名
│   └── downloader.py    下载队列：yt-dlp 子进程、进度解析、并发/取消/重试
├── assets/
│   └── screenshot.png   界面截图
├── data/                运行时生成：settings.json / queue.json / cookies/（不入库）
└── downloads/           默认下载目录（不入库）
```

下载存档按下载目录隔离（`<保存目录>/.biliget-archive.txt`），换目录不会误判为已下载。

## 常见问题

**Q：提示"目录不可写"？**
某些受保护位置（`C:\`、`D:\` 根目录、`Program Files`）普通进程没有写权限，请选一个自己的文件夹。

**Q：下载失败、提示 412 或风控？**
降低并发数（改成 1–2），或确认 cookies 有效。B 站对匿名高并发比较敏感。

**Q：想要别的分辨率/编码组合？**
改 `core/downloader.py` 里的 `QUALITIES` / `CODECS` 字典，界面下拉框会自动跟着变。

**Q：`启动.bat` 报"不是内部或外部命令"？**
说明文件编码被改坏了，该文件必须是纯 ASCII + CRLF，不要在里面写中文。

## 说明

- 视频仅限个人学习与备份用途，请遵守 B 站用户协议与版权规定；下载内容的版权归原作者所有。
- 本项目与哔哩哔哩官方无关。
- 本项目仅供学习交流，因使用本工具产生的任何后果由使用者自行承担。

## 许可

[MIT License](LICENSE)
