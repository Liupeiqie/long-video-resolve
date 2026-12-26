# RC19 精剪 Headless 运行监测与 Benchmark

复用 feature/long-video-headless-observability 的事件、批次、Hooks、报告与 Benchmark 统计口径。每语种独立记录。没有实际 Hook 数据时 Token 和模型时间显示未知。监测不会改变剪辑、验收或授权规则。

## 每次执行

在运行目录下查阅：

- observability/performance.html：节点耗时、缓存、排队、Agent 判断与返工、模型与工具、人工等待和质量回执。
- observability/performance.json：同一份结构化数据。
- observability/trace.jsonl：统一事件时间线。
- observability/requests/、batches/、events/、waits/：原始独立事件与回执。
- state.json：业务节点状态、调用次数、缓存检查和校验结果、采用产物与当前请求。

节点累计耗时包含计算与校验开销。Runner 另记录调用总时段、取锁后活跃时段和排队耗时。Runner 活跃、Agent 工作和并行验帧分别按实际时段取并集。人工等待从进入停点到恢复单列。上游 HeyGen 等待可以显式登记。缺失的计时显示未知。语种模型以适配器哈希和实际声学验证为准。

## 运行时长与 Token

- `program_seconds_to_pre_render` 是从开始处理到当前时间线第一次到达渲染前的实际程序运行时长。`program_seconds` 另包含之后的实际处理。统计取 Runner 执行和已登记处理命令的时间并集，排除调用间停顿、显式等待、派发及资源排队。可选达芬奇导入有单独记录。
- `elapsed_seconds_to_pre_render` 从已记录的任务开始算到渲染前，包含排队、续跑间隔和取证等待。达芬奇导入时间单列。
- `runtime_signature_seconds`、`cache_miss_reasons` 和 `resource_wait_seconds` 用于定位签名、重复执行和资源争用。全包签名保留在观测记录，检查点按实际影响范围判定。可用 `--full-package-cache-key` 恢复全包判定。
- `token_usage` 汇报输入、输出和来源能提供的缓存输入等分类，以及已实测合计。缓存输入属于输入总数，推理 Token 通常已包含在输出内，均不再另加。
- 平台提供 Hook usage 时自动按本任务领取的批次汇总。账单级统计需有只运行这一个视频任务的 `codex exec --json` 日志，用 `python scripts/observability.py import-codex-jsonl --run "<run>" --whole-run --file "<task.jsonl>"` 登记。整体日志作为统计来源，已从 Hook 收到的相同任务用量不再加一次。当前工作模式若未暴露 usage，报告保留未知，不将无数据写成 0。

## 交接预检与开始计时

底板及回片交接就绪后，可先用 `--stop-after check` 验帧，实际精剪沿用同一运行目录和缓存。首次精确解码，后续按媒体 SHA-256、探测参数、回执规则及 ffprobe 版本复用。回执损坏或规则变化时重新解码。每次仍核对当前交接的回片帧数、帧率与备用素材范围。默认缓存置于各语种共同上级 `.media-probe-cache`，也可用 `--probe-cache` 指定共享目录。报告记录每段回片的实际帧数、帧率、缓存命中及等锁时间。使用 `--probe-workers 1` 或 `2` 对比冷缓存串行和双路并行时采用不同的空缓存目录。

收到素材时，先为该语种的运行目录登记时间。将同一目录传给预检、外部脚本和后续续跑。启动声学对齐前确认底板和字幕种子版本，用 `--input` 登记实际输入文件。

```powershell
python scripts/observability.py intake --run "<run>"
python scripts/observability.py timed-command --run "<run>" --kind ctc --segment 2 --input "<base.mov>" --input "<seed.srt>" -- python "<ctc-script.py>" "<args>"
python scripts/fine_headless.py --handoff "<handoff.json>" --run "<run>" --stop-after captions
```

独立识别、重定时、提前扫镜头、证据准备和阶段交接可分别用 `--kind asr`、`retime`、`scene-scan`、`evidence`、`transition` 计时。使用 `runner_gaps` 检查每段续跑间隔的已归因与未归因时间。总归因按 Runner、外部命令、Agent 和已结束等待的时间区间取并集。镜头回执表单独列本次回读耗时和旧扫描耗时。静音节点分别列候选生成、时间线修改和结果校验。

## Agent 批次

