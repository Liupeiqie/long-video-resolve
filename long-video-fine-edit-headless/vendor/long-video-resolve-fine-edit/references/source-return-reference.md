# 上传前粗剪原画原声与目标语回片按内容对应

本 Skill 所称的「原画、原声」，就是**实际上传 HeyGen 的粗剪成片**。对照只有两端：该版本粗剪成片 ↔ 对应语种实际回片。不同语速按内容、句子及两侧锚点对应，不能按相同时间码硬套，也不额外要求未剪长原片作为前置条件。目标语声学拍屏始终跟随回片的实际发声。

## 进入位置和主动处理顺序

接单核准上传文件，5.2 组装前建立内容对应，5.5/5.6 删除前保护现场内容。先复用同版分段、字幕来源、场景、硬锚点和已有事件清单；Agent 主动核查缺失的局部，不把所有没有声音的片段交给用户逐条审批。

普通讲话以目标语回片表达为正片内容；原语措辞已由目标语承接，不属于原声遗漏。“实际上”等短词即使只有约1秒，也不能从原片补回。普通 speech 只作内容对应与保护，不能登记恢复事件。目标语确有缺句时进入目标语译文／回片修复，不用原语短词补洞。

笑声、掌声、互动、念诵、已交接中插按实际事件范围保留。普通重要动作／无声笑容标签、教学手势和自然停顿不提供空段豁免，也不自动回填。回片已保留的不重复恢复；确实遗漏的现场事件按下述声画组件登记，并保护源范围／双侧锚点。实际确认没有有效声音、也没有需要保留画面的等待段或残片，进入自动处理，不以背景波形、呼吸声、VAD 命中或原中文字幕覆盖作单独保留理由。详见[无效段与短残镜](empty-content-cleanup.md)。

## 文件与入口

```sh
long-video-resolve-python long-video-resolve-fine-edit/scripts/fine_edit.py check --handoff <本课handoff.json>
long-video-resolve-python long-video-resolve-fine-edit/scripts/fine_edit.py source-reference --handoff <本课handoff.json> --review <内容对应审查.json>
```

Agent 生成审查和实际本机核查记录，用户不用手写 JSON。`source-reference.json` 放在同一语种精剪运行目录，政策为 `source-return-content-v4-no-visual-wait-exemption`。旧v2恢复清单和旧恢复计划须在原过程轴重审事件及声画组件；重新生成source-reference时先存历史，不重建正式轴，不自动撤销既有剪辑。

脚本从 handoff 已绑定的 shared_plan 读取各段实际上传视频路径，从同目录 `verified-exports` 读取同段导出回执，并检查 `return-tasks.json` 中该任务、语言、校对项目和 `base_sha256`。只绑定该任务真正使用的上传文件，不用 `course.source` 的未剪长原片替代。缺导出回执或任务绑定时报告具体段号与文件，不猜文件名；仍可继续独立拍屏。

审查包含：

- `handoff_id`、`language`、`original`：由 `original_basis` 得到的实际上传粗剪分段记录，含文件 hash、identity、帧率、段内帧数、全片段界、导出回执和任务绑定。
- `pieces`：每块的 `id`、`ordinal`、`source_frames`（上传粗剪文件段内原生帧）、`rough_frames`（上传粗剪全片帧）、`return_frames`（本语种回片段内原生帧）、`kind`、双侧 `anchors`、`evidence:{path,sha256}`。全片范围等于段内源帧加该上传段的全片起点，不能混用坐标。
- `kind`：`waiting`、`speech`、`laughter`、`applause`、`interaction`、`chanting`、`insert`、`smile`、`meaningful_action`、`unknown`。原中文的 speech 不自动延伸为目标语整段保护；只有在目标语内容已完整表达、实际语音边界安全、有独立无效内容证据时，才可处理其剩余等待。
- `events`：只允许laughter／applause／interaction／chanting／insert／smile／meaningful_action；speech仅在pieces中使用。现场保护事件的唯一 `event_id`、上述范围／两侧锚点、kind、`return_preserved` 与同版核查依据。已抽出的中插允许 rough/return 零长接缝，源范围按 handoff 中插资产记录，不能将它的接缝合拢掉。

