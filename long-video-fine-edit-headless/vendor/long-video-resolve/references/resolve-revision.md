# Resolve 现场底稿、定点修改与独立验收

本接口适用于删口译、修正反馈和最终锚点。只读验收程序不保存或修改时间线。`resolve_course.py` 执行写入时复用同一 SDK 锁，在通过现场预检后保存备份，在工作副本操作并重新回读。脚本只验证已登记的证据和实际帧差异，不自行证明语义、身份或听审事实。

## 1 最新底稿与版本

```sh
python scripts/resolve_revision.py capture --output current.sdk.json
```

默认读取当前工程和当前时间线。需要指定既有轴时同时给 `--project-id`、`--timeline-id`，程序按唯一 ID 读取，不切换用户当前轴。快照记录项目与时间线 ID、帧率及分辨率、轨道名、源入出帧、原字幕逐字正文、原标记属性、L/R 路由、音画链接、原片身份和指纹。原片身份包含文件大小、修改时间及首尾各1 MiB采样哈希；采样哈希不是全文件哈希，原片全哈希另按课程清单保留。快照连续读取两次，期间变化即拒绝保存。

这是 **Resolve SDK 现场快照**，不是 HeyGen 下载。已有人工修改的 HeyGen 项目仍必须由 `proofread_snapshot.py capture` 真实下载当前 Excel、观察保存版本，再用 `proofread_revision.py preflight/verify` 检查，不能用本地旧表替代。声音轨和对嘴对象未包含在 Excel 时另查实际页面。

快照内容使用稳定 JSON 指纹；采集时间不参与指纹。执行前必须再调用 SDK 读取同一项目/轴，逐项指纹不同就重新采集、保留人工修改并重建差异。文件哈希匹配、历史回归、上次成功或手写“已听审”均不能代替这一步。锁只能串行化脚本，不能阻止用户同时编辑；写入过程中遇现场冲突须停止并重新取底稿。

## 2 定点计划

所有区间为**本轮底稿时间线的绝对帧**，尾帧不含；不要把二号轴时间直接当原片帧。`expected_media` 按每段底稿的原片路径与源入点生成新映射，因此原片→01→02可逐帧追溯。删剪引起的后续移位按显式删区并集比较，范围外内容不要求绝对时码保持不动。

计划至少包含：

