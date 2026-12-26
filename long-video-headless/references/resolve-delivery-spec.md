# 写进达芬奇（粗剪 + 合并字幕）统一交付规范（定版 v1）

> 本规范为无头粗剪 + 11 语种零黑屏合并字幕写入 DaVinci Resolve 的唯一标准格式，供团队审片、交接与自动化导入（`headless_timeline.py`）共同遵循。

---

## 一、标准四轴结构（一个达芬奇工程固定包含 4 条标准时间线）

| 序号 | 时间线命名模板 | 来源文件 | 轨道与内容 | 用途 |
|---|---|---|---|---|
| 1 | `【场景编辑检测·<内容>】<课程简称>` | `01.otio` + 原中文字幕 | **分轨对照**：`V1` 保留正片（堪布与提问）+ `V2` 观众轨（被删口译期观众，青色）+ `V3` 翻译轨（被删口译与包装，棕色）+ `A1` 保留原声（`A2/A3` 静音）+ `S1` 原中文字幕 | **场景检测切镜 + 翻译轨/观众轨一目了然对照**（全片零删除，可直接核对所有删口与观众补镜） |
| 2 | `【粗剪·<内容>】<课程简称>` | `02.otio` + `edited.srt` | V1 实剪原速画面 + A1 原声 + S1 粗剪中文字幕 + 四色锚点 | **粗剪定稿基准轴**（100% 原速、0 黑屏，锁定不改） |
| 3 | `【观众及中插·<内容>】<课程简称>` | `03.otio` | **V1 独立中插 + V2 口译期观众素材 + V3 念咒保护（含无字幕念咒）** + A1 同期原声 + 编号标记 | **精剪补镜、中插与无字幕念咒原声恢复轴**（按原片顺序紧凑衔接，供精剪直接取用） |
| 4 | `【合并字幕·<内容>】<课程简称>` | 二号轴副本 + 11 语种零黑屏合并 SRT | 干净单轨 `V1/A1` 与二号轴**逐帧等长**（0 黑屏、0 降速、无 `V2`）+ **ST1–ST12 实体字幕轨** + 提速字幕块直接着色 | **11 语种合并字幕与提速人工审校轴**（默认打开停在 `00:00:00:00`） |

> **关于被删掉的口译（翻译）**：二号轴保持干净 V1/A1，不另挂禁用口译轨（防止误导出把口译声音带出去）。完整原片及全部被删口译永远留在 **一号轴 `01`** 对照；被删口译期间拍到观众的镜头自动收进 **三号轴 `03` 的 V2** 当补镜素材；精确删区源帧记录在 `edit.json`。

媒体池固定目录结构：
- `Master / 粗剪素材`：原片音视频及原始字幕
- `Master / 合并字幕 / 11语种定稿`：11 语种双语合并 SRT + 中文合并源稿 SRT
- `Master / 独立中插与观众`（仅当已导出独立 MOV 时创建）：`中插素材/`、`观众素材/`

---

## 二、合并字幕审校轴 12 条实体字幕轨固定顺序（ST1 中文主基准，全体外语 100% 同块同起点）

全部翻译字幕必须以**实体字幕轨**挂载在 `【合并字幕·<内容>】<课程简称>` 上（不得只丢在素材箱不挂轴）。**先以中文合并出主块放 `ST1`，`ST2–ST12` 全部外语轨严格跟随 `ST1` 的分组与每块起始帧**（12 条轨道块数完全一致、左侧起点帧逐块齐平）：

| 轨道 | 固定名称 | 内容格式 |
|---|---|---|
| **ST1** | **`中文合并源稿 (zh)`（默认点亮主基准轨）** | 纯中文合并 SRT（全语种分组与起点帧基准） |
| ST2 | `蒙古语 (mn)` | 双语合并 SRT（上目标语、下中文） |
| ST3 | `法语 (fr)` | 双语合并 SRT |
| ST4 | `意大利语 (it)` | 双语合并 SRT |
| ST5 | `德语 (de)` | 双语合并 SRT |
| ST6 | `乌克兰语 (uk)` | 双语合并 SRT |
| ST7 | `希伯来语 (he)` | 双语合并 SRT |
| ST8 | `土耳其语 (tr)` | 双语合并 SRT |
| ST9 | `印尼语 (id)` | 双语合并 SRT |
| ST10 | `马尔加什语 (mg)` | 双语合并 SRT |
| ST11 | `缅甸语 (my)` | 双语合并 SRT |
| ST12 | `泰米尔语 (ta)` | 双语合并 SRT |

默认点亮 **`ST1 中文合并源稿`**，审看任意语种直接点亮对应 `ST2–ST12` 轨即可；所有轨道的提速色块在时间线上直接可见。磁盘交付包同步附同组时码的「纯目标语 SRT + 纯中文 SRT + 双语校对 XLSX」。

---

## 三、零黑屏三级提速与达芬奇视觉颜色体系

### 1. 三级提速铁律（译文 100% 原样不动、0 黑屏、0 视频降速）
1. **第 1 级（缩空隙，`1.00x`）**：同一合法硬边界区间内，优先压缩非保护字幕间空隙，不跨锚点、不跨说话人、不碰笑声/掌声/开口前空档。
2. **第 2 级（适度提速，`1.00x < 倍率 ≤ 1.25x`）**：适度提高有效字符/分钟，写入报告、XLSX `Notes` 列与 `handoff.json`。
3. **第 3 级（强行塞回原窗，`倍率 > 1.25x`）**：强行按所需有效字符/分钟塞回原时窗，标注 `needs_fine_edit_review: true`，写入报告、XLSX `Notes` 列与 `handoff.json`，留待 HeyGen 回片后精剪定点处理。