`evidence` 绑定本轮 handoff、语种、完整 original、回片 video、source/return 帧和 kind。`method` 为实际本机对照、人审或用户确认的局部核查；`original_picture_checked`、`original_audio_checked`、`return_picture_checked`、`return_audio_checked` 均须基于实际检查填写，附具体依据。工具校验版本和记录，不自行听辨，也不把文件存在当作内容核验通过。

## 恢复事件及声画组件

Headless 的审核轴如明确要求采用上传粗剪原声，允许在保留回片核查事实 `return_preserved:true` 的同时登记 `restore_original_audio:true`。只恢复核准的现场事件音频。Headless 在剪静音前逐帧对账，并在渲染前从 A1 回读真实素材及源帧。见 [Headless 现场声音核查](../../../references/reviews.md#52-现场声音核查)。

恢复清单只包含尚未保留的现场事件；普通讲课用语不能进入。时长不是恢复或删除依据，不能按“少于1秒”删掉真实笑声等事件，也不能靠改标签绕过内容核查。

- 每个待恢复事件明确 `restore_components`：`["video"]`、`["audio"]`或`["video","audio"]`。核查证据必须记录相同组件；不默认连带原声。**硬规则：`chanting`（藏文念诵/咒语等）与含原声的 `insert`（原版中插）严禁仅填 `["audio"]`，必须使用 `["video","audio"]` 同步恢复底板原画 V1 与原声 A1（避免 HeyGen 消音闭口导致有波形但嘴巴没动）；`laughter`/`applause`/`interaction` 默认也须使用 `["video","audio"]`，仅当确系镜头外声音且无口型冲突时，才可在显式填写 `off_camera_audio_only:true` 与 `mouth_sync_evidence` 后使用 `["audio"]`。**
- 历史smile／meaningful_action可作对应记录，但不进入自动恢复清单、不保护空段。真实互动／笑声另按实际事件登记。观众补镜在5.8按需要使用画面，保持目标语音轨。
- 选择audio时填 `audio_source_frames`，限定在该事件source_frames内；核查证据同时填 `source_audio_content_checked:true`、`unrelated_source_speech_excluded:true`及具体 `audio_boundary_evidence`。排除事件前后普通讲课词语；若与pieces中的普通speech区间重叠，先按实际内容细分并重审局部。
- 此处声音指已核准的现场事件本身。获核准的互动、念诵或中插视频可保留其必要原声；不能以“原片有讲话”或VAD命中认定需要回填。
- 原生restore入口仍只处理handoff列出的insert，计划和写入均核对本版source-reference及明确组件。schema2可等长恢复video且保持A1；旧schema1仅执行已明确核准的声画中插，video-only不能交给它默认补音。中插声画边界不同需先拆分资产，不能把普通讲话夹在整个音轨里带回。其他现场事件仍按既有定点恢复及实际回读，不声称本次新增了完整自动恢复写入器。
- 已执行事件回执增加 `restored_components`。带音频时回读同一audio_source_frames、实际事件声音核准及普通讲话排除；video-only时回读 `target_audio_preserved:true`、`original_audio_added:false`。
- 5.7通过或无中插跳过，均核对当前A1未混入普通原语短词、A2对照声未漏入输出，记录 `observed.original_speech_not_reintroduced:true`。不能只核对文件存在或勾选原声已恢复。

## 对照轨和异长区间

V1/A1 采用目标语回片。原画原声对应段在帧率、长度和两侧内容均一致，且核查记录 `frame_sync_verified:true` 时，才原速铺到隐藏／静音的 V2/A2；媒体取实际上传的对应粗剪文件。不能复制回片自身作原画。

异长区间保留原速定位窗口及 `seek_only_pieces`，不拉伸、定格或借帧凑同步。A2 在此可能没有连续片段，不能用空轨的静音推断原画没有现场内容，仍核查对应粗剪窗口。

局部补证会保存 source-reference-history，旧计划因对应 hash 改变失效。实际恢复事件仍需核准后写入、回读。`progress` 的 source_reference 核实绑定和保护清单；restoration_required 非空时不能以「无 PPT」跳过恢复，逐事件提供当前修订的实际恢复证据。
