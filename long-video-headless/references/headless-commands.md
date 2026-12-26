# `long-video-headless` 无头执行唯一命令卡（v2）

> 所有 `<python>` 均指虚拟环境完整 Python 解释器（严禁假设 PATH 上存在裸 `python`）。`bootstrap.py` / `ffmpeg_env.py` 会自动探测 `ffmpeg-full` 与缺失 dylib fallback；`bootstrap.py` / `intake_probe.py` / `course_runner.py` / `subscription_runner.py` 默认输出紧凑 JSON 并将完整结果写入磁盘（加 `--full` 可输出完整 JSON）。

---

## 0. 一键部署与开跑前自检

```sh
# 首次部署（支持离线 --wheelhouse 与 --models-dir，自动探测 ffmpeg-full）
<python> scripts/bootstrap.py init --venv <venv目录> [--wheelhouse <目录>] [--models-dir <目录>] [--ffmpeg-bin <目录>] [--workdir <工作目录>]

# 每次开跑前强制体检（engines + FFmpeg 能力门禁 + PACKAGE.json SHA256 + ONNX 模型 + 目录探测）
<python> scripts/bootstrap.py check --workdir <工作目录>
# 等效底层命令：
<python> scripts/setup_env.py doctor --workdir <工作目录>
```

---

## 1. 接单探针与建档

```sh
# 快速接单探针（<5s，输出 intake-probe.json 与 3–4 段 10s WAV 采样）
<python> scripts/intake_probe.py --video <原片.mp4> --srt <原字幕.srt> --out-dir <接单临时目录>
# （兼容转发壳：review_packager.py probe-intake ...）

# 按 intake.json 建档并启动 v2 流水线
<python> scripts/course_runner.py --intake <intake.json>
# 断点续跑：
<python> scripts/course_runner.py --course <course.json> --interpretation <present|absent> --resume
```

---

### 分类建档与续跑约束

`course_plan.py init` 支持 `--category <speech|qa|course> --subprofile <八子类之一> --interpretation <present|absent|unknown>`，与 `--content` 必须一致。Runner 把同一 `content_route` 写入清单与运行态，续跑参数完整保留分类、子类、口译与预览开关。

标题「问答/答疑/Q&A/独立词 QA」与「演讲/讲座/speech/lecture」分别初判；混合名称必须确认，其余（包括「开示」）默认候选课程。探针输出 `conflicts` 与原片 `source_frames/start_s`；未确认片在批次显示 `needs-evidence`，其余片继续。批次既有清单与行内/顶层分类覆盖矛盾会失败。

直属写入命令要求已锁定 `content_route`。旧工程先用 Runner 明确分类、子类与口译状态，核验原片/SRT 哈希后兼容建锁；无分类或无来源指纹须补齐。生产 `--config` 不能提供 `stages`，`--offline` 只供隔离测试。无口译路线不执行 `stage3` / `stage3-recut`。

## 2. v2 确定性粗剪全阶段命令

### 多模态感知统一调度（免费宿主订阅模式，推荐）

```sh
# 1) 生成含完整 prompt/media/version_key/强校验契约的分批作业计划（默认紧凑摘要，加 --full 输出完整 JSON）
<python> scripts/subscription_runner.py plan --stage <intake|stage1|stage2|stage2-followups|stage3|stage3-recut|stage4|stage6> --course <course.json> --run <rough-cut> [--round N] [--batch-size 3] [--full]

# 2) 至多 4 个具备听音能力的宿主工作者并发读取 batches_dir/batches[].job；每个独立作业默认 3 项
# 工作者只返回 task_id/payload JSON，主控统一强校验落盘（自动记录批次耗时与可选 Token/模型），勿让工作者共写观察
<python> scripts/subscription_runner.py record --plan <evidence/subscription-plan/...json> --input <results.json> [--started-epoch E] [--duration-seconds S] [--model M] [--usage-json JSON] [--full]

# 3) 校验本阶段全部 obs-*.json 与聚合输出齐备合规
<python> scripts/subscription_runner.py verify --plan <evidence/subscription-plan/...json> [--full]
```

> 若配置了正式 REST API，也可直接运行 `<python> scripts/api_batch_runner.py <stage> --course <course.json> --run <rough-cut>`。

主控禁止串行把全课音频和拼图读入自身上下文。已完成任务由计划的 `already_done` 自动排除；没有并发听音宿主且未配正式 API 时，报告缺失能力，不能静默改为主控全片串听。

