# 精剪做完怎么判定

5.6删剪、5.7恢复、字幕收尾及人工验收所引用的证据均需当前修订的 `integrity_receipt:{path,sha256}`。它由[内容完整性检查](content-integrity.md)生成并从原审定正文、原回片raw声学依据和当前快照重算；不能用删后字幕与删后音频彼此相符代替原内容完整。此检查嵌入原步骤，不改变人工验收、导出授权或发布规则。

- 用户要求在达芬奇审阅精剪成品时，提交前应完成除正式导出外的剪辑、补镜、字幕修边和样式工作。候选、待删范围或仅保存过程轴属于中间状态，不能命名或报告为精剪成品。已确认且已获授权的非互动无声空段应实际删除并同步合拢；互动、掌声、笑声和无法辨明的声音按证据保留，不能因等待审阅而把已确定的机械处理留给用户。
- 字幕可见性必须在当前时间线的实际播放预览中核实，包含长双语字幕、片头、片尾和飞标同屏。只核参数、无字幕的 SDK 静帧或保存成功不能证明字幕未被遮挡、裁出画面。局部截图不代替 6.1 全片听看；未完成的听审和具体疑点必须如实列出。
- 「可人工验收」不等于「正式成片交付」。安全蓝标须按 5.6 处理，红标与不确定声保留并记录，无中插必须由同版交接证明；飞标、字幕样式和逐句拍屏不能仅凭有过程轴就跳过。
- 用 `fine_edit.py progress --handoff ... --review ...` 汇总当前同课程、语种、时间线 ID 和修订的证据。工具只核证据绑定和必填回读项，不替代实际波形、画面或人审。
- 审查清单含 `handoff_id`、`language`、`timeline_id`、`timeline_revision`、`goal`（`process` 或 `delivery`）和 `stages`。每步的 `status` 为 `passed`、`skipped`、`pending` 或 `blocked`。通过／跳过要有 `reason` + `evidence:{path,sha256}`，跳过另给 `skip_code`。证据 JSON 绑定相应 ID、阶段、状态和实际 `observed` 检查项。
- 阻塞要填具体原因，涉及局部画面或字幕则填时码。结果会列 `must_notify_user` 和各语种/时码/原因。未知证据为未完成。
- 此入口让验收不再漏项，不代表音量、静音删剪、补镜、字幕修边、字幕样式已全部自动化。

- 5.6 保留兼容字段 `approved_silence_edits`，但不再接受 `no_approved_ranges`。只在本版蓝标计划无可自动删范围时用 `no_auto_eligible_blue` 跳过。通过和跳过均带 `blue_plan: {path,sha256}`；有可删范围则必须提供 `post_edit_snapshot: {path,sha256}` 的实际 Resolve SDK 回读，音画、字幕、标记和时长与合拢预期一致才算通过。仅算好计划而未写入标为阻塞，不是验收版。
- 若后续仅新增无关V4/V5显示，保留原阶段实际 `stage_snapshot:{path,sha256}`，总审查提供 `current_snapshot:{path,sha256}`；工具比较阶段相关内容，两个快照均须为同工程同轴SDK回读。声音、正文、保护标记或其他相关内容变动须重新回读该阶段；旧 `observed.silence_outcome_preserved` 布尔项不再是延续证据。
- 2026-11-26：5.6 当时政策为 `fine-blue-ripple-v3-tail6`（当时由v4替代；当前v5按实际蓝标帧且不叠加旧留量），在原有两侧 100 ms 之外给前段尾部再留 6 帧；旧 v2 计划需重新计算，不能冒充当前尾量已核。`caption_edges` 的通过及跳过均须复核 `outgoing_tail_6frames_reviewed`、`native_audio_fades_8frames_reviewed`、`cutaway_subtitle_edges_reviewed`，附当前原生回读／播放及例外明细。掌声等原声淡入淡出各 8 帧；观众补镜尽量对齐字幕任意一端。无相关项目也须明确检查后记不适用。离线 `finishing-plan` 不等于已上轴，见[字段和验收](finishing-plan.md)。


2026-11-25：新增 `source_reference` 原画/原声/回片内容对应项，位于组装前。5.6 采用 `fine-blue-ripple-v2-source` 并核对实际对应文件；旧无原画依据计划失效。`insert_restore` 同时核对 source-reference 中回片遗漏的现场事件，不能仅因 PPT 清单为空就跳过。详见[原画对应与恢复证据](source-return-reference.md)。

