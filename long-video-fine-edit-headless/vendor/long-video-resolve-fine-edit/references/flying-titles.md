# 飞标铺设与核验 · 当前集中约束版

**类别入口：** 先读[视频分类与33标准](content-categories.md)。下文三角色与5／1／2是演讲基础结构；目标语问答按场地名／“现场互动”审定译文和日期映射，中文问答按地点／“现场互动”和日期映射，两行按实际字形两端对齐，Headless 问答场地名过短时可用审定长名，目标语卡和中文卡首行在字距系数 2.0、自然宽度 1.65 倍以内尽量对齐，仍短时保持左对齐，允许右缘留差并正常交接，课程使用5／1且不要求主题场地日期。所有生产计划和检查按当前`content_category`及策略哈希绑定，不能拿演讲回执放行课程。fit命令需`--category lecture|qa|course`或文字JSON声明。

执行时先读[当前语言包](title-language-packs.md)，按回片语种精确匹配。三类仍为target_course、speaker、chinese_course，按5分钟、1分钟、2分钟循环，字幕边界选切规则保留，载体铺V4；不覆盖V4已有内容。正文显示另用独立V5或更高轨，见[正文模板](subtitle-styles.md)。

## 左中飞标择要与矩形布局

当前左侧使用[紧凑对齐版](left-title-layout.md)，保留本语种字体和采用字号，以有界字距、合理换行及位置对齐上下文字块。地点与日期同字号、同基线，保留可见间隔，日期按本课实际总宽定位。课程主题必须一行，地点日期第二行；讲者完整目标语一行＋中文一行。更换课程只换已审定文字，不在适配中翻译、改名、删词、缩字号或拉伸字形。

右下角固定声明及默认讲者卡已按对应语种在原生达芬奇 21.2 预渲染为随包 `1920×1080 RGBA` 透明 PNG（`assets/flying-titles/<locale>/overlays/*.png` + `assets/flying-titles/static-overlays-index.json`），跨 Mac 电脑呈现完全一致的像素结果：
- **课程类（`course`）＋默认讲者**：5 分钟角标片（`course-corner-only.png`）与 1 分钟讲者片（`course-speaker-chinese-badge.png`）全程直铺静态透明 PNG（`GetFusionCompCount() == 0`），`fit` 与 `apply` 零 Fusion 重绘、零系统/外语字体重绘依赖。
- **演讲 / 问答（`lecture` / `qa`）＋默认讲者**：1 分钟 `speaker` 段直铺静态 PNG（`speaker-target-badge.png`）；`target_course` / `chinese_course` 段分别以 `corner-target.png` / `corner-chinese.png` 为 V4 载体，Fusion 仅创建 `MediaIn1` ＋ 左侧 `Text1..3` ＋ `BarMask` ＋ `OverlayMerge`（不再包含右下角 `Text4..6` 节点），只重绘左侧主题/地点/日期与白条。
- **非默认讲者或非 1920×1080 画幅**：脚本自动回退到全量可编辑 Fusion 渲染路径（不跳过 `speaker`）；所有角标声明与文案仍由脚本与模板哈希锁定，不能从译表随机 AI 说明列替换。

> **严禁绕过脚本**：如果 `fine_title_layout.py` 或 `fine_flying_titles.py` 因字体、宽度或文件校报错拦截，**禁止 Agent 自行新建 Text+、手工拼装节点或退回基本字幕轨替代飞标**。须按报错排查或安装匹配的授权字体并重启达芬奇。

## 新的本机命令

[语言包入口](title-language-packs.md)列出list/check/style、逐课fit、capture/plan/apply。沿用现有fine_title_source.py从已审定的 Excel 行提取 topic/venue/date/target_name/chinese_name，提供来源与同课文字依据。计划绑定当前工程/过程轴/源字幕边界、当前pack和模板哈希；写入前备份，按已有本次授权执行，断点续跑核对已登记片段，不重铺。

## 固定右下角角标

当前参数见每个pack的corner_badges及其JSON/.setting，证据读取pack.corner_badge_evidence；左中独立读取pack.evidence。取当前文件而非旧v5、旧DRP或历史字号常数；历史文件保留用于追溯。角标实际字形各行左右缘配齐，长行留出行间距，整体位于右下安全区。来源文本不变，不能把“翻译与口型由AI生成、内容及场景为真实”改成逼真的画面。

## 验收

校验文字/字体/字号/原生输出接线、白条、长行、与本课最终字幕同屏及保存重开。当前fit按集中合同核验左中恰两行、整体右缘≤640px、两行字形左右缘差≤1px；不能把残差当作通过。包级样例通过不替代每课核验。模板测试只复用「精剪模板测试（归档）」里的独立工程，正式工程不新增测试轴。音频、红蓝绿、现场恢复及最终字幕时序规则均保持原有规范。
