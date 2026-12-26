# RC19 headless 审阅遗留修补验收（2026-12-10）

维护分支：`headless-rc19-fast`。起点：`ef6f70beff2dc61166b830387227e06eb3208d6d`。本轮 revision：`20261210-rc19-review-fade-s1-continuity`。

全部改动位于 `long-video-headless/`。本轮未连接真实 Resolve；Resolve 行为通过离线 mock 验证，媒体测试仅使用测试夹具。本机全局 Skill、其他分支、远端及已有 `review/` 目录未改。

## 缺口与闭环证据

| 缺口 | 实现与验收证据 |
| --- | --- |
| P0 片头方案 B | 保留删至首个稳定亮帧的 RC18 例外；越过首音或第一条字幕时记录首音帧、截音帧数、相交字幕、明确截音确认和人工复核状态；未确认时 `boundary_verified=false`，将视觉测量验证与人工决定分开。裁决结果在 `approved-boundaries.json/human_review_alerts` 留结构化提醒。编译允许生成审阅切口，并将完整审计字段写入 `source_fade_ref`。报告 `priority_1_opening_fade_alerts` 与一号必看红框显示 02 切口时码及被截源帧。M3 测试通过真实证据写入器回读证明字段透传，并覆盖明确允许截音与仅越过字幕起点；原 `test_redteam_audit_fixes.test_20` 和 `test_source_fade_onset` 保持通过。 |
| P0/P1 01 原字幕 | 与 02 一样使用现有解析器的字节接口 `parse(path.read_bytes()).cues`，兼容 UTF-8 BOM；不再传 Path 或吞掉异常。统一课程清单定位，支持 `<course>/<content>.course.json`，校验课程/状态中的 `srt_sha256`，已声明但缺失的原字幕直接报错。检查导入、追加、重定位及 finally 恢复当前轴回执，逐条回读起止帧、条数和轴长。测试覆盖错条数、中间条起点/终点偏移、导入/追加/移动失败、解析失败及恢复失败。 |
| P1 连续性与导出护栏 | 空必需轨明确失败；累计最大结束帧避免嵌套片段假空洞；02/04 与巡检覆盖全部定义音轨，含 A2；帧率解析支持 NTSC 别名及 DF/NDF，未知值不能通过。01/03 按各自多轨合成并集检查画面、音频、在线属性、轴长和帧率。可信源媒体越界超过 2 帧直接拒绝，02 兼容导出及 01 多轨构建共享同一门禁。 |
| P1 导入清理与 04 复用顺序 | 同名覆盖先导入唯一临时候选，全部验收通过才替换旧轴；新轴轴长、空 V1、离线属性和后续失败均进入删除清理，并检查 DeleteTimelines 回执。04 在清视频轨、标记或字幕之前先做帧率/连续性门禁，新建 04 失败会删除。离线测试证明旧轴保留、候选被清理、清理失败可见，以及通过后才替换旧轴。 |
| P1 视频分类 | 编译优先使用当前课程清单，报告/导入/独立导出共享清单定位；演讲/课程关闭问答分节，即使外部传 True；剥离残留问答黄色节标，同步重写蓝标名与说明前缀，完整保留原始取证正文。01 V1 按演讲/课程/问答命名。独立 export-resolve 测试实际写出并回读 OTIO，验证分类与标记清理。 |
| P2 紫标示范手势 | 结构化来源优先，否定展示先排除；六个指定示范/模拟/对象手势全部保留，四个指定普通手势/未展示道具用例全部过滤；正文中出现普通抬手/合十/食指词不会压掉真实示范。 |
| P2 保留暗场提醒 | 接受 retain/keep，合看 summary/picture_summary/reason；排除否定暗场文字，优先使用 luma_head/luma_tail/min_luma 证据；暗场范围减去实际 deleted 区间，只报告保留交集，删光时不输出零时长假告警。 |

巡检文档注明默认 V1/全部音轨范围、绝对半开帧坐标、名义帧率 NDF 显示制式与 --project 加载行为；基于源偏移的 off-by-one 原因标为推测诊断。

## 修改文件

- `BASELINE.json`（仅刷新已批准的 test_course_runner 本地补丁哈希与原因）
- `PACKAGE.json`（revision 与完整文件哈希）
- `references/headless-commands.md`
- `references/resolve-delivery-spec.md`
- `references/review-fixes-20261210.md`
- `scripts/boundary_adjudicator.py`
- `scripts/deterministic_compiler.py`
- `scripts/headless_timeline.py`
- `scripts/review_report.py`
- `scripts/test_course_runner.py`
- `scripts/test_headless_backend.py`
- `scripts/test_melbourne_speech_qa_and_fade_fixes.py`
- `scripts/test_resolve_gap_guards.py`
- `scripts/test_review_report.py`
- `scripts/test_step1_quality_hardening.py`
- `scripts/test_resolve_import_safety.py`

旧 Resolve mock 现显式提供帧率和独立音轨，生产门禁保持严格。两个依赖预检测试在测试内隔离宿主 provider/包状态，生产听音门禁未改。

## 实跑验证

解释器固定为工作区 `.venv-headless/bin/python -B`。粗剪全量在 `long-video-headless/scripts/` 执行：

```text
python -B -m unittest discover -s . -p 'test_*.py'
Ran 835 tests in 108.738s
OK (skipped=4)
0 failures / 0 errors
```

4 项跳过源于此机缺少外部实片回放夹具（3 项）与 Oslo 实片产物（1 项）；未将其当作通过，也未连接课程工程补跑。

- 定向 109 项通过（包含本次修补及原红队/源片渐亮回归）；额外最终原字幕缺失保护 9 项通过。
- `setup_env.py update-manifest`：最终完整哈希清单包含 200 文件。
- `sync_vendor.py --check`：45/45 共享文件一致，精剪 PACKAGE 541 文件校验通过。本轮改动不属于 vendor 跟踪文件，无需 --apply，精剪文件未改。
- `bootstrap.py check --workdir .`：引擎、模型 SHA、FFmpeg 编码器/字幕烟雾测试、工作目录和包完整性通过；整体 `ready=false`，唯一阻塞为当前宿主缺少真实听音后端/多模态 API 配置。本轮没有绕过或修改该生产能力门禁。
- `git diff --check`：通过。

以上证明离线修补与回读门禁，不替代真实 Resolve 原生导入、真实听审或外部实片回放。