2026-11-26 本轮：source-reference 改为实际上传粗剪文件的 `source-return-content-v2-uploaded-rough`，旧未剪原片依据需重核；删剪为 `fine-blue-ripple-v4-empty-content`。同版 empty_content 内容证据可处理底噪／呼吸与短残片，不使用单一能量门槛否决；原画事件继续保护。cutaways 通过或跳过均核准当前 short_scan 及逐项 short_shot_resolutions，未解释短残镜不能通过。详见 [无效段清理](empty-content-cleanup.md)。模型运行、离线模拟、计划生成和实际 SDK 删除分别记录。

- `caption_edges` 通过或跳过均须提供 `final_caption_receipt:{path,sha256}`，由 `caption-apply` 的实际回读生成。当前轴修订、语种、正文及开口均核准后才可验收，原声学稿和初步显示稿不能代替。提交导出审查带同字段，成品副本逐条相对时码须一致。

当前5.3须有sound_level_report，不能只凭两个检查勾通过；5.5须有共用A1 VAD的marker_report及marker_snapshot实际范围回读。5.6只接受fine-blue-ripple-v7-caption-empty-sym6-min500ms与同版输入，旧绿标豁免／旧单侧留白计划须重算；前后对称各留6帧、净可删空段需 ≥ 500ms。可删空段由当前字幕、A1和真实事件计算，不依赖旧Blue。仍有可删帧而没有实际回读时不能跳过或通过。

5.11飞标完成度须读取当前语言包、同课原生fit与整条5/1/2铺设journal。每段真实导出的Fusion合成、角色、起止帧、UID和连续覆盖须可重读；单帧宽度或布尔勾选不能代替整条铺设。模板技术样例通过不代表本课文案、整轴或人工审阅通过。

正文字幕按[集中语种标准](subtitle-styles.md)验收，11语种都必须逐条匹配对应双字体Text+模板、原文和时码。目标语最多2行＋中文1行，载体变换、实际字形/行距及同屏V4间距均有回读。绑定当前电脑、Resolve安装及字体文件；换机不沿用别机回执。历史蒙古语pending或旧id/mn单独门槛不再指导当前版。

## 2026-11-30 原语误回填修复

source-reference采用v3，普通speech仅作内容对应和保护，不得进入恢复清单。旧v2清单须重审，现场事件按restore_components及实际audio_source_frames核准；不重建过程轴，不自动改正式工程。

insert_restore通过及无中插跳过均需observed.original_speech_not_reintroduced:true，依据为当前A1新增音频源、具体内容及对照轨隔离回读。待恢复现场事件逐项回执含restored_components；video-only须证明target_audio_preserved:true、original_audio_added:false；audio须同一audio_source_frames、source_audio_content_checked:true、unrelated_source_speech_excluded:true。不能用原语短词填目标语缺句，也不能把video-only当声画恢复。仅登记这些证据不表示脚本自动听辨了声源或已修复正式课程。

正式交付检查改为`export_authorized`、`hd_video_opened`、`hd_has_titles_and_captions`和`external_srt_sync`；实际文件及回看证据见[最终交付](final-delivery.md)（导出至同级`成品目录/<课程项目名>/{视频,字幕}`，不再导出纯净版及独立音频）。正文样式必须通过5.12精确语种模板应用和回读，不以轨道存在或一条样例代替整轨双字体完成。

人工成片通过还需 `approvals:{path,sha256}` 指向逐对象批准数组。每项包含 object:{kind:"course-review",id:当前timeline_id,scope:"course"}，decision:"approved"，source:{quote:用户原话,log_ref:原消息引用}，binding:{handoff_id,domain:"final-timeline",domain_fp:当前timeline_revision}。日期81%、单条字幕或单字段批准只作用于对应对象，不传播成整课或交付通过。已有匹配的明确批准直接复用，不重复询问。

正式交付通过必须绑定 `accepted:{path,sha256}`，回读同一 `delivery.json`、播放核验及两件实际文件（带飞标与字幕的高清 `.mov`、同前缀 `.srt`），不以 export_authorized 等布尔项代替真实交付。