片头淡入裁切以首音/首条字幕为上限，剩余源片淡入交 Stage 6 实看实听。末条字幕后至少 2 秒的尾段固定出 `outro_packaging` 声画窗；长尾多窗覆盖。包装卡文字提到心咒/回向不等于现场念诵，真实念诵仍受保护。

### 各阶段确定性准备与编译命令

| 阶段 | 准备 / 声学命令 | 感知阶段名 | 确定性编译命令 |
| :--- | :--- | :--- | :--- |
| **Stage 1 镜头分类** | `scene_packager.py --course <c> --run <r>`<br>`stage1_cut_screener.py --course <c> --run <r>` | `stage1` | `deterministic_compiler.py scenes --course <c> --run <r>` |
| **Stage 2 删留裁决** | `local_acoustics.py --course <c> --run <r>`<br>`boundary_adjudicator.py plan-perception --course <c> --run <r>` | `stage2` / `stage2-followups` | `boundary_adjudicator.py adjudicate --course <c> --run <r>`<br>`deterministic_compiler.py decisions --course <c> --run <r>` |
| **Stage 3 残译复查** | 由 `course_runner.py --resume` 触发 | `stage3` / `stage3-recut` | `deterministic_compiler.py residual --course <c> --run <r>` |
| **Stage 4 锚点核定** | `stage4_visual_coverage.py browse --course <c> --run <r>` | `stage4` | `deterministic_compiler.py anchors --course <c> --run <r>` |
| **Stage 5 画面收尾** | 由 `course_runner.py --resume` 触发 | — | `deterministic_compiler.py picture --course <c> --run <r>` |
| **Stage 6 接头验收** | `joins_evidence.py --course <c> --run <r>` | `stage6` | `deterministic_compiler.py finish --course <c> --run <r>` |

每阶段编译完成后，均运行 `course_runner.py --course <c> --interpretation <present|absent> --resume` 推进状态机，直至输出 `02.otio`、`edited.srt`、`02-review.mp4`、`observability/performance.html`。

无口译 `course.standard` 的新 Stage 2 计划可包含最长 180 秒的纯音频常规窗。逐窗实听完整 WAV，结合字幕与声学线索记录保护事件与语态变化。标记为声画小窗的任务必须同时核查 WAV 和 PNG。Stage 4 `browse` 会为纯音频窗检出的语态变化准备对应图片任务。已有旧切窗计划时，继续提交既定待审项或直接执行 `adjudicate`，无需重建计划。

---

## 3. 交付、达芬奇只读导入、跨机搬迁与发行打包

```sh
# 中文母本主块生成（默认 120s 上限）与多语种分组并发合并、补黑规划、重译核验与分段
<python> scripts/delivery_plan.py chinese-master --course <course.json> --run <rough-cut> [--max-duration-ms 120000]
<python> scripts/delivery_plan.py merge-jobs-init|claim|record|status|base|merge|shared-padding|source-merge|segments ...
<python> scripts/delivery_plan.py verify-retranslation --course <course.json> --run <rough-cut> --language-code <code> --srt <retranslated.srt> [--merge <merge.json>]

# 项目 6 目录与正式导出/上传命名严格巡检
<python> scripts/workspace_guard.py check --course <course.json> --strict

# 无头 H.265 MOV 导出（支持 original / padded 双底板组与硬件编码自动探测）
<python> scripts/media_engine.py export --base <original|padded> --encoder auto ...

# 三号素材与原声保护中插（含无字幕念咒）导出
<python> scripts/aux_media.py plan|export|export-protected ...

# 一键导入 DaVinci Resolve 只读审阅副本与 04 合并字幕轴（自动校验 P0 门禁、V1/A1 零切口黑缝、语速调时及 SRT SHA256）
# 严禁绕过本命令手写 Resolve AppendToTimeline 脚本组装 02/04 轴，严禁跳过 merge 直接导入重译 SRT
<python> scripts/headless_timeline.py import-resolve --run <rough-cut> --project <工程名>
<python> scripts/headless_timeline.py import-merged-subtitles --run <rough-cut> --manifest <resolve-04-manifest.json> --project <工程名>

# 只读巡检任意已打开的达芬奇时间线是否存在切口 1 帧黑洞/断帧
<python> scripts/headless_timeline.py check-resolve-gaps [--project <工程名>] [--timeline <时间线名>]

# 跨电脑/换盘符搬迁续跑（搬迁前导出可移植清单，搬迁后校验 SHA256 重绑）
<python> scripts/course_relocate.py export-portable --course-dir <课程目录>
<python> scripts/course_relocate.py rebind --course-dir <新课程目录> --source-video <新原片> [--source-srt <新字幕>]

# 构建纯净运行时团队发行包（排除全部 test_*.py）
<python> scripts/build_dist.py --out-dir <dist目录> [--zip <dist.zip>]
```

