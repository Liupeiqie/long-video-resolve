# 本机运行环境的发现

分发包不携带用户名、课程路径或模型权重。已配置机器优先使用 `long-video-resolve-python` 启动器；它通常位于 `~/.local/bin/`，读取 `~/.long-video-resolve/env.sh`。指定解释器也可由 `LONG_VIDEO_RESOLVE_PYTHON` 给出，所有阶段必须使用同一个Python ≥3.10。

本机安装记录在 `~/.long-video-resolve/`：

- `environment.json`：环境默认值，不是含有stages的完整课程配置。
- `requirements.lock.txt`：实际依赖版本。
- `installation-report.json`：本机安装核验结果。
- `env.sh`：FFmpeg路径、Resolve官方SDK环境及 `PYTHONUTF8=1`。

在实际可执行的本机会话读取记录后，运行当前工作副本的 Runner。先验证解释器、FFmpeg/ffprobe、声明模块、本地模型文件及官方 SDK 模块；活跃 SDK 连接在各 SDK 阶段内检查，不阻断独立文件分析。模块缺失按依赖失败报告，会话暂不可用记 `paused-resolve`；两者不能混称用户停止或正在占用。连接成功也不能跳过工程身份、现场指纹、渲染和人工占用检查，不以 `GetVersion` 成功证明可写。不要凭历史安装记录跳过预检，也不要在无法执行本机命令的环境伪造预检结论。可选声纹只在操作者指定本地模型和本课角色参考窗口后启用；不隐式下载权重。

未配置的机器按[安装与执行](setup.md)准备。将实际安装目录传入命令，所有项目、模型和媒体路径都来自本轮清单，不从某台机器的历史课程推断。