Runner 返回 needs-agent / needs-evidence 时读取 pending.observability 的 request_id 和 items_path。基于对应上一步时间线和实际局部证据，登记开始、提交真实审查、登记结束，然后续跑 Runner。

```powershell
python scripts/observability.py agent-begin --run "<run>" --request <request_id>
python scripts/observability.py agent-end --run "<run>" --batch <batch_id> --status submitted
python scripts/observability.py report --run "<run>"
```

一批可以处理多个任务。用多个 `--item` 指定各批负责的引用。证据不充分时登记 `blocked`，中止批次时登记 `abandoned`。报告用实际时间戳显示发出至领取、已完成批次的并集，以及全部引用提交至 Runner 恢复的时段。阶段未留时间戳或仅提交部分证据时，相应时段显示未知。运行器同时记录重复请求、审查文件变化和重新校验结果。达芬奇导入与回读单列为 `resolve-review`。

## Codex Hooks

项目级可选配置：

```powershell
python scripts/observability.py install-hooks --project "<本机 Codex 项目目录>"
```

重新打开本地会话后，通过 /hooks 检查并信任新增定义。现有项目配置合并保留。仅真实配对的 PreModelRequest/PostModelRequest、PreToolUse/PostToolUse 等记录归属于实际已登记批次。日志不保存 Prompt、完整聊天、工具原始参数或输出。未测试和未捕获的模型请求不估算。已有真实 codex exec --json 文件可以使用 import-codex-jsonl 显式导入单一批次的真实 usage。

## 固定 Benchmark

选择有代表性的实际回片：数字静音加低电平、共用补黑双锚点中插、长双语字幕与飞标、完整课程多语种。使用独立运行目录进行冷/热缓存对比。

```powershell
python scripts/fine_benchmark.py register --suite "<suite.json>" --case "course-language" --handoff "<handoff.json>" --scenario "silence-inserts"
python scripts/fine_benchmark.py capture --suite "<suite.json>" --case "course-language" --run "<run>" --label "rc17-headless-1" --cache cold --model "<实际模型>" --machine "<实际机器>" --output "<capture.json>"
python scripts/fine_benchmark.py compare --baseline "<previous.json>" --candidate "<candidate.json>" --output "<compare.json>"
```

登记锁定全部回片、审定字幕、交接、中插和备用素材的 SHA256。可选 --reference 绑定人工审定删剪参考，格式为 handoff_id、human_verified:true、coordinate_system:"assembled-return-frames"、deleted:[[a,b],...]。坐标是各真实回片按段序拼接、未做静音合拢时的正片帧。参考必须独立核准，右端不含。误删和漏删按源帧相交计算。没有独立参考则质量未知。插入准确性、音画连续性、字幕正文时序与标题视觉需额外全片审核。

测验帧缓存时，用同一份交接、同一个空缓存和两个全新的运行目录各执行一次 `--stop-after check`。先标记 `cold`，再标记 `warm`。比较工具核对实际解码次数、命中数、媒体帧数、帧率、机器和并发配置。该比较只覆盖交接预检。验证整条流程的耗时与质量时，另比对完成状态、剪点、字幕时码、飞标检查和渲染前停点。

## 并行

批量配置 JSON 为 {"runs":[{"handoff":"<handoff.json>","run":"<可选独立目录>","config":"<语种配置>","scene_workers":2,"stop_after":"pre-render"}]}。每个语种可以单独指定 profile / adapter_registry / sentence_review / reviews。

```powershell
python scripts/fine_batch.py --manifest "<runs.json>" --jobs 2 --ctc-slots 1 --report "<batch-report.json>"
```

将 `--report` 写到各语种运行目录之外。首次运行使用新的报告路径。后续可以用同一份 `--manifest` 更新自己的报告，每个路径同时由一个批次写入。要保留旧版或其他批次的报告，使用新的报告文件名。

批次报告按本轮派发记录各语种状态和日志路径。出现执行失败时，其他语种仍完成汇总，批命令退出码为 1。正常补证和人工审核保留各自的等待状态。

报告汇总实际队列等待、调用区间并集、总体耗时以及各语种状态。单语和批量默认使用当前用户的同一资源目录。CTC 与飞标字幕栅格校验分别用跨进程资源锁限制并发，默认各一个槽位。队列等待写入对应节点，超过一小时报告具体槽位类别及目录。多个批次也可显式采用相同的 `--resource-root` 与并发限制。一个语种暂停不会阻塞其他已具备输入的语种。批量沿用原 Agent 判断和人工授权。
