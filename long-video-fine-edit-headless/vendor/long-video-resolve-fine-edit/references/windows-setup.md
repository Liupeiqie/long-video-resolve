# Windows 环境配置与首次上线核验指引

当前 Skill（`long-video-resolve` 粗剪 ＋ `long-video-resolve-fine-edit` 精剪）已原生兼容 **Windows 10/11 + macOS** 双端工作。55 张静态透明飞标贴图（`1920×1080 RGBA`）在 Windows 与 Mac 上像素完全一致；其余动态飞标、正文字体核验、用户级字体安装和文件锁已适配 Windows。

## 1. 基础环境准备（一次性）

1. 安装 **Python 3.11 或 3.12（64 位）** 与 **FFmpeg**（确保命令行运行 `python --version`、`ffmpeg -version` 和 `ffprobe -version` 均正常返回）。
2. 配置 DaVinci Resolve Studio Scripting 环境变量（PowerShell，当前会话测试或写入用户环境变量）：
   ```powershell
   $env:RESOLVE_SCRIPT_API = "$env:PROGRAMDATA\Blackmagic Design\DaVinci Resolve\Support\Developer\Scripting"
   $env:RESOLVE_SCRIPT_LIB = "$env:ProgramFiles\Blackmagic Design\DaVinci Resolve\fusionscript.dll"
   $env:PYTHONPATH = "$env:RESOLVE_SCRIPT_API\Modules;$env:PYTHONPATH"
   ```
   > 若使用系统环境变量界面（`sysdm.cpl` -> 高级 -> 环境变量 -> 用户变量），将上述三项永久添加后重开终端与达芬奇。

## 2. 授权字体核验与用户级安装

按仓库根目录 `AGENTS.md` 完成安装后，在精剪 Skill 的 `vendor/long-video-resolve-fine-edit` 目录运行以下命令。

```powershell
python scripts\fine_fonts.py check --locale all
python scripts\fine_fonts.py install --locale all
```

- **Windows 系统自带字体**（位于 `C:\Windows\Fonts\` 的 `Arial`、`Calibri`、`Impact`、`Microsoft YaHei`、`Nirmala UI`、`Times New Roman`）在家族、字形与 PostScript 一致时自动判定为 `system-compatible` 并直接放行，不覆盖系统目录。
- **其余授权字体**（`Noto Sans SC`、`Monaco`、`Myanmar MN`、`Myanmar Sangam MN`、`Noto Sans Myanmar`、`Noto Sans Tamil`、`Heebo`、`Phosphate`、`PT Mono`、`PT Serif Caption`、`Sarasa UI SC` 等）将复制到 `%LOCALAPPDATA%\Microsoft\Windows\Fonts`，写入当前用户注册表 `HKCU\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts`（**无需管理员权限**），并通知系统字体缓存刷新。
- 执行安装后，**必须完全退出并重启 DaVinci Resolve Studio**，再重新运行 `python scripts\fine_fonts.py check --locale all` 确认状态为 `ready`。

## 3. Windows 实机首次冒烟验收（必做）

虽然 24 份授权字体（含全部复杂语种 OpenType `GSUB`/`GPOS` 表与 26 种字形）与脚本锁定机制已在离线环境完成严格核验，但**Windows 达芬奇实际渲染受 DirectWrite 字体命名与字体缓存影响**。请在首次使用的 Windows 电脑上完成一次 3 分钟冒烟测试（在「精剪模板测试（归档）」隔离工程执行，不动正式课程）：

1. 运行 `python scripts\fine_title_pack.py check --locale mn --fonts`（确认 Resolve `FontManager` 可见全部指定字体，无缺失）。
2. 对 `mn`（蒙语）、`my`（缅甸语）、`he`（希伯来语）各跑一次 `fit_course` 并检查导出的预览静帧；若个别变量字体或移植字体在 Windows Resolve 下拉名有差异，请将 `check` 返回的 JSON 发出即可精确适配，**严禁手工凑节点或退回基本字幕轨**。
3. 使用「项目目录/<课程名>」与同级「成品目录/<课程名>」时注意 Windows 路径权限，勿使用符号链接目录。
