# 接头计划：8 帧淡化、6 帧尾量、字幕边缘补镜

这是本地计划接口，供后续已获授权的测试轴执行与核对。计划始终 `applied:false`，不连接 Resolve。实际声画判定、安全余量和最终听感由同版原画／原声／回片证据支持，脚本不凭时长推断。

## 调用与版本

```sh
python3 long-video-resolve-fine-edit/scripts/fine_edit.py finishing-plan \
  --handoff <课程语种精剪目录/handoff.json> \
  --snapshot <当前过程轴SDK快照.json> \
  --review <接头审查.json>
```

使用本机原有隔离 Python。输出在交接目录的 `finishing/plan-fine-finishing-v1-8f6f-<快照hash>-<审查hash>.json`，同版复跑复用；改变审查或修订生成新计划。保存文件使用现有语种运行锁，不覆盖旧政策的计划。

`process.json`、快照及审查绑定同一 `handoff_id`、语种、工程和过程轴 ID。快照必须有有效 `fingerprint` 及 `provenance:"resolve-sdk-live"`；单元测试中的模拟快照只证明离线逻辑。

## 审查字段

`binding` 包含 `handoff_id`、`language`、`project_id`、`timeline_id`、`timeline_revision`（快照 fingerprint）。`main_frames:[a,b]` 是当前正片的绝对半开帧范围，排除后方备用素材。`fades` 和 `cutaways` 必须明确给清单，无项目用 `[]`。

原声淡化每项：

审查顶层同时引用本课 `source_reference:{path,sha256}`。只对核准原声事件安排淡化，普通目标语讲话不能逐片段默认淡化；与原始讲话及正文的独立核对见[内容完整性](content-integrity.md)。其他原声事件另附绑定同一event_id/kind、native_event_fade_approved:true和具体evidence的event_fade_basis文件，不泛化到全轨。

```json
{
  "id": "native-applause-1",
  "event_id": "<source-reference中的掌声或笑声事件ID>",
  "event_audio_source_frames": [0, 40],
  "unrelated_source_speech_excluded": true,
  "clip": {"track": 1, "path": "<当前音频文件绝对路径>", "src": 0, "start": 1000, "end": 1040},
  "safe_in": [1000, 1008],
  "safe_out": [1032, 1040],
  "protected": [[1008, 1032]],
  "evidence": "同版原画与当前轨道声音核查的具体记录和时码"
}
```

`clip` 五个字段须唯一匹配当前音频片段。`safe_in` 从片段起点开始、`safe_out` 到片段终点结束，表示已确认可淡化的声音余量；`protected` 登记片段内不可压低的发声区间。两端各能容纳 8 帧且不碰保护声音才输出 `planned`，否则 `needs-review`；不截短成其他帧数冒充通过。8 帧按本轴帧率计算。

观众补镜使用 `subtitle_track`（正整数）、`final_subtitle_track_verified:true`、`all_final_subtitle_clips_enabled:true` 和 `subtitle_track_evidence`，证明该修订唯一启用、条目全启用的最终字幕轨。通用 SDK 快照未记录条目启用状态，须另有原生回读依据；该轨仍有禁用字幕条目时本入口暂停该计划，不能把隐藏条目当候选。每项：

```json
{
  "id": "audience-1",
  "media": {"path": "<交接内独立观众素材绝对路径>", "sha256": "<同版hash>"},
  "frames": [1100, 1200],
  "source_frames": [30, 130],
  "safe_timeline_frames": [1080, 1200],
  "safe_source_frames": [0, 200],
  "cover_frames": [1130, 1140],
  "picture_group": "audience-middle-left",
  "evidence": "观众内容适合该处且能遮住跳变的连续帧复核记录"
}
```

`media` 必须与本课 `handoff.audience` 中唯一资产记录相同并通过哈希核对，同帧率原速使用。`source_frames` 以所用媒体文件的首帧为零。多个素材共用原始长片时可用 `asset_source_frames` 指明选用的交接资产范围。`safe_timeline_frames`、`safe_source_frames` 限定经核准可调整的画面与源余量，`cover_frames` 为必须遮住的跳变区间。起点或终点任意一端已贴字幕边缘就保持落点。需要调整时只移动一端，选最小调整，等距取较早落点。现存 V3 必须与同批新补镜错开。

Headless 审查按 5.8 的选镜顺序填写 `picture_group` 与 `picture_verified:true`，并在 5.9 按最终轴回读时长、完整遮挡和画面复用间隔。

找不到安全候选时输出 `retained-exception`，保留原有效补镜及原因。这不是“禁止继续”，也不是已经上轴。计划不改变音轨、字幕、标记和正片总长。5.9 变更字幕边缘后需更新快照、审查及计划。

## 尾量与验收

5.6按2026-12-03更正执行：当前字幕空段且A1无人声、非中插／真实互动笑声等事件直接删除；前段总留6帧，下一句起音60ms只算一次，不叠加旧尾音60ms。没有最短删区门槛。

实际应用后保存每项原／新边界、请求与实际尾量、淡化帧数及原生回读／播放证据；因不足余量或无合适字幕边缘保留的例外列时码。`progress` 的 `caption_edges` 即使跳过字幕修改，也须有 `outgoing_tail_6frames_reviewed`、`native_audio_fades_8frames_reviewed`、`cutaway_subtitle_edges_reviewed`。这些字段表示已对照同版实际结果和例外清单复核，不能由本计划自动填 true。

无效内容通道按已核准精确删除边界处理，不再机械加一次留量，避免保留几帧独立残镜。当前版本见 [无效段清理](empty-content-cleanup.md)。
