# Third-Party Notices

BiliGet 的 Windows 单文件发行版内置了以下第三方程序：

## FFmpeg / ffprobe

- 版本：FFmpeg 9.1 essentials build（gyan.dev，静态构建）
- 来源：https://www.gyan.dev/ffmpeg/builds/
- 对应源码：https://github.com/FFmpeg/FFmpeg/commit/74e4393595
- 许可：GNU General Public License v3（全文见 `LICENSE-FFMPEG.txt`）
- 用途：合并 B 站 DASH 音视频流、封装字幕/封面/元数据、仅音频转码

发行版中的 `ffmpeg.exe` 与 `ffprobe.exe` 未作修改，按 GPLv3 随程序一并分发。
构建脚本 `build_exe.ps1` 会从上述来源下载并打包，本地缓存目录 `.cache/ffmpeg/` 不纳入版本控制。
