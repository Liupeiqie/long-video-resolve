# 固化回填 JSON 模板速查

> **省 Token 铁律**：每次 `fine_headless.py` 停在 `needs-agent` / `needs-evidence` / `waiting-human` 时，程序已经把**预绑定好 `handoff_id`、`candidate_fingerprint`、SHA-256 哈希和待审 ID 的完整模板**直接写进 `headless-rc19/request-items/<stage>.json` 的 `review_template` 字段（目标保存路径在同文件的 `target_review_path`）。
>
> **直接复制 `review_template`、把 `<FILL_...>` 替换成真实核验结论与依据即可，不要反复读 `scripts/*.py` 查字段名。**

---

## 1. `5.1_alignment` → `reviews/alignment-review.json`

```json
{
  "handoff_id": "<HANDOFF_ID>",
  "segments": {
    "1": {
      "candidate_sha256": "<CANDIDATE_ALIGNED_SHA256>",
      "audio_sha256": "<AUDIO_SHA256>",
      "target_sha256": "<TARGET_SHA256>",
      "checkpoints": {
        "head": { "cue_id": 1, "matched": true, "evidence": "<首句听核依据>" },
        "middle": { "cue_id": 100, "matched": true, "evidence": "<中句听核依据>" },
        "tail": { "cue_id": 200, "matched": true, "evidence": "<尾句听核依据>" }
      },
      "flagged_cue_reviews": {
        "42": { "evidence": "<低置信度条目听核依据>" }
      }
    }
  }
}
```

## 2. `5.2_source_reference` → `reviews/source-reference.json`

```json
{
  "handoff_id": "<HANDOFF_ID>",
  "language": "<目标语中文名，如 土耳其语>",
  "original": {
    "kind": "uploaded-rough-original-picture-and-audio",
    "segments": { "1": "<直接复用 request-items 中的 original-1>" }
  },
  "pieces": [
    {
      "id": "seg1-host-speech",
      "ordinal": 1,
      "source_frames": [0, 9700],
      "return_frames": [0, 9700],
      "frame_sync": true,
      "kind": "speech",
      "evidence": { "path": "<探针证据JSON绝对路径>", "sha256": "<SHA256>" }
    }
  ],
  "events": [
    {
      "event_id": "seg1-handover-applause",
      "ordinal": 1,
      "kind": "applause",
      "source_frames": [9700, 10200],
      "return_frames": [9700, 10200],
      "return_preserved": true,
      "evidence": { "path": "<探针证据JSON绝对路径>", "sha256": "<SHA256>" }
    }
  ]
}
```

## 3. `5.2_assembly`（如有待复核切镜）→ `scenes/NN/review.json`

> 注意：字段名是 `action`（`keep` 或 `reject`）和 `reason`，不是 `decision`/`evidence`。

```json
{
  "scan_sha256": "<scenes/NN/scan.json 原始字节 SHA256>",
  "decisions": [
    { "frame": 1234, "action": "keep", "reason": "<画面切镜依据>" }
  ]
}
```

## 4. `5.3_volume` → `reviews/volume.json`

### 第一遍（`id: "A1-level"`）
优先使用 `zone_decisions` 按片区填，自动增益用 `use_recommended_auto_gains: true`：

```json
{
  "handoff_id": "<HANDOFF_ID>",
  "candidate_fingerprint": "<5.2快照fingerprint>",
  "measurement_sha256": "<initial measurement sha256>",
  "level_decision": "locally_adjusted_and_remeasured",
  "use_recommended_auto_gains": true,
  "gains_db": {},
  "gain_regions": [],
  "observed": { "uneven_regions_auditioned": true },
  "zone_decisions": [
    { "zone_id": "vol-zone-01", "result": "adjust", "evidence": "<片区抽听与峰值依据>" }
  ],
  "evidence": "<整片 A1 音量听感与测算总结>"
}
```

### 第二遍复核（`id: "A1-adjusted"`）
**保留第一遍全部字段**，追加 `adjusted_measurement_sha256`、`observed` 四项全 `true`、`adjusted_zone_decisions`（全部 `result: "keep"`）：

```json
{
  "observed": {
    "uneven_regions_auditioned": true,
    "adjusted_distribution_remeasured": true,
    "sync_verified": true,
    "cut_joints_auditioned": true
  },
  "adjusted_measurement_sha256": "<adjusted measurement sha256>",
  "adjusted_zone_decisions": [
    { "zone_id": "vol-zone-01", "result": "keep", "evidence": "<调后同窗复听与接点依据>" }
  ]
}
```

## 5. `5.5_5.6_silence` → `reviews/protection.json`

> 注意：每条 `protected` 的 `boundary_evidence` **不能**与 `known_green_events` 原 `evidence` 相同。

