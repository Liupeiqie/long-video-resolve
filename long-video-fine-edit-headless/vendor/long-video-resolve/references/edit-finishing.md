# 删口收尾、原字幕调时与最终交付检查（rc.9）

适用于有口译、无口译的二号粗剪及反馈返修。交付前处理包装残留、渐黑、错误字幕时窗、剪辑造成的黑帧、只剩字幕的空段及 1–5 帧闪帧；如有误删，恢复受保护的画面或声音。实际发生的人工听审另行留痕。

## 先合并方案，后写 Resolve

一次汇总正常播放下可辨认的原音末字和自然收音、下一句实际起音、字幕字面与时窗、完整镜头边界。区分模型检测到的声能末端与实际需要保留的内容末端。使用源帧坐标和实际帧率，不写死50fps。`edit_finish.choose_boundary` 只建议有原音依据的安全切点，不授权删除或代替语义判断；以可辨认发声/保护区为约束，字幕尾帧不决定删口。默认postroll为0，不固定追加100ms保护余量；确需留量时记录具体内容和依据。

口译协调段内可能一直有人说话，按[去口译判定](interpretation.md)处理，并用实际删区重算各字幕轨。下述两秒上限只适用于无声尾部。字幕正文、标点、空白必须完整保留；经原音证据确认的无声字幕尾部可缩短显示时间。`subtitle_silent_tail` 只允许缩短一条cue的尾部、不能删空该cue或删字，且最多2秒，不能侵入已测得的尾音。明确记录 `caption_tail_trim`、`measured_audio_end_frame` 和 `preserve_source_subtitle_text: true`，证据须绑定本轮底稿及文件SHA256。真正属于包装或纯口译的整条字幕删除仍走原有授权与归档规则。不得为了去闪帧剪掉真实尾音。

## 包装片头要核准最后一帧

场景表/接触表只能定位候选。检查候选到主持或主讲实际开场之间的完整短窗口，再逐帧核定标题卡、渐黑、合理首帧及首次必须保留声音。只删系列包装；主持介绍、赠礼和真实互动保留。用户另有明确范围时以用户要求为准。

删除 `packaged_intro` 的turn必须有 `intro_boundary_ref`，指向 `evidence_files` 中类型为 `intro_boundary_review` 的证据。证据实际文件包含：

```json
{
  "baseline_fingerprint": "本轮SDK底稿指纹",
  "confirmed": true,
  "evidence_ref": "实际逐帧画面与原音证据位置",
  "reviewed_range": [0, 450],
  "frame_accurate": true,
  "last_packaging_frame": 349,
  "first_retained_frame": 350,
  "first_required_audio_frame": 358,
  "retained_opening_role": "host",
  "host_intro_and_gifts_preserved": true,
  "packaging_absent_after_cut": true
}
```

以上数字仅解释字段，不能套入真实素材。删区末帧必须等于 `first_retained_frame`，晚于 `last_packaging_frame`、不晚于 `first_required_audio_frame`；核查范围要跨越删口。缺证据或边界冲突禁止按包装删。源片实际渐黑例外按下文办理，不把渐黑内的原声伪报为非实质声以强行通过此接口。

## 二号短画面的删除与保留

```sh
/path/to/python scripts/edit_finish.py catalog --edit /run/edit.json --rate 25 --output /run/finish-catalog.json
```

默认入口通过 `short_shots.py` 按二号连续可见画面计时。V1、V2 连续的同一原镜头合为一镜；V1 **不足 1 秒**、或不足 3 秒的无实义观众与远景优先核查。只处理二号映射，一号保持完整。已确认口译中的无效观众画面仍随口译删除，不受时长限制。

直接删除须有同版原声证据完整覆盖删段，无有效讲话、尾音、回应、笑声或掌声；核准连续画面无有意义动作或互动，且不碰原字幕正文、已有锚点、明确保护范围、允许操作范围及已核定的语流接头；仅字幕无声尾部可按上文证据接口缩短显示。VAD、无字幕或短时长都不能单独证明可删。需要保护的画面用 `keep_picture` 或源帧保护范围登记。原声含真实讲法、主持、提问、表意动作或原本设计如此的短镜，即使不足一秒，也保留原画与原声。确认无有效音画的短段可在二号直接波纹删，字幕按已核删段重新映射。

