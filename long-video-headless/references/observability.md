# 运行观测与 Benchmark（RC16 Headless 本地测试版）

本模块仅增加记录，不改变剪辑取舍、验收门槛、锚点、时间轴、授权、续跑或人工停点；不需要 Dagu、后台 Codex、额外模型请求或第三方服务。Python 标准库即可。所有运行证据保存在本地。

## 1. 程序节点与 Agent 任务

Runner 延续 `state.json` 和各节点 `.log`，新增 invocation ID、执行池排队、源/代码/依赖哈希、缓存校验、子进程执行及退出码、重试等待、产物校验计时。`scene-timings.json` 仍记录场检专项数据。节点累计耗时不是纯 CPU 耗时；同时执行的节点时间不相加为总时间。报告生成时间和 Hooks 本身也可能有开销，首次验证时留意。

每个 `needs-agent`/`needs-evidence` 请求新增 `observability` 字段，包含 `request_id`、`items_path`、`item_count`。`items_path` 是独立任务引用清单：每个条目带源/输出帧或候选 ID、报告名、坐标类型、已有原因等；同一报告中相同引用 ID 稳定，有显式候选 ID 时还可跨报告识别相同逻辑候选。不同来源的线索可能覆盖相同区间，不能把这些数量直接解释为独立剪辑刀数。

当前前台 Codex 领取请求后，按实际工作划分批次（允许一次处理多个候选，避免每项单独启动模型）：

```powershell
python scripts/observability.py agent-begin --run "<本次 rough-cut 目录>" --request <request_id>
# 实际阅读规则、消费声画证据、判断并写原 reviews/*.json
python scripts/observability.py agent-end --run "<本次 rough-cut 目录>" --batch <batch_id> --status submitted
# 原 Runner 给的 resume_argv 照常执行
```

部分批次用重复的 `--item <item_id>`；证据不足/外部阻塞分别按原流程处理，观测可标 `blocked`、`abandoned`。不能把 `submitted` 当作内容通过。Runner 续跑自动记录审核文件实际哈希是否变化、请求周转及该阶段校验结果；待补证仍以原业务回执为准。`needs-evidence` 的原因和任务引用可用于定位返工；不把所有待核或重试都视为错误。没有批次记录的历史/中断工作不补造精确时间。模型耗时只归因到真实批次，不分摊到每个候选。

第七、第八板块不属于粗剪 Runner 默认 DAG。需要记录其 Agent 判断时，先登记任务，再使用同样的 `agent-begin/end`：

```powershell
python scripts/observability.py task-open --run "<运行目录>" --stage merge_judge --label "目标语字幕分组"
```

`media_engine.py`、`delivery_plan.py`、`aux_media.py`、`heygen_xlsx.py`、`heygen_upload.py`、`heygen_return.py`、`proofread_snapshot.py`、`proofread_revision.py`、`asr_evidence.py`、`speech_evidence.py` 的独立命令记录实际运行耗时与退出状态。优先用显式 `--run`，其次读取该命令的课程或当前已绑定批次；无法确定时不猜测，可以在本地 shell 明确设置 `LV_OBSERVABILITY_RUN` 为当前运行目录。机器子进程和其所属 Agent 批次可能重叠；报告不会把它们相加称为总时间。

真正发生的人工验收/外部平台等待可用 `wait-begin --kind human/platform/external` 与 `wait-end --wait <wait_id>` 记录；不是增加审核点。未结束的等待不冒报耗时。

## 2. Codex Hooks：项目级、显式启用

在实际使用该 Skill 的 Codex 项目运行：

```powershell
python scripts/observability.py install-hooks --project "D:\Projects\long-video-resolve"
```

脚本只合并该项目的 `.codex/hooks.json`，已有配置保留并备份；不写全局 `config.toml` 或全局 Hooks。需要重新打开本地 Codex 会话，在 `/hooks` 中查看并信任这些新定义（不得绕过信任）。Windows 命令引用安装时的 Python 完整路径；移动 Skill 或 Python 后重新安装 Hook 并检查旧定义。Hook 实际版本支持情况需在本机核实。官方文档：https://learn.chatgpt.com/docs/hooks 。

使用 `PreModelRequest`/`PostModelRequest`、`PreToolUse`/`PostToolUse`、`Stop`/`Interrupt`/`SessionEnd`。批次用实际 `CODEX_THREAD_ID`（如可用），或 `agent-begin --session-id` 的真实会话 ID；还可由 `PostToolUse` 观察该命令的唯一随机返回标识关联。只记录已关联且仍在运行的批次。结束/中断后停止归因，下一批次重新登记。默认 registry 位于 `$CODEX_HOME/long-video-headless-observability`（未设置时 `~/.codex/...`），只保存本机路径与 ID；`LV_OBSERVABILITY_REGISTRY` 可指定其他本地目录。日志不保存 Prompt、原始工具参数、原始工具输出或完整聊天历史，不上传。少数报告原因仍可能包含未公开的课程内容，报告应按私有项目文件处理。