```json
{
  "handoff_id": "<HANDOFF_ID>",
  "candidate_fingerprint": "<5.2组装快照fingerprint>",
  "policy": "headless-rough-cue-audio-v8",
  "a1_speech_scan": { "path": "<a1-speech JSON路径>", "sha256": "<SHA256>" },
  "protection_scan_complete": true,
  "green_boundaries_checked": true,
  "protection_evidence": "<A1 VAD 与现场声边界复核依据>",
  "protected": [
    {
      "frames": [9700, 10200],
      "event_id": "seg1-handover-applause",
      "reason": "applause",
      "evidence": { "path": "<原事件证据>", "sha256": "<SHA256>" },
      "boundary_evidence": { "path": "<独立边界核验依据或非重复文本>", "sha256": "<SHA256>" }
    }
  ],
  "pending_sounds": [],
  "tail": {
    "target_content_complete": true,
    "evidence": "<片尾原画原声与末句完整性依据>"
  }
}
```

## 6. `5.7_restore` → `reviews/restore.json`

```json
{
  "handoff_id": "<HANDOFF_ID>",
  "candidate_fingerprint": "<5.6快照fingerprint>",
  "boundaries": {
    "<event_id>": {
      "range": [1000, 1200],
      "restore_components": ["video", "audio"],
      "evidence": "<恢复边界依据>",
      "speech_boundaries_verified": true,
      "picture_boundaries_verified": true,
      "audio_source_frames": [1000, 1200],
      "source_audio_content_checked": true,
      "unrelated_source_speech_excluded": true,
      "original_av_verified": true,
      "audio_boundary_evidence": "<原声边界核验依据>"
    }
  }
}
```

## 7. `5.8_cuts` → `reviews/cuts.json`

```json
{
  "handoff_id": "<HANDOFF_ID>",
  "candidate_fingerprint": "<5.7快照fingerprint>",
  "decisions": {
    "cut-3194": { "decision": "keep", "evidence": "<查看 cut-sheet 拼图后的视觉依据>" },
    "cut-6603": { "decision": "yellow", "evidence": "<同机位跳接视觉依据>" }
  }
}
```

## 8. `5.8_finishing` → `reviews/finishing.json`

```json
{
  "handoff_id": "<HANDOFF_ID>",
  "candidate_fingerprint": "<5.8_cuts快照fingerprint>",
  "fades": {},
  "cutaways": [],
  "evidence": "<笑声无淡化、连续掌声仅外侧淡化、其他原声端点及观众补镜核查依据>"
}
```

## 9. `5.8_final_short_scan` → `reviews/short-shots.json`

```json
{
  "handoff_id": "<HANDOFF_ID>",
  "candidate_fingerprint": "<5.8_finishing快照fingerprint>",
  "short_shot_resolutions": [
    {
      "frames": [1200, 1300],
      "resolution": "meaningful-native-shot",
      "actual_playback_checked": true,
      "required_picture_verified": true,
      "reason": "<保留原因>",
      "evidence": "<实看画面依据>"
    }
  ]
}
```

## 10. `5.9_subtitle_timing` → `reviews/subtitles.json`

```json
{
  "handoff_id": "<HANDOFF_ID>",
  "candidate_fingerprint": "<5.8_finishing快照fingerprint>",
  "decisions": {
    "<item_id>": { "decision": "keep", "evidence": "<字幕边缘核验依据>" }
  }
}
```

## 11. `5.11_5.12_overlays` → `reviews/titles.json`

```json
{
  "handoff_id": "<HANDOFF_ID>",
  "candidate_fingerprint": "<5.9快照fingerprint>",
  "content_category": "lecture",
  "caption_timing_verified": true,
  "ending": {
    "status": "applause",
    "frame": 80388,
    "evidence": "<片尾绿标或无掌声核验依据>"
  },
  "text": {
    "target_course": { "topic": "<目标语标题>", "venue": "<目标语场地>", "date": "<目标语日期>" },
    "speaker": { "target_name": "<目标语讲者>", "chinese_name": "<中文讲者>" },
    "chinese_course": { "topic": "<中文标题>", "venue": "<中文场地>", "date": "2014/11/10" }
  },
  "copy_fit": {},
  "translation_source": {
    "schema": 1,
    "status": "approved-title-row",
    "language": "<目标语中文名>",
    "course": { "chinese_title": "<书名号内中文标题>", "content": "lecture" },
    "workbook": { "path": "<审定Excel绝对路径>", "sha256": "<SHA256>" },
    "sheet": "<工作表名>",
    "row": 10
  },
  "text_evidence": "<Excel 行号与 SHA256 依据>"
}
```

## 12. `pre_render_approval` → `reviews/export-approval.json`（须获用户明确授权）

```json
{
  "handoff_id": "<HANDOFF_ID>",
  "purpose": "fine-pre-render",
  "review_packet_sha256": "<packet sha256>",
  "approved": true,
  "review_choice": "render-without-resolve-review",
  "profile": "Main",
  "evidence": "<用户明确授权导出记录>"
}
```

## 13. `6.3_acceptance` → `reviews/delivery-playback.json`

```json
{
  "handoff_id": "<HANDOFF_ID>",
  "candidate_fingerprint": "<5.12快照fingerprint>",
  "delivery_sha256": "<delivery.json sha256>",
  "hd_video_opened": true,
  "hd_has_titles_and_captions": true,
  "external_srt_sync": true,
  "evidence": "<打开高清 MOV 与外挂 SRT 核验依据>"
}
```
