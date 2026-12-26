# 换底板与渲染前审阅

## 双平台安装和环境配置

本公开测试版首次安装与更新都从公开仓库根目录的 AGENTS.md 进入，执行 tools/install.py。它会组装渲染器，校验字体和公共文件，并为成对的 Skill 建立备份。下面的运行命令仅适用于已经安装完成的目录。

### macOS 实机验收

在已安装的技能目录中，用本次精剪实际采用的 Python 运行以下检查。启用虚拟环境后也可使用 `python`。

```sh
python3 -X utf8 scripts/environment_check.py
python3 -X utf8 scripts/fine_workflow.py smoke --output ./macos-smoke
```

1. 环境检查应返回 `ready: true`。单片样例应通过，并在指定的新目录里生成 `pre-render.json`。样例按字体清单校验并使用包内 Arial Regular，自动执行实际 FFmpeg 和字幕布局检查。声学对齐和语音区间采用已知的测试数据。
2. 迁移实际回片、双语原稿、底板及需要的原声画和观众素材。在 Mac 上登记该语种的实际声学适配器和模型，按本机路径重建交接。用一份短的真实交接从 5.1 跑到 `pre-render-ready`，复听片头、片中、片尾及分段接缝的实音，核对最终双语 SRT。沿用原机的运行记录供查阅，新一轮索引由 Mac 生成。
3. 如果要在达芬奇审阅，使用同架构的 Python 和运行中的 Resolve Studio。先对本次语种执行 `fine_review_resolve.py --check-fonts <语种>`，再用 `--index` 导入第 2 步的索引。在剪辑页核对 R1/R2 的字形、帧位和间距，并核对飞标、标记与 A1 回读。正式渲染由人工完成。

## 接收当前底板

本地交接的观众清单为空时，登记程序读取核验清单同目录的 `audience-assets.json`。也可用 `--local-intake <核验清单> --audience-handoff <观众清单>` 指定。核对三号轴回执、原片身份、帧率、总帧数及 V2 逐段源帧，再把观众素材登记为本轮 V3 候选。清单支持同目录的分段文件及原片源帧引用。粗剪与精剪工程拆分时，保留原三号轴工程与时间线身份，核对同一原片后绑定当前交接。