模型与工具耗时通过真实 Hook 事件配对估计（包含 hook/工具边界开销，并非服务器内部纯推理耗时）；无法配对就保留未知。Token 仅采用实际 `PostModelRequest.token_usage` 中的数值。观测完整性只针对捕获的请求，不能证明所有模型请求都被平台支持并记录。禁止把缺失当零，禁止估算费用。工具状态仅在真实事件提供时记录。较旧 Codex 可能只支持部分 Hooks 或不提供 token_usage；无需停剪辑流程，报告会显示未知。如果已有单一批次的 `codex exec --json` 文件，可显式 `import-codex-jsonl --run ... --batch ... --file ...` 导入真实 turn usage；不会启动 CLI，不扫描个人聊天目录，不与 Hook 数据重复计数。

## 3. 每次运行的输出

位于 `<rough-cut>/observability/`：

- `performance.html`：可直接用浏览器打开；程序耗时、等待、Agent 请求、批次、补证原因、模型/工具计时、Token、质量门槛。
- `performance.json`：结构化汇总，供后续版本比较。
- `trace.jsonl`：从现有 state.json 与新增独立事件文件导出统一时间线。
- `requests/`、`batches/`、`events/`、`waits/`：原始观测记录。不同并发事件使用独立原子文件，避免 JSONL 多进程写入冲突。

Runner 正常结束、需要 Agent 或失败时均尝试更新报告。观测错误仅告警，不改变剪辑的成功/失败和授权。也可随时重新生成：

```powershell
python scripts/performance_report.py --run "<本次 rough-cut 目录>"
```

`measured_wall_seconds` 从原接单时间到最后一次 Runner 调用完成；`runner_busy_union_seconds` 是 Runner 调用时间区间并集；`agent_batch_union_seconds` 是已经结束的实际批次区间并集。`unattributed_wall_seconds` 是不能由这些完整区间归因的时间，不能称为人等模型的准确时间。后续独立命令和显式等待另有全流程已观测时间。已交付、人工接受和质量基准分别记录；不把自动回执等同于独立人工质量。

## 4. 固定 Benchmark

建议先选同一套真实材料：有口译（早稻田演讲）、无口译、复杂互动、独立中插。以下命令只登记输入并比较实际本地运行，不自动启动 Codex、不复制媒体、不删除缓存。测试数据本身未随技能分发。

从已经处理过的一次运行登记固定测试素材：

```powershell
python scripts/benchmark.py register-run --suite benchmarks/local-suite.json --case waseda-talk --run "<基准运行目录>" --scenario present
```

也可用 `register --source <原片> --srt <原SRT> --scenario <类型>`；程序记录 SHA256，素材或参考改变须新建 case ID。可选 `--reference <人工核准的参考JSON>`，内容格式为 `{"source_sha256":"实际原片哈希","subtitle_sha256":"实际原字幕哈希","human_verified":true,"deleted":[[起始源帧,结束源帧]]}`。只有真正经过人工审核的参考才允许标 `human_verified`；右端不包含。错误剪切的帧数、漏剪的帧数将与该参考比较。其他质量（锚点、字幕正文、音画连续性）仍需独立审核，不能仅凭剪切区间证明。无参考时保留未知，不虚构评分。

用前台 Codex 正常执行 Skill，保持相同素材、硬件、模型、语速/参数、并发条件，并在独立测试目录测试冷/热缓存。不要删现有正式项目或把缓存续跑伪装成冷启动。登记每次实际运行：

```powershell
python scripts/benchmark.py capture --suite benchmarks/local-suite.json --case waseda-talk --run "<本次运行目录>" --label headless-observe-v1 --cache cold --model "实际模型标签" --machine "实际机器标签" --output benchmarks/waseda-v1.json
python scripts/benchmark.py compare --baseline benchmarks/waseda-v1.json --candidate benchmarks/waseda-v2.json --output benchmarks/waseda-compare.json
```

`capture` 会重新核对运行绑定、输入 SHA256、代码签名、实际缓存命中、质量门槛和硬件/环境信息，保留观测到的 Token。冷/热缓存、模型标签和机器标签由测试者如实声明；不能自动证明整个机器条件一致。`compare` 拒绝不匹配的条件作为同口径比较；只有双方均完成机器交付才报告可用的性能对比，独立质量无回归须有人工参考。单次测试不代表长期平均速度，正式版本建议各跑多次。

## 5. 验证与边界

```powershell
python -m unittest discover -s scripts -p test_observability.py -v
python -m unittest discover -s scripts -p "test_*.py" -v
```

本补丁的独立单元测试覆盖请求和批次、缓存/并行统计、Hook 关联与隐私、异常、冻结基准。测试数据为合成记录，不代表真实视频或实际 Token。安装器先校验源码锚点与语法，失败时不覆盖未识别的代码。旧 Runner 的代码指纹可能使原有缓存失效；优先在独立测试课程/运行目录验证，不直接以已有正式工程做冷启动。完整视频回归、真实 Codex Hooks 采集和不同版本 Benchmark 尚需本机实际运行。
