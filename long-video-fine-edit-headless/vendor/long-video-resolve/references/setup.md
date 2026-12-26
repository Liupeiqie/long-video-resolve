# 安装与执行

首次安装时，将整个 `long-video-resolve` 目录放进 Codex 的 skills 目录并重新加载，即可用 `$long-video-resolve`；保留相对路径。已经配置且本次指定工作副本时，直接用该副本和现有启动器，不改用可能落后的安装副本，不重复安装。以下安装步骤不作为每次接单的前置任务。

准备 DaVinci Resolve Studio、Python 3.10 或更新版、FFmpeg（含 ffprobe），使用 `python -m pip install -r requirements.txt` 安装分析依赖。启动 Resolve，在偏好设置允许本机外部脚本。按所装 Resolve 的官方 SDK 说明把 `Developer/Scripting/Modules` 加入 `PYTHONPATH`，保留系统所需的脚本库设置。Python 中调用 `DaVinciResolveScript.scriptapp("Resolve")`，确认能读取版本。手动确认 Resolve 打开了正确的项目库。可选声纹只读取操作者明确指定的本地 SpeechBrain ECAPA 模型，依安装指南准备 SpeechBrain、PyTorch 和匹配的音频依赖。模型、账户、媒体和凭据由使用方提供。

已验证环境为 macOS 上的 Resolve Studio 21.2。自动时间线写入支持整数恒定帧率、单路立体声、Resolve 支持的项目分辨率。Resolve 有时会把不支持的宽高改为默认值，出现差异先核对项目设置。其他帧率布局、更多源声道和平台应在独立素材上复验。当前已有真实 SDK 的三轴和锚点回读验证，实片全自动角色判定及后续确认的导出预设仍需验证。二号粗剪不做观众补镜。

### 对话模型不接受音频输入时

2026-11-19 的实测中，Codex 线程两次以 HTTP 400 `invalid_request_error`、`param=input`、`Audio input is not available.` 结束。续跑对话确认此前把剪接出来的音频片段直接送入当前不支持音频输入的模型请求，后端因此拒绝；这是模型/会话模态不匹配，不是 Resolve SDK、麦克风、FFmpeg 或源视频的故障。不要原样重发同一音频，也不要归因到本地组件。

后续处理音频时，不把原始音频/视频音轨放进不支持音频输入的对话请求。用本地工具产出转写、VAD 区间、声纹比较、声音事件和时间戳，再将文字及结构化结果交给 Codex。证据不足的短区间先做定点机器复扫，仍有疑点才保留并标记 `needs-evidence`。联合机器证据充分可完成自主验收。出现该 400 后保留已完成回执，只从第一个未完成阶段恢复；只有纯文字请求也持续失败时才另开纯文字续跑并记录运行 ID。该回退能绕开音频输入不兼容，不能声称修复上游模型能力。

常规课程由 Agent 使用[接单清单与续跑入口](execution-chain.md)，下列命令用于定点排障，其中旧分步写入接口可能导出备份 DRP。未获导出同意时用内置课程入口。每个阶段使用同一指定Python。联合证据充分即可自动推进并完成当前轴的验收。

## 命令

以下路径使用当前课程自己的文件。每个内容类型独立执行，输出父目录按既有规范创建。先判有无口译：无口译仅跳过口译专用发声检测，按同等标准提供清理需要的证据和取舍表，不伪造音轨证据。

