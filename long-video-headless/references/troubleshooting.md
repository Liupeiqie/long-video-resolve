# `long-video-headless` 排障、搬迁续跑与回滚指南

## 1. 环境与 FFmpeg 常见问题

- **Homebrew 默认 `ffmpeg` 缺 `libass` 或 dylib 报错（如 `libx265.216.dylib` 缺失）**：
  - 安装 `brew install ffmpeg-full`，运行命令前设置 `PATH="/opt/homebrew/opt/ffmpeg-full/bin:$PATH"`，或通过 `bootstrap.py check --ffmpeg-bin /opt/homebrew/opt/ffmpeg-full/bin` 自动校验。
- **`PACKAGE.json` 完整性校验失败（`Skill package integrity mismatch`）**：
  - 生产环境严禁跳过或私改脚本；请重新安装官方发行包。开发者在源码仓修改后运行 `<python> scripts/setup_env.py update-manifest` 刷新哈希。
- **离线/受限网络部署 ONNX 模型**：
  - 从已就绪机器拷贝 `~/.local/share/long-video-headless/models/`（含 `omni-ctc` 与 `campplus-zh-en`），运行 `bootstrap.py init --venv <venv> --models-dir <离线目录>` 经 SHA256 校验后自动落地。
- **exFAT / 外接移动硬盘兼容性**：
  - 代码已内置 `safe_replace`（跨卷 `EXDEV` 安全回退）、`safe_link_or_copy`（无硬链接回退）与 `iter_json_files`（自动忽略 macOS `._*` 与 `.DS_Store`）。

## 2. 音频听辨通道红线

- 多模态听辨仅允许：① 宿主原生音频 `read_file`（Antigravity）；② T3 Code 跨模型委托给 Antigravity；③ 正式配置 REST API。
- 纯文本无音频能力且未配 API Key 时必须立即停机提示切换宿主，严禁使用网页上传、未验证本地模型或绕开流水线自造脚本。

## 3. 课程目录跨机/换盘搬迁续跑

1. **历史课程搬迁前**（原源视频仍可读）：运行 `course_relocate.py export-portable --course-dir <旧课程目录>` 写入 `portable-manifest.json`（绑定全文件 `source_video_sha256`）。新建课程已自动在 `*.course.json` 顶层登记 `source_video_sha256`。
2. **搬迁到新盘/新电脑后**：运行 `course_relocate.py rebind --course-dir <新课程目录> --source-video <新原片> [--source-srt <新字幕>]`。工具先校验源视频全文件 SHA256，再按 9 步拓扑 DAG 暂存、校验并经 `.relocate-journal.json` 原子提交，保留全部既有审核证据。
3. **搬迁中断恢复**：若 `rebind` 中途异常退出，工作目录会保留 `.relocate-journal.json` 与 `.relocate-backup/`（`course_runner.py` 会自动拦截续跑以防混合状态）。直接运行 `course_relocate.py recover --course-dir <新课程目录>` 即可幂等完成剩余提交并清理日志。

## 4. `stage3-recut` 返修中断恢复

- `subscription_runner.py plan --stage stage3-recut --round N` 使用内核级自动释放文件锁与移动前 WAL（`evidence/subscription-plan/stage3-recut-rNN.json`）。
- 进程被强杀或断电中断后，直接重跑同一 `plan` 命令即可自动续完未完成归档并恢复同一计划，不会丢失残译标记或重复破坏性移动。

## 5. 人工返修与旧版回溯

- 人工验收反馈按原片/输出帧定点修订后，使用同一 `course_runner.py --resume` 续跑即可。
- 历史 v1 单页卡编译器（`review_compiler.py` 等）与旧 Resolve GUI 文档已完整归档于仓库根 `legacy/v1-adapter/` 与 `legacy/upstream-rc19-references/`，仅作只读历史追溯。


## 7. 分类冲突、缺证据与重分类