- `project_id`、`baseline_timeline_id`、`parent_timeline_id`、`baseline_fingerprint`、`baseline_snapshot_sha256`；工作副本必须具有不同时间线 ID。锚点原位写入用 `operation: "anchors"` 且删区必须为空。
- `coordinate_system: "baseline_timeline_frames"`、`authorized_ranges`、`deleted_ranges`、`protected_ranges`。无对应范围时显式填 `[]`。授权范围是用户指定行、时段或标记及已说明的必要上下文；不得事后用输出反推授权。
- `excluded_timeline_ids` 列出本轮排除的已完成分段。实际执行仍须单独核对目标项目与内容类型。
- `turns` 按帧连续覆盖底稿全长。每项含 `start/end/action/purpose/actual_speakers/picture_subjects/voice_tracks/lip_sync_subjects/role_confirmed/protected/overlap/conflict/interaction/evidence`。语义上的发声轮次可与画面切口不同；同一 cue 内的不同轮次必须先有依据拆开。四类人物/声音字段都是列表，未配置的后续声音和对嘴对象如实登记未配置，不冒充已核验的 HeyGen 设置。
- `action` 为 `keep/delete/review`。独立重复口译仅允许实际讲话者为 `interpreter`、用途 `repeat_interpretation`、角色有据确认且无互动/重叠/保护/冲突。`evidence` 引用 `subtitle/audio/picture/role_match/semantic` 五类证据。声音相似度是角色匹配线索，不表述为正式声纹身份鉴定。未知或冲突进入 `review`，不可自动删除；`protected/overlap/conflict/interaction` 四项须显式布尔值，缺失不等于false。
- 仅为完成口译的整段往返使用独立用途 `interpretation_coordination`。以一个区间记录两位实际发声者 lecturer、interpreter，interaction=true，overlap 按实际情况，meaningful=false、protected=false、conflict=false、role_confirmed=true。保留相邻实质讲法。按本页原音边界协议为最终连续删区提供 speech_junctions。evidence 的 audio/subtitle/picture/role_match/semantic 分别引用 raw_audio_analysis、subtitle_audio_alignment、continuous_picture_review、role_match_review、semantic_review，均绑定底稿、哈希及覆盖该段的 reviewed_range。语义证据写明 exchange_range、translation_only=true、independent_lecturer_content=false、meaningful_event_lost=false，并在 context_summary 说明前后讲法和两人在确认什么。上一句字幕或合并字幕跨入该段时保留全文并按删区缩时。证据冲突、包含实质问答或触及保护区时不能走这个分支。
- 空片头、章节包装、无实质语义的填充音等需有用户明确的修剪依据，使用 `user_authorized_trim` 和对应 `purpose`，提供音频、画面及语义证据。此分支不能覆盖讲话、互动、笑声、鼓掌及保护区；短句不能仅按秒数删除。[源片渐黑](edit-finishing.md#观众残镜源片渐黑与互动锚点)是独立的画面优先规则；如现有安全校验不支持其音画与字幕变动，用有证据的定点流程处理，不伪报类型或放宽通用保护。
- `evidence_files` 按引用名登记真实文件的 `path/sha256/kind/baseline_fingerprint`，本轮预检逐文件验证哈希。引用文件/布尔字段本身不证明人真的听过，维护者须保留真实来源；程序不制造监听或身份鉴定事实。

`course_plan.py edit` 仍生成原片源帧保留计划，但必须带 `--snapshot`，取证同时绑定快照文件哈希及指纹。若现场01的源片段、轨道分类或字幕与旧清单不同，拒绝编译；先保留并导出当前内容重建清单，不覆盖人工调整。取证中的旧 `speaker` 字段须与实际发声列表一致，角色确认用 `role_confirmed`，不再把 `identity_verified` 当成身份鉴定结果。

## 3 字幕拆分与范围外保护

默认逐 cue 保持原字、标点、空白和轨道，只以删区映射移动起止帧。需要拆分、合并或删除纯口译字幕时提供 `caption_groups`：

```json
{
  "allowed_caption_indices": [0],
  "caption_groups": [{
    "source_indices": [0], "output_indices": [0, 1],
    "source_joiners": [], "output_joiners": [" "],
    "turn_mapping_reviewed": true, "turn_evidence_ref": "reviewed-turns",
    "segments": [
      {"baseline_range": [100, 200], "actual_speaker": "lecturer", "voice_track": "lecturer-voice", "lip_sync_subject": "lecturer-face"},
      {"baseline_range": [200, 300], "actual_speaker": "audience", "voice_track": "audience-voice", "lip_sync_subject": "Off-screen"}
    ]
  }]
}
```

索引为快照字幕的 **0基序号**，不是 Excel 行号。例中原 cue 覆盖100–300帧且正文应可由两段加一个原有空格完整还原；实际计划使用真实区间和连接符。来源和输出各覆盖恰好一次；连接符只能是显式空白，正文按来源还原后逐字相同。句内多角色的输出片段不能跨真实发声边界，须分别声明角色、声音与对嘴对象。依据实际答问而重排时列 `restore_order` 与 `reorder_evidence_ref`，不能冒称普通顺序未变。完全删除 cue 仅限整条位于批准删区并登记授权索引；源片渐黑的 cue 不适用，必须保留全文。

范围外源片段、轨道分类、源入出点、L/R、字幕正文及受保护标记均不得改变。局部补剪使用新增删区；下游时码按实际删区统一移动，未变片段不重导。计划中的局部拆分不能借全表重导覆盖其他人工时码。配音分组仍走 `merge_policy.py` 的声画窗口、角色绑定与750/90秒检查；画外讲解、相接同角色机位另按实际语义，普通镜头不自动成为锚点。

原中文字幕仅因显示拖长盖住译员起声时，按[字幕盖住译员起声](interpretation.md#字幕盖住译员起声)单独登记。修订计划随 `caption_overhang_ref` 附原字幕 `source_cue_ids`，预检从原轴重核字幕归属、删区与收声，回读按批准映射核对。

## 4 锚点及反馈

- `anchors` 每项记录 `event_id/purpose/evidence_ref/baseline_frame/frame/marker`；`frame` 必须等于最终删区映射。用途与定位按[独立锚点阶段](resolve-workflow.md#分支锚点与验收)执行；保留实际音画依据，同一事件去重。
- 白色用户标记默认受保护；其他指定标记列入 `preserve_marker_ids`。其原文、颜色、时长及来源映射须保持。固定事件列 `fixed_events` 的 `baseline_frame/final_frame`。删区穿过固定事件或保留区时阻止执行，先解决冲突并登记具体例外来源，不以通用覆盖开关放行。
- 原反馈 ID 列入 `feedback_marker_ids`，每项反馈含 `marker_frame/status/evidence_ref` 并闭环。反馈清单属于原标注轴，新增最终锚点属于修订轴，二者数量无需相同。`archive_feedback_marker_ids` 只允许归档已登记反馈；原反馈轴和快照保留。其他标记的修改范围用 `allowed_marker_ids` 显式授权，不能借此改白标或其他指定保护标记。
- `anchor_review.py` 支持用 `feedback_snapshot/feedback_snapshot_sha256/feedback_timeline_id` 独立绑定原反馈快照；最终锚点仍逐项绑定当前修订轴，不能以44条反馈要求最终打44个锚点。

## 5 执行、独立回读与放行

```sh
python scripts/resolve_revision.py preflight --baseline current.sdk.json --plan scoped-plan.json --output preflight.json
python scripts/resolve_course.py 02 --course course.json --scenes scenes.json --edit edit.json --caption edited.srt --snapshot current.sdk.json --revision-plan scoped-plan.json
# 最终剪辑稳定后，重新capture当前02，制作锚点专用计划（空删区）
python scripts/resolve_course.py anchors --course course.json --scenes scenes.json --edit edit.json --caption edited.srt --anchors anchors.json --snapshot final02.sdk.json --revision-plan anchor-scope.json
python scripts/resolve_revision.py capture --output after.sdk.json
python scripts/resolve_revision.py check --baseline current.sdk.json --candidate after.sdk.json --plan scoped-plan.json --output independent-review.json
```

`check` 再读两条现场轴。`--historical` 仅离线回归，永远不允许写入和内容最终通过；`audit_only: true` 同样不能用于执行。只读 `capture/check` 不保存、导入、改轨、打标或切换用户当前轴。导出前按[交接规则](delivery.md)核对当前指纹、人工验收与明确同意；旧验收不能放行已改过的轴。

回执分开记录：`mechanical_structure_pass`（源帧、删区、立体声、字幕及保护）、`content_evidence_pass`（全片取证与删留决策）、`actual_listening_pass`（真实听看记录）、`final_content_pass`（当前粗剪内容最终通过）。HeyGen 保存和最终合成/对嘴另行验收。本机 ASR/VAD/声音匹配成功只覆盖机器证据，不能把实际听看置为通过。

以下真实听审记录是集中人工审阅的可选事实记录；自动粗剪使用下述 machine 分支，不要求用户提前逐刀判断。真实听审记录以 `listening_log_ref` 引用，证据类型须为 `human_listening_log`，文件内容绑定当前修订指纹，记录 `method: "human_listening"`、审阅者、实际观察时间、证据引用、全片保留声音覆盖、残留口译清单和逐删口的对白完整/画面/音画字幕同步结果。字段和哈希只检查记录一致性，不能认证人的行为；缺少真实记录时留待验收，禁止补造字段。观众无声覆盖补镜安排在 HeyGen 后精剪。

脚本维护时才运行 `python -m unittest discover -s scripts -p 'test_*.py' -v`；日常粗剪不重复跑维护测试。合成正反例不代表真实长课语义、声纹或最终对嘴已通过。

有 `caption_groups` 的预检还须提供 `candidate_subtitles`（候选字幕的完整快照行数组）；它仅用于模拟候选，不冒充当前现场。先按真实语义准备拆分和来源映射，再执行预检；程序不自动猜测句内角色。`course_plan.py` 对横跨混合角色字幕的删除仍阻止执行，须先准备保留来源证据的逐轮次字幕底稿并重新绑定现场。该限制不代表已经具备自动语义拆句分类器。

## SDK读取与用户标记保护（rc.5）

`GetItemListInTrack`只有返回列表才算成功，`[]`才表示空轨；None、错误类型、无效轨数须报`sdk_read_failed`，不得产出“已确认无视频/字幕”的结论。主现场快照和锚点快照共用严格读取。标记读取None同样不可当成空标记集，以免丢失保护依据。

“白标”是用户用途，不是Resolve SDK的White字面值。本机支持Cream、Sand等原生颜色；White/Orange不发送给SDK，既有合法颜色不批量修改。保护来源取并集：`preserve_marker_ids`、`marker_intents`中的`user_requested`、customData中的`{"purpose":"user_requested"}`或`{"user_protected":true}`、稳定前缀`long-video-resolve:user-anchor:<event_id>`；历史White记录仅兼容读取和保护。

未标用途的Cream保持原位/映射且原属性不变时可直接保留；将被删、归档或改动时必须先登记用途，否则报`cream_marker_intent_unresolved`。`marker_intents`按原帧字符串索引，每项包含`purpose`（user_requested、feedback、other）和真实`evidence_ref`。例如`{"70030":{"purpose":"user_requested","evidence_ref":"user-marker-review"}}`。已带用户保护元数据的标记不能靠改填feedback或通用allowed_marker_ids解除保护；也不把所有Cream一律当用户锚点。

新增用户指定锚点默认Cream并写入上述稳定前缀；其他自动同步锚点仍Blue。写入计划的预期marker属性须与新版本一致，旧计划应重建预检，不静默替换已有人工作标。保护检查同时接入02删区冲突、最终marker_check及锚点新增入口。

## 原音轨删口与尾声接口（rc.6）

新的删口译编译/预检须携带`speech_boundary_policy: "subtitle-audio-junction-v1"`。`speech_junctions`为每个含口译的合并删区保存唯一记录：`delete_range`、`actual_substantive_end_frame`、`alignment_ref`、`listening_ref`。删区起点必须等于原音轨实质讲话（含最后一字与自然尾音）的已核定结束帧，坐标先映射到本轮底稿。字幕末帧只作比对，不替代原音轨边界。

`alignment_ref`引用`kind: subtitle_audio_alignment`文件，包含`baseline_fingerprint`、`subtitle_audio_matched`、`reviewed_range`及真实`evidence_ref`；`listening_ref`引用`kind: human_audio_review`文件，包含同版指纹、`method: human_listening`、审阅者、实际观察时间、覆盖接头前后上下文的`reviewed_range`、`actual_substantive_end_frame`、`boundary_certain`、`last_word_and_release_preserved`、证据引用。有ASR/VAD/声音匹配结果不等于具备这一真实试听记录。文件哈希及元数据验证只检查记录一致性，不认证人的行为，禁止编造日志。

尾声使用`purpose: post_lecture_tail`，实际角色仍为lecturer/none，不伪装成interpreter。另填`meaningful: false`、`substantive_lecture_complete: true`、`tail_event`（nonsemantic_words/filler/cough/silence）和实际字词/事件；保持保护/重叠/冲突/互动四标志为明确false。必须没有相交中文字幕、且紧邻后续已确认可删的repeat_interpretation，一起成为同一删区，不能单独删尾声或只删后续口译留下碎尾。尾声的junction记录另有`role_match_ref/picture_ref/semantic_ref`，分别引用role_match_review、continuous_picture_review、semantic_review文件，绑定指纹、覆盖范围、confirmed与真实证据引用；试听记录须确认tail_nonsemantic_confirmed。

句内停顿可登记purpose=intra_sentence_pause；连续字幕覆盖且前后均主讲的无声停顿也按保留处理。无字幕真实短回应登记response/question/interaction及保护标志。证据冲突或边界听不准的候选改为review，保留范围直到复核；非法删除计划会被阻止，不自动修剪或假填听审。预检与独立回执新增speech_boundary检查和speech_boundary_policy_verified，旧版本报告不能放行新写入或最终内容验收。

合成测试和模拟证据接口仅用于验证取舍、源帧、字幕与立体声映射；不产生真实课程听审结论。


## rc.7 机器复核状态

工作副本执行允许review_mode=machine的联合证据分支（字段见interpretation.md），不要求先获得人工试听。check在现场结构、内容证据与原音边界均通过时可返回machine-reviewed及成功退出；actual_listening_pass/final_content_pass仍保持真实结果。未解决review保留在副本内；不能删除保护范围。最终人工验收集中一次完成。课程调度与恢复使用course_runner.py，SDK写入结果不明先只读回读，禁止重复导入。


## 二号短画面写后验收

二号短画面只允许经证据核定的同步删剪，不生成或接受延伸、定格、借画、覆盖计划。按经核定的原片源帧回读最终二号，核实保留画面、同期音轨、字幕和标记没有被替换；历史修画回执不能作为新流程的验收依据。遇到历史修画或人工改动，保留原工程并报告具体差异，不自行撤销。