### Resolve 连续性巡检说明

`check-resolve-gaps` 默认扫描 V1 及全部已定义音轨 A1..A(N)，包含空轨缺失、片头/片尾与切口空洞；未提供 `--timeline` 时检查当前轴。`--project` 会调用 `LoadProject` 加载指定工程。输出帧号为 Resolve 绝对帧号、区间为左闭右开；`tc` 为从轴起点计算的名义帧率 NDF 显示，并非源时间码或原生 DF。`fps_verified: false` 表示帧率未知，不能通过巡检。`suspected_diagnosis` 中的 `append_endframe_off_by_one` 仅根据源偏移与片段时长推测原因，不代表已证明导入器故障。02/04 导入要求 V1 与所有定义音轨连续；01/03 按各自多轨画面与原声音频的并集覆盖验收。

### 导出前审阅签收

两种方式均须已有用户实际审核通过依据，不能由脚本代替人工审核：

```sh
# 离线审片：先生成预览，人工看过后签收
<python> scripts/media_engine.py preview --course <c> --run <r>
<python> scripts/media_engine.py accept --course <c> --run <r> --evidence <实际审片依据>
# 已在 Resolve 审过二号轴：直接同版原生回读签收，无需再压预览
<python> scripts/media_engine.py accept-resolve --course <c> --run <r> --project <工程名> --timeline <二号轴名> --evidence <实际审片依据>
```

Resolve 方式要求已打开指定工程，原生轴的源画面区间、立体声音轨、字幕、帧率与当前 Headless 采用版一致；导出每段前再次回读已签收的原生指纹。更改后须重新核对签收。导出/上传授权仍独立核验，正式导出后的音画和字幕轨检查不省略。

原版导出按源 PTS 有界读取；macOS 硬解只在支持的源格式及短样本探测通过后启用，失败回退软件解码并记录。并行预览逐片核验并固定 NTSC 时间戳，单路也处理全部分片，字幕封装前置检查不改源文。完全落在原声替换区的字幕块标注为不计配音提速；包含普通配音的混合块保留原有语速复核要求。

### HeyGen 固定配置与上传

**网页默认常为 Speed；建项目前必须切换 Precision（`mode: "precision"`）。** 动态时长 `enable_video_stretching: false`、语音优化 `enable_speech_enhancement: false`、保留背景声 `keep_background_sound: false` / `disable_music_track: true`，保留原始质量与格式 `keep_the_same_format: true`；选择校对后再翻译 `proofread_before_translate: true`，来源为同段合并纯中文 SRT。`generation_allowed: false`，永不自动生成。蒙古语选 `Mongolian (Mongolia)`；其他语种及逐项网页核对表见 [HeyGen 指南](heygen-onboarding-and-upload.md)。

```sh
# 仅准备本地合同；导出、上传分别须有用户当次明确授权
<python> scripts/delivery_plan.py upload-packet --course <course.json> --run <rough-cut> --approval <上传授权.json> --segment 1 --language 蒙古语 --version <定稿版本>
# 零网络预检全套固定配置与文件哈希；实际上传时移除 --dry-run
<python> scripts/heygen_api_upload.py --course <course.json> --intent <intent.json> --account <同授权账户> --dry-run
# 网页建项后登记完整设置及实际回读证据；缺项或 Speed 均硬拦截
<python> scripts/delivery_plan.py register-proofread --course <course.json> --run <rough-cut> --remote-receipt <远端完整回读.json>
```

建好项目停在 `await-manual-track-speaker-setup`，人工选好 Track/Speaker/Voice 并保存后只下载一次共享 Excel。后续 `upload-packet --workbook-bundle <bundle.json>` 复用同一项目，`heygen_upload.py submit-existing` 在提交前及保存后核验全套固定配置，不重新上传视频。