```sh
python scripts/course_plan.py init --root projects --date 2026-01-02 \
  --date-reference '课程时间表.xlsx / 讲座 / 12' --place 城市 --institution 机构 \
  --title 课程标题 --content 演讲 --language 蒙语 --video source.mp4 --srt source.srt
python scripts/scene_detection.py scan source.mp4 --report scan.json --checkpoint-dir checkpoints
python scripts/course_plan.py scenes --course course.json --scan scan.json --review reviewed-cuts.json \
  --classes classes.json --output scenes.json
python scripts/resolve_course.py 01 --course course.json --scenes scenes.json
# 仅在口译专用取证需要时运行；无口译不跑全片口译检测。
python scripts/speech_evidence.py inventory --course course.json --output speech.json
python scripts/resolve_revision.py capture --output current01.sdk.json
python scripts/course_plan.py edit --course course.json --scenes scenes.json --decisions decisions.json --snapshot current01.sdk.json \
  --caption edited.srt --output edit.json
python scripts/resolve_course.py 02 --course course.json --scenes scenes.json --edit edit.json --caption edited.srt --snapshot current01.sdk.json --revision-plan scoped-plan.json
python scripts/resolve_course.py anchors --course course.json --scenes scenes.json --edit edit.json \
  --caption edited.srt --anchors anchors.json --snapshot final02.sdk.json --revision-plan anchor-scope.json
python scripts/resolve_course.py 03 --course course.json --scenes scenes.json
```

`course.json` 替换为第一条命令打印出的清单路径。若本轮扫描没有待审项且经画面核验，可省略 `--review`。可运行 `scene_detection.py cuts` 取得已核定帧。两轨按核定切点一次性写入一号轴。二号优先，完成后再从一号轴提取三号。保持单一 Resolve 实例的写入锁。字幕译制等文件任务可并行。写入结果未知时先回读已有轴。输入变化时按既有版本机制保留证据，定点返修不另建无关工程或序列。对于多门课程，逐个生成清单后并行调度扫描，按本机资源控制 worker，避免每门课程重复占满 CPU。断点目录按源身份、分块、FFmpeg 版本及检测参数复用已完成的全帧粗检块，定帧和覆盖交叉验收重新执行。

## 输入结构

所有区间使用零起点整数原帧、右端不包括在内。SHA256 以原文件字节计算。先完成内容核对再填写证据。