- HeyGen 已登记新底板和新回片任务时，用包内 `vendor/long-video-resolve/scripts/heygen_return.py --new-base --course <课程.json> --run <粗剪目录> --request <当前任务请求.json> --status-json <当前回执.json>`。任务请求另带当前底板计划的 `shared_plan_sha256`。返回的 `handoff` 为本次采用的不可变交接。每段继续检查提交任务、上传底板、字幕及回片，已有的粗剪锚点和三号素材只按同版映射复用。
- 对用户指定且已在本地的底板和回片，先写当前本地核验清单。用 `fine_headless.py --local-intake <本地核验清单.json>` 直接登记并启动；若传入的是逐句拆分的双语 SRT，必须同时通过 `--merged-groups <粗剪合并回执.json|分组.json|粗剪.drp>` 绑定粗剪合并字幕分组，以锁定合并字幕块内部音频不被 5.6 删静音。清单采用 `handoff.json` 的 schema 2 结构，加 `provenance.scope=user-confirmed-local-source`、用户选用记录 `user_instruction`、带 SHA-256 的 `local_media_registration`，以及 `remote_platform_receipts:null`。共享计划和交接每段都记录 `base:{path,sha256}`。登记文件按段号索引，每项登记 `ordinal`、`language`、`record_kind:user-confirmed-local-media`、与交接 `task_id` 相同的 `local_return_id`、`original_media`、`return_media` 及带 SHA-256 的 `export_receipt`。导出回执记录 `status:locally-file-verified`、`ordinal`、`video`、实测 `rate`、`video_frames` 和采用的 `frames`。取证以当前底板和回片的逐段声画、实际帧数及映射为准。
- 新版归档到本语种 `handoffs/<版本>/handoff.json` 并采用独立目录。原位置的 `handoff.json` 若内容更新，运行器自动选用新的带校验值目录。显式指定的 `--run` 继续执行严格版本绑定。重复运行同一版本续跑，任一来源文件变化时按实际缺项处理。
- 用机器检查和局部取证完善清单和审查。飞标计划记录语种、包版本和模板哈希，采用当前语种包，或用 `--profile` 提供同语种的飞标模板及配置。飞标的 `spacing_limits_em` 用于限制字距和词距的变化，默认值分别为 0.06 em 和 0.12 em。飞标排不下时核对已确认的短译或相应模板。
- 正文字幕按[5.12](reviews.md#512-正文字幕样式)及集中模板重新排版和验收。

## 达芬奇审阅与交接

有 A1 剪口过渡时，导入已在无头阶段复测的曲线并回读原生音量关键帧。若原生曲线无法验证，用同版已测 A1 音频装配有过渡的片段，保留现有剪口和链接，并在回执记录回退原因。

5.12 完成后，自动流程以 `pre-render-ready` 结束。用户需要在达芬奇查看视频或准备出片时，导入当前时间线。运行目录中的 `pre-render.json` 记录现有时间线、字幕和飞标文件路径与校验值，供后续导入和人工交接。默认无需交付专门的审核包、审核截图或整片预览。

需要导入时运行 `python -X utf8 scripts/fine_review_resolve.py --index <run>/pre-render.json`。已存在的旧版索引也可用 `--packet` 读入。

在 5.6 执行波纹删静音前，流程会在 5.5 算出待删清单后强制暂停（状态 `waiting-human`），生成 `<run>/silence/comparison-packet.json`：
1. 运行 `python -X utf8 scripts/fine_review_resolve.py --silence-comparison <run>/silence/comparison-packet.json`（无头 64 位 `project_id` 可加 `--target-current-project` 或 `--target-project "<工程名>"`），在达芬奇生成 `【对齐与静音刀口对照·类别】_目标语言` 并写入 `resolve-review/silence-comparison-ready.json`。
2. 由人工在达芬奇审阅该对照轴，支持三类修改：
   - **整段保留**：删除对应蓝标或清除橘黄色片段颜色（或记下编号用 `--exclude-cut <编号>`）；
   - **微调/缩短刀口边界**：拆分/缩短橘黄色片段或蓝标范围，回读会自动采纳剩余橘黄色子区间并记录前后多留的帧余量；
   - **标注跨语种共享的原声画补回区间**：在对照轴将对应片段改色为绿色（`Green`）或附绿色标记说明类型，或通过 `--restore-cut <编号[:类型]>`（如 `40:chanting`）登记。
3. 人工确认后运行 `python -X utf8 scripts/fine_review_resolve.py --approve-silence <run>/silence/comparison-packet.json`（可附 `--exclude-cut <编号>`、`--restore-cut <编号[:类型]>`、`--save-preferences <路径>`、`--no-save-preferences`、`--reviewer`、`--note`），脚本回读达芬奇对照轴写入 `reviews/silence-approval.json`，并默认自动将跨语种偏好沉淀至同课共享的 `<fine-edit>/silence-preferences.json`（绑定本课 `project_id` 与 `shared_plan_sha256`）。
4. 续跑原 `fine_headless.py` 命令，对人工批准（含微调后）的刀口执行 5.6 删静音并继续跑完 5.8–5.12。同课其余语种运行时会自动发现并预应用 `silence-preferences.json`（含整段保留、边界余量微调、共享原声画事件提示）；默认仍停在对照轴供确认，如需直接按已签字偏好自动放行跑完 5.6–5.12，在 `fine_headless.py` 加 `--auto-apply-preferences`（也可用 `--silence-preferences <路径>` 显式指定）。

- 准备审阅机时，运行 `python -X utf8 scripts/fine_review_resolve.py --check-fonts all`。可用 `my` 等语种代码只检查当前语言和中文。以达芬奇实际加载的字体文件及版本为准。模板要求的字体缺少或达芬奇未加载时，向用户提示字体名和字重。报告同时列出同名但版本不同的字体和包内核定文件。用包内 `vendor/long-video-resolve-fine-edit/scripts/fine_fonts.py` 的 `check` 和 `install --scope body --locale <语种>` 检查或安装缺少的核定字库。处理同名版本冲突后，重新打开达芬奇，再读当前字体报告。
- Windows 优先从本机注册的达芬奇路径找到脚本库，macOS 自动查找标准安装目录。自定义安装可用 `RESOLVE_SCRIPT_LIB` 指向 Windows 的 `fusionscript.dll` 或 macOS 的 `fusionscript.so`。用 `RESOLVE_SCRIPT_API` 指定含 `Modules` 子目录的 Scripting 目录。macOS 使用与当前 Resolve 架构匹配的 Python。打开 Resolve Studio 并启用本机脚本访问后再做字体预检。
- 从本次 5.12 排版结果读取目标语，自动套用包内对应语种的样式，并在当前达芬奇工程生成过程时间线。同一条启用的 ST1 内建两个达芬奇原生可编辑的字幕区域。R1 为上方目标语，R2 为下方中文。按 5.12 在区级样式写入固定位置和语种参数。默认由所在区控制样式。所有语种的单行 R1 在过程轴和刀口对照轴均写入完整样式，仅按该语种校准值下移，使其与双行 R1 末行对齐，与中文间距一致。双行 R1 和所有中文 R2 仍使用区级位置。V4 放置飞标。
- 以正片首帧和 `main_frames` 为界，按实际源入出点分别检测 V1 及覆盖边界的 V3 画面。检查每端最多 1 秒的亮度变化，识别已烘焙的黑场或白场渐变。保留已识别的渐变和已有的非零淡化手柄，缺少时片头补 0.5 秒淡入、片尾补 0.5 秒淡出。V2、片后备用素材、音频和字幕不加画面淡化。人工复看首尾，特别留意极暗场景、非黑白渐变和硬切。
- V4 相邻不同飞标在切换点前淡出 0.25 秒、切换点后淡入 0.25 秒。两侧独立按时间线帧率四舍五入，短片段缩短淡化，留至少 1 帧原画。保持原有切点和排程。主轴的检测及计划见排版结果 `titles.json` 的 `video_fades`，导入时写入达芬奇原生淡化并回读到 `resolve-review-ready.json`。旧审阅包先用本版续跑更新。
- 对照轴仅按还原后的 V4 切换位置应用飞标淡化，保留回片首尾原貌。
- 导入时在同一工程额外建立 `【对齐与静音刀口对照·问答】_法语` 这类对照轴。括号内按内容选问答、演讲或课程，下划线后用交接中的目标语言。V1/A1 为启用的 HeyGen 回片，V2/A2 保留 5.2 已核实帧同步的粗剪原片对照，默认关闭画面并静音。V3 保留 5.2 观众轨和备用素材，V4 按回接与删剪映射还原飞标时段。ST1 使用 5.2 字幕时码与同文的最终双语分区排版。
- 对照轴读取同版 5.5 标记快照和 5.6 实际删除清单。只在 V1/A1 同步切出被删区间，保留链接和全部声画，不做波纹合拢。每个区间标蓝，标记注明编号、合拢前帧段、帧数和秒数。区间内的回片视频和音频片段设为橘黄色（Orange），跨镜头时同一蓝标内的各段均着色，保留红绿标。回读时核对去掉橘黄色片段后的源帧恰好等于 5.6 结果。
- `resolve-review-ready.json` 的 `silence_comparison` 记录对照轴名称、ID、刀口区间数、总帧数与回读结果。重复导入同版时核验并复用，换版保留旧轴。导入后回到正式过程轴。仅登记剪辑页检查或 A1 核听时不新建对照轴。
- 从时间线档案回读两区的正文、帧位、样式字段、A1 增益及淡化、标记和飞标。按[5.12 的剪辑页验收标准](reviews.md#512-正文字幕样式)确认画面的实际排版及间距。缺少新测量的旧审阅包先重跑 5.12。将未应用的样式差异与同版 SRT 一并交接。
- 字体预检读取 Fusion 字体列表。预检通过时显示 `fusion-preflight-passed`。打开剪辑页后，在实际目标语和中文字幕上分别检查 ST1 的 R1、R2「轨道」检查器，核对显示的字体系列、字形和实际画面。用 `--editor-check` 的 `font_r1`、`font_r2` 检查点记录实际值。两个检查点均通过后，剪辑页字体结论才为通过。发现未加载的指定字体时提示字体名和字重。确认字体已为达芬奇运行账号注册后重开达芬奇，复看原检查帧。
- 在同一份 `resolve-review/resolve-review-ready.json` 分别记录 `engineering_readback` 和 `subtitle_preview`。若两种行数均有样本，按 `one_target_line` 和 `two_target_lines` 对照中文在画面的位置。优先实看 `rewrap_focus` 标出的检查点，对照字幕正文与画面的实际行数。候选行及其参考宽度和字符数见 `rewrap_candidates`。用同一 `--index` 加 `--editor-check <检查点> <实际观看帧> <pass|fail> "<画面说明>"` 记录剪辑页结果，可一次提交多个检查点。实看帧使用回执所示的时间线帧号。发现替代字形时，用 `fallback_cue_<字幕条目ID>` 作为检查点，在画面说明中记录缺字与相邻字符叠压的检查结果。仅部分检查时标为部分完成，任一检查点发现问题时记录待修。修正后在同版剪辑页复看并更新记录。导入不同的时间线、字体版本、每行字符上限或 Resolve 版本后重新核对。
- 在 ST1 修改文字、换行或时码后，把修改回写到 Headless 字幕源，重新核对字幕排版和飞标避让。删段、插段或变速后也须重新绑定当前时间线。使用新生成的 `pre-render.json` 刷新达芬奇过程时间线，现有同名过程时间线保留为旧版。
- 字幕避让飞标只使用自然断行。含飞标避让偏移的旧版索引须重新执行 5.12，并在剪辑页复看。

完成导入后，告知用户达芬奇工程、过程轴及刀口对照轴名称、同版双语 SRT 路径，以及需要人工核听的 A1 位置。正式渲染在达芬奇 Deliver 页由人工操作。渲染设置、成片导出、外挂字幕归档、播放验收和发布均由人工完成。