### 2. 达芬奇颜色体系（精简 3 色核心标尺锚点 + 提速字幕块直接着色，0 提速 Marker、0 `V2` 色块轨）

> 重要原则：
> 1. **提速/强行塞回一律不写进 Marker，也不另建 `V2` 透明视频色块轨**：保持 `【合并字幕】` 为干净单轨 `V1 + A1`，直接对对应语种 ST 轨上的提速字幕块调用 `SubtitleItem.SetClipColor('Apricot' | 'Chocolate')` 着色。注：达芬奇 Python API 的 `SubtitleItem.GetClipColor()` 存在返回空串的已知接口 Bug，自动化校验须从导出 `.drp` 的 `project.xml` `<Sm2TiItemLockableBlob>`（`...802810` = `Apricot`，`...802814` = `Chocolate`）与 `SeqContainer/*.xml` `<Sm2TiGenerator DbId>` 一一回读核验。
> 2. **时间线标尺 Marker 保持极简**：仅保留人工审片真正需要的 3 类核心锚点（蓝=说话人切换、青=真实笑声/掌声保护区、紫=画面演示/PPT）。**不再打「开口前空档」与「堪布开口/恢复讲话」微锚点**（开口对嘴由 HeyGen 自动处理，且取消这些微锚点后可避免把一整段自然讲解切碎，从而大幅减少人工审校负担与不必要的提速）。

| 类别 | 载体 | 达芬奇颜色 | 含义 |
|---|---|---|---|
| 核心锚点 | 时间线标尺标记（极简，仅 3 类） | `Blue`（蓝） | 说话人切换锚点（问答场景为问答切换，演讲/课程场景为讲者与现场互动切换）（若字幕显式声明如“我用藏语来回答”则同步注明/打标） |
| 核心锚点 | 时间线标尺标记 | `Cyan`（青） | 不配音原声保护区：真实笑声/掌声、**中文夹藏文念诵/引经**、**念咒（含整段藏语中无中文字幕的念咒段）**，字幕严禁跨过 |
| 核心锚点 | 时间线标尺标记 | `Purple`（紫） | 画面展示/PPT/手势参考 |
| **提速审校（轻）** | **字幕块本身直接着色（`SetClipColor`，0 Marker，无 `V2`）** | **`Apricot`（浅杏橙字幕块）** | **适度提速块（`≤ 1.25x`）** |
| **提速审校（重）** | **字幕块本身直接着色（`SetClipColor`，0 Marker，无 `V2`）** | **`Chocolate`（深棕红字幕块）** | **强行塞回原窗·精剪必查块（`> 1.25x`）**，更深更醒目，明细见报告与 `handoff.json` |

---

## 四、交接单（`handoff.json`）与审片交付清单

1. **`merge.json` / `segments.json` / `handoff.json`**：顶层及逐段记录 `timing_policy`、`rate_adjustment_summary`、`rate_adjustments`、`fine_edit_rate_review_items`、`fine_edit_rate_review_count`（与 `long-video-fine-edit-headless` 100% 兼容）。
2. **双语校对 XLSX（8 列标准表）**：`Notes` 列自动写入 `【适度提速 ...】` / `【强行塞回·精剪必查 ...】`。
3. **HTML 验收报告**：完整列出 11 语种的适度提速 + 强行塞回逐条明细、达芬奇色条对应及本地文件链接。
4. **交付同事的达芬奇工程文件（`.drp`）**：必须为干净的 4 轴工程（无历史废轴/补黑过渡轴），导出后逐轴回读帧数、轨数、在线状态、字幕条数与字幕块着色。

---

## 五、正式一键自动化命令（无需手写临时脚本）

> **强制前置与导入后提示步骤（不可跳过）**：执行下方第 1 步 `chinese-master` 之前，必须先向用户汇报粗剪结果并完整列出本片合并字幕所需的全部 6 类卡点清单（说话人切换、不配音原声保护区、玩笑/正式切换、单句互动、实物/PPT 展示、中插边界）及疑似漏标排查项，待用户确认后再正式合并；若某语种重译，须先跑通 `delivery_plan.py verify-retranslation` 并重跑 `merge`，再导入 `04` 轴并在导入后立即提示人工看一眼确认。

```sh
# 1. 先按中文均衡合并 120s 主块，产出 chinese-master-groups.json 与 ST1_中文合并源稿.srt
<python> scripts/delivery_plan.py chinese-master --course <course.json> --run <rough-cut> [--review <zh_review.json>]

# 2. 各目标语种严格跟随同一套中文主块与起点帧（零黑屏三级提速，0 黑屏/0 降速/0 改字）
<python> scripts/delivery_plan.py merge --course <course.json> --run <rough-cut> --team <team.json> --review <review.json> --master-groups <rough-cut>/chinese-master-groups.json --timing-mode no-black-escalate --moderate-max-ratio 1.25

# 3. 一键导入 01（默认三轨分色对照，加 --single-track-01 可切单轨）+ 02 粗剪 + 03 观众中插至达芬奇
<python> scripts/headless_timeline.py import-resolve --run <rough-cut> --project "<工程名>" --overwrite-timeline

# 4. 一键构建 04 合并字幕轴（ST1=中文、ST2+=外语全对齐、直接字幕块着色、无 V2、0 提速 Marker）并导出/校验 .drp
<python> scripts/headless_timeline.py import-merged-subtitles --run <rough-cut> --manifest <merged-manifest.json> --project "<工程名>" --export-drp <输出.drp>

# 5. 独立校验任意 .drp 的字幕块直接着色（project.xml Sm2TiItemLockableBlob 回读）
<python> scripts/headless_timeline.py verify-drp --drp <输出.drp> --expected-blocks 144 --expected-apricot 13 --expected-chocolate 0
```