**本节二号清理禁止前后镜头延伸、借相邻原帧盖画、定格或其他替换。** 共用上传底板的独立补时按[字幕定稿后的补时细则](translation-review.md#全部语种共用补时底板)执行，不能拿该例外补画掩盖二号残镜。 旧 `neighbor_replacements`、`repairs` 和旧补画计划不可执行。宽泛字幕覆盖或整段 `protected` 不能证明短残片自身有内容。`boundary_review.py` 仅把命中源帧交给 Agent，用已有连续画面和局部原声核准；`short_shots.py` 执行已满足条件的删除，`verify_short_shots` 复用最终二号回读。暂缺证据时不改该段，但 `needs_local_review` 不能通过交付；Agent 补证后按原 `resume_argv` 继续。确有必要内容的局部保留须登记具体帧段与依据；不要求用户逐刀决定。

局部复核写入 `reviews/decisions.json.local_boundary_reviews: [{"evidence_ref": "局部证据键"}]`。键引用 `evidence_files` 中绑定一号指纹和文件 SHA256 的 `local_boundary_review`：`source_frames`、`decision: keep/delete`、`reason`、`confirmed`、`evidence_ref`、`reviewed_range`，以及已有 `audio_ref`、`picture_ref`、`semantic_ref`。三份证据分别为 `raw_audio_analysis`、`continuous_picture_review`、`semantic_review`，覆盖命中范围。声音证据须有 `boundary_verified: true`、`boundary_is_estimate: false` 与实际联合声画/听辨方法；ASR、VAD、预计起声不能放行。不可把模板布尔值当成实际核查。

删尾用 `boundary_role: release` 和实测 `measured_audio_end_frame`；删开口前无效短段用 `boundary_role: onset` 和下节的实际起声证据；独立无效段用 `boundary_role: empty`、`no_effective_audio: true`。`audible_speech_ranges` 不得碰删区，语义证据确认 `meaningful_content_lost` 与 `effective_event_lost` 均为 false。字幕尾部仍遵守上文两秒、保文字和 `caption_tail_trim` 约束。脚本只拆掉宽泛保护中核准的局部，不解除明确锚点、笑声、互动、冲突或指定保护；改变已核接头时另引用覆盖新接头的 `junction` 联合证据。保留用 `retained_content`，语义证据另给 `required_content`，说明该小段实际需要保留什么。最终回读核准此局部保留的文件版本和实际源帧。

完整原生短镜头可复用同版实际内容或明确的 `short_picture_keeps` 依据；后者由 `short_picture_keep_review` 给出 `output_range`、`source_ranges`、`confirmed`、`evidence_ref`、`required_picture_reason`。写二号后复用 SDK 现场回读复算源帧、时码、短镜覆盖和接头。黑帧、闪帧、重复、回跳及音画字幕检查照常。

## 完整笑声和开口前空档

把应保留的完整笑声按实测原声起止标为 `laughter`。若笑声与其他发言重叠，在 `laughter_events` 登记 `source_frames` 和 `audio_ref`，`raw_audio_analysis` 证据给出同一 `audible_laughter_frames`。脚本禁止删区碰到这些范围。确实留用的堪布开口前空档在原帧取舍表标 `pre_speech_gap`，紧接实际发声轮次。用 `onset_ref` 指向本版 `raw_audio_analysis`，含 `no_dub_source_range`、`lecturer_onset_frame` 与覆盖起声前后的 `reviewed_range`；另须 `onset_verified: true`、`onset_is_estimate: false`、`onset_speaker: lecturer`，且实际字头位于 `audible_speech_ranges`。`method` 使用实际发生的 `joint_machine_review`、`local_audio_picture_review`、`human_listening` 或 `user_confirmed_local_audio`，不能仅凭 VAD/ASR 或预计位置。默认删剪入口同时核验删区后保留的堪布起声；缺证据只返回该边界前后一秒的源帧窗口，由 Agent 查缓存或局部补证，不全片重扫。脚本映射至二号，给空档加不配音区域、在原声实际开口加锚点。只缩短与空档相交的字幕边缘，保留正文。整个 cue 或真实发言跨区时处理具体冲突。

## 二号原画回读

`picture_cleanup.py` 保留原 Runner 阶段入口，但只读核对已保存的二号及既有结构回执；不导入、不改时间线、不保存目标工程；批次如需切换工程，仍按原安全切换程序处理。拒绝陈旧替换计划和未结历史补画，不自动回滚。原音、字幕、标记、源帧、工程身份和时长任一不一致即停止并保留现场。最终二号检查仍确认独立的读回及源映射版本。

## 最终交付门槛

`finish-review.json` 包含 `policy: edit-finish-v1`、`edit_sha256`、最终SDK快照的 `candidate_fingerprint` 和 `baseline_fingerprint`、`repairable_issues_remaining: []`、`checks` 及 `evidence_files`。每个目录ID恰好一项检查；`decision` 只能为 `keep_verified`、`cut_corrected`。检查引用类型为 `edit_finish_review` 的独立证据文件，包含：

- `baseline_fingerprint`、`item_id`、`decision`、`confirmed: true`、`evidence_ref`。
- `reviewed_output_range` 覆盖接头/短片段及两侧各至少半秒上下文（片头片尾按实际范围截断）。
- `speech_release_intact`、`next_onset_intact`、`picture_continuity_checked`、`subtitle_text_intact`、`av_subtitles_in_sync` 均为true，必须来自实际核查；不得由目录直接填满true。
- 默认入口的 `checks` 对应接头目录。短镜头由最终轴复扫、原画保留回执及实际源帧核验覆盖。

```sh
/path/to/python scripts/edit_finish.py check --edit /run/edit.json --snapshot /run/final.sdk.json \
  --review /run/finish-review.json --readback-report /run/source-readback.json \
  --cleanup-scan /run/cleanup-scan.json --scenes /run/scenes.json \
  --picture-plan /run/picture-plan.json --picture-baseline /run/before-finish.sdk.json \
  --live --output /run/finish-report.json
```

默认入口保留两个 picture 参数验证本轮短镜记录，并要求源映射回执直接绑定未被替换的实际二号。缺检查、有待修的其他问题、旧证据、现场变化或替换画面均禁止交付。有口译或尚不确定时，还须通过[二号残译回查](interpretation.md#二号交付前的残译回查)。

`finish_pass` 表示收尾检查通过。当前轴的全量复扫、真实 SDK 回读和内容证据均完整时，输出 `autonomous_edit_pass: true` 和 `final_pass: true`。证据冲突仍存在时输出 `needs-evidence`，先尝试定点再取证。要求只留时间线时，检查全部在本地完成。

## 观众残镜、源片渐黑与互动锚点

- **包装与源片渐黑**：去片头、章节包装。片头或片中已确认的渐黑过渡，按画面剪去渐黑区间及同期音频，即使该时段有语音或字幕，从相邻首帧正常、稳定画面接入；不把自然暗景、正常曝光变化或自然片尾淡出当误差处理。渐黑范围内的字幕文字全部保留，从剪口后第一帧正常画面排起；如与下一条重叠，按原顺序将两条均分可用时窗，后续音画与字幕按删区统一前移。仅此项按画面优先，不扩大到其他实质讲话或保护区。
- **实质互动**：删剪稳定后按[锚点规则](resolve-workflow.md#分支锚点与验收)集中打锚点；无对应字幕且确要保留整段时，用 `long-video-resolve:no-subtitle:<event_id>` 区域锚点，映射至 `merge_constraints.protected_ranges_ms`。逐条及合并字幕须避开该范围。

标注轴先用 `resolve_revision.py capture` 保存底稿与批注；`rough_feedback.py --inspect --baseline current.sdk.json --receipt scan.json` 列不足 3 秒的 V2 候选、检测到的渐黑亮帧入口及区域标记。现有 apply 入口会新建修订轴和素材箱，不用于要求在指定轴原位返修的任务。它只按删区映射字幕，不能自动重排、均分渐黑字幕；遇到不兼容的局部修改，以真实逐帧证据在指定二号轴定点操作并回读，不绕过保护或冒记脚本通过。锚点按独立阶段处理，本地返修不创建渲染任务。


初次粗剪在取舍表用 `purpose: "source_fade"` 登记已确认渐黑。 `source_fade_ref` 指向 `source_fade_review`。证据含同版底稿指纹、`confirmed`、`evidence_ref`、跨删口的 `reviewed_range`、`source_fade_range`、等于删区右界的 `first_stable_bright_frame`，并确认 `stable_picture_verified` 和 `frame_accurate`。脚本按帧重排相交字幕，独立回读验证原文及时间窗。正常暗景和曝光变化在 `finish.json` 的 `dark_entry_reviews` 按扫描范围登记，每条提供 `range` 和 `evidence_ref`，证据类型为 `natural_light_review`，含求证范围 `output_range`、`classification: "natural_dark_scene"` 或 `"normal_exposure_change"`、`confirmed` 及实际证据引用。