- `ambiguous_mixed`：文件名同时含演讲与问答，按探针时码核对后明确大类，禁止问答抢先。无演讲/问答标注默认课程；「开示」本身不是演讲词。
- `interpretation_evidence_missing`：没有本地 ASR 或有效音频不足为 `unknown`，不能把单语/零识别结果当无口译。复听已有抽样，填写非空 `speakers` 与一致的 `has_interpretation`，不新增全片扫描。
- `course_with_interpretation`：默认课程候选检测到双语交传/大量空档；查看 `conflicts.source_windows`、`subtitle_gaps`，只核对该片。
- `content_route ... mismatch` / `Classification override conflicts`：类别、子类、口译、正式内容或来源摘要不一致。不要通过改 CLI 参数覆盖清单。重分类需先保留旧锁与观察，依据带原片时码的新观察调用 `content_contract.build_content_route()`，核对来源哈希，再原子写入 `video_category`、`video_subprofile`、`interpretation`、`content_route`。
- 新 `policy_digest` 使 Stage 2/3/4 语义观察及下游编译重算；`scan.json` / `scenes.json`、源媒体指纹、与分类无关的声学缓存保持可复用。`Stale semantic observation` 应重跑对应订阅/API plan/record/verify，不复制旧观察或改摘要冒充。
- 无口译路线报 `forbids stage3/repeat_interpretation`：检查误标译员 turn，重新观察并编译；不能绕过三号口译范围门禁。有口译路线缺本版残译回执时，即使未传 `--require-residual` 也会停止交付。
- 历史无分类报告显示「通用/未定类」，01 V1 为「V1 保留正片」；显式问答及手动 `build_qa_hierarchy=True` 保留问答分节能力。精剪只消费 handoff 锁，`speech` 对应精剪 `lecture`，不按名称再猜。

## 8. 标准 NTSC CFR 与帧率门禁

- 支持整数恒定帧率及标准 NTSC 恒定帧率（23.976 / 29.97 / 47.952 / 59.94）；内部精确值为 `24000/1001`、`30000/1001`、`48000/1001`、`60000/1001`。仍严格拒绝变帧率 VFR：平均/标称帧率不符、非整数 PTS 步长或逐帧回读不连续均不能交付；`29.5`、`30000/1003` 等非标分数帧率也不支持。
- 探针保留旧 `integer_cfr_ok` 字段，NTSC 为 false；以新 `supported_cfr_ok: true` 判断支持能力。不要为此转码或改写原片。
- NTSC 补黑母片与 Stage A 使用私有 FFV1 MOV；MKV 毫秒时间基会舍入帧时间戳。`-r 60000/1001 -video_track_timescale 60000` 保持 `time_base=1/60000`、`pts_stride=1001`，其他三种同理。黑场用 `-c:v copy` 复用，拼接逐包核对 PTS；整数帧率沿用原有 MKV。FFV1 MOV 的 `-strict -2` 只用于内部无损文件，最终交付仍为既定 H.265 Main + AAC。
- Resolve 设置使用 `59.94` / `29.97` / `47.952` / `23.976`；JSON 不得用这些近似小数替换精确帧率。SDK 回读先还原精确有理数再验收。当前 NTSC SDK 路由通过 mock 验证，真实 Resolve 审片仍需现场核验。
- 精剪 NTSC 帧端点落在两个音频样本之间时，采用与媒体引擎一致的 `round(frame * sample_rate / fps)`，再逐样本重放比对。整数帧率原有整除门禁、派生音频源帧对应和防篡改检查继续生效。

## 编辑变化与 Resolve 启动阻塞

- Stage 2 重新编译产生不同的 `edit.json` 时，旧锚点、Stage 4/6 证据和交付回执会自动归档到运行目录 `history/edit-*`，源片和 Stage 2 观察保留。继续 `course_runner.py --resume`，按新请求重做下游观察，不复制旧 `reviews/anchors.json`。
- Resolve `LoadProject/CreateProject` 没有返回有效工程时立即失败。先查看“软件更新”等模态弹窗，关闭后重跑同一导入命令；无弹窗时检查项目库可写性和脚本权限。SDK 无法确认弹窗状态，不将空返回断言为检测到了弹窗，也不自动等待或操作弹窗。