- 切点复核 `reviewed-cuts.json` 包含 `scan_sha256`，以及 `decisions: [{"frame": 150,"action": "keep","reason": "真实换镜"}]`。误切填 `reject`。核定帧来自当前原片。
- 镜头分类 `classes.json` 包含 `scan_sha256` 和 `shots`。每项为 `{"start": 0, "end": 150, "class": "lecturer", "evidence": "该镜头主体为主讲人"}`，逐切点覆盖全片。其他类别为 `audience`、`insert`、`other`。
- 发声取证 `speech_evidence.py inventory` 输出完整音轨的 VAD 候选。已有全片缓存时，使用 `speech_evidence.py voice --course course.json --model 本地模型目录 --voice-windows windows.json --output voice.json` 只比对需要核实的窗口。样本清单含 `course_sha256`、一号 `baseline_fingerprint`、`references`（角色到参考窗口数组），及用于比较的 `windows`。每个窗口含 `start`、`end` 和可选 `channel`（`mix`、`left`、`right`）。默认先用[批量局部取证入口](interpretation.md#原声语种与批量局部取证)汇总去重并准备争议原声；不要为已核窗口逐段重复提取。以下旧工具仅作局部排障：轨道重叠、低信噪和独白边界可用 `speech_evidence.py clip --video source.mp4 --start 40 --end 48 --output check.mp4` 取得动态核查片段。确认样本及关联依据留在项目内。
- 取舍表 `decisions.json` 含 `scenes_sha256` 和 `turns`。区间相邻、连续、完整覆盖原片。每行写 `start`、`end`、`speaker`、`action`、`reason`、`purpose`，并分别提供 `actual_speakers/picture_subjects/voice_tracks/lip_sync_subjects` 列表。取证表同时绑定 `baseline_snapshot_sha256` 和 `baseline_fingerprint`。角色值为 `lecturer`、`interpreter`、`host`、`audience`、`multiple`、`other`、`none` 或 `unknown`。删除纯口译时使用 `speaker: interpreter`、`purpose: repeat_interpretation`、`role_confirmed: true`、`overlap: false`、`protected: false`，并填写 `evidence` 的 `subtitle`、`audio`、`role_match`、`picture`、`repeats` 五项文字证据。该段相交的纯口译字幕填写 `interpreter_cue_ids`。空片头例外为从0开始、`speaker: none`、`purpose: empty_intro`、`protected: false`，并记录声音和画面。存在待复核时输出保持为工作副本。
- 锚点 `anchors.json` 含 `edit_sha256` 和 `anchors`。每行填粗剪轴 `frame`、唯一 `event_id`、`name`、`evidence` 及 `kind`（`display`、`specific_gesture`、`interaction_resume`、`user_requested`、`speaker_boundary`）。点锚只占必要起始帧。无字幕互动使用 `no_subtitle_interaction` 和 `duration`；范围标记按[独立锚点阶段](resolve-workflow.md#分支锚点与验收)处理。保留人工白标由脚本随删剪移位。
- 分段源素材由 `init --part 1` 等生成相应名称。若分段仅发生在 Deliver，不拆分一号轴。统一按原一号的二号粗剪版本安排分段。
- 本地最终验收直接在当前二号轴集中查看；不为验收先导出预览。已有经允许生成的同版预览时，可用 `course_plan.py accept --edit edit.json --review review.json --preview preview.mp4 --revision-report independent-review.json --output accepted.json`。记录含 `edit_sha256`、`preview_sha256`、`covered_output_frames: [0, 终点帧]`、`residual_interpretation`、`retained_speech_verified`、`speech_review_evidence`，及 `joins` 下每个实际接头的 `frame`、`speech_intact`、`picture_pass`、`av_subtitles_in_sync`、`evidence`。按实际查看顺序填写，脚本核对覆盖、缺漏及文件绑定。


## 锚点与用户反馈放行

二号删剪稳定后独立执行锚点，有口译或尚不确定的片子先完成[残译回查](interpretation.md#二号交付前的残译回查)。锚点证据随粗剪保存，由[目标语定稿后的合并](translation-review.md#目标语定稿后的合并与调时)继承。对角色切换、互动或禅修后的恢复、展示和内容相关动作及用户指定帧进行全片检查。用户指定“区间结束、下一画面第一帧”时按该首帧记录。后续删剪时更新锚点映射。

运行 anchor_review.py snapshot --output snapshot.json 回读当前轴。审查表绑定 snapshot_sha256 和 timeline_id。coverage 的 frames 覆盖全片，speakers、interaction_resume、display_and_specific_gestures 均登记完成。feedback 逐条提供 marker_frame（字符串）、status（resolved、accepted或待办）、evidence。anchors 逐条含 frame、purpose、evidence 与现场 marker 完整属性，required_user_anchor_frames 列用户指定帧。确实无需锚点的课程提供 zero_anchor_reason。purpose 使用 user_requested、speaker_boundary、interaction_resume、display、specific_gesture。

运行 anchor_review.py check --snapshot snapshot.json --review anchor-review.json --output anchor-checked.json。course_plan.py accept 的审查表须提供 anchor_snapshot 和 anchor_review 两个路径。遗漏锚点、漏反馈、尚有待办或输入版本不符时拒绝最终验收。Deliver 入队另须[人工验收通过并明确同意](delivery.md)。中断恢复逐项检查锚点写入和回读，不能以三轴存在代替完成。

删口译/锚点执行的现场预检、定点计划和独立验收详见[Resolve现场修订接口](resolve-revision.md)。脚本回读与真实听看分别放行；历史回归不授权当前写入。


## 版本迭代与验证

后续更新沿用 `long-video-resolve` 名称，递增 RC 编号，同步更新 `SKILL.md` 标题与 `PACKAGE.json` 版本，重新计算清单内逐文件 SHA-256 并记录本版验证范围。更新全局安装前备份原版，安装后按同一清单回读验证。课程素材、模型、运行缓存、日志和账户信息留在发行文件之外。

```sh
/path/to/python -m unittest discover -s scripts -v
/path/to/python scripts/edit_finish.py --help
/path/to/python scripts/picture_cleanup.py --help
```

测试使用合成素材与 SDK 模拟器。FFmpeg 和 ffprobe 必须可用，编码测试覆盖原帧内容、帧数、帧率及缓存复用。分发 ZIP 时使用同一份已校验文件，保留旧 ZIP 作为历史版本。新版本的配置迁移见[执行入口](execution-chain.md)，最终交付检查见[删口收尾](edit-finishing.md)。
