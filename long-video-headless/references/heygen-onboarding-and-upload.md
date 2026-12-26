# HeyGen 初次使用（OAuth 登录）、Track/Speaker 停点与 Excel 单次下载指南

> 面向首次下载本 Skill 的制作同事：无需手敲复杂命令，由 Agent 引导按以下 4 步完成上传与多语种校对。

---

## 一、初次下载使用：两条官方通道与 OAuth 登录

本工作流严格只走 HeyGen 官方通道（不调用未公开内部接口、绝不自动点击“生成/Translate”）：

1. **通道 A：HeyGen OAuth 登录（用于上传视频、建校对项目、查状态、下回片）**
   - 首次使用时，在客户端/终端中点击触发 **HeyGen OAuth 授权登录**；
   - 在弹出的浏览器页面登录团队对应的 HeyGen 账号，**仔细确认选中正确的 Workspace（工作区）** 后点击授权；
   - 授权完成后，向 Agent 确认当前回显的 `account`（账户名）与 `workspace`（工作区名）无误。
   - *说明*：若工作区管理员另行提供了专用 `HEYGEN_API_KEY`，仅可按本机环境变量或 `~/.config/long-video-headless/heygen.key`（`0600` 权限）保存，严禁写入 Git 仓库或聊天明文。
2. **通道 B：已登录的 HeyGen 官方网页（`ego-browser` / 浏览器，用于 Excel 校对页）**
   - 由于 HeyGen 官方 OAuth 接口目前不开放校对页 Excel 读写，**人工选 Track/Speaker、单次下载基准 Excel、导入各语种 Excel 并保存**统一在已登录的官方网页校对页完成。

---

## 二、上传与 Excel 全语种复用 4 步闭环（核心防坑）

以下配置适用于网页、API、新登记及后续加语种，代码唯一来源为 `heygen_upload.py::REQUIRED_HEYGEN_PROOFREAD_SETTINGS`：

| 网页中文 / 英文选项 | 固定值与 API / 合同字段 |
| --- | --- |
| 翻译引擎 / Translation Engine | **Precision**，严禁 Speed；`mode: "precision"` |
| 动态时长 / Dynamic Duration / Video Stretching | **关闭**；`enable_video_stretching: false` |
| 语音优化 / Speech Enhancement | **关闭**；`enable_speech_enhancement: false` |
| 保留原音乐 / 背景声 / Keep Background Sound / Music Track | **关闭**；`disable_music_track: true` / `keep_background_sound: false` |
| 保留原始质量与格式 / Keep Same Quality & Format | **开启**；`keep_the_same_format: true` |
| 校对后再翻译 / Proofread before translate | **选择**；`proofread_before_translate: true`，来源逐字稿为同段合并纯中文 SRT |
| 生成 / Generate / Translate | **永不自动点击**；`generation_allowed: false`，最终由人工亲自点击 |

API 用 `/v3/video-translations/proofreads` 路由落实「校对后再翻译」，仅发送其正式字段；`keep_background_sound` 是 `disable_music_track` 的反义合同字段，`proofread_before_translate` 与 `generation_allowed` 为本地合同门禁。初次 `intent.json`、后续语种包及新登记账本均带顶层字段与 `proofread_settings`。新建/登记/网页提交缺项即拦截；旧账本可只读续跑核对，任何显式违规仍报错，不能猜填已验证或重复上传。

语种映射：`mn` 蒙古语/蒙语必须选 **Mongolian (Mongolia)**；`uk` 乌克兰语 → Ukrainian、`it` 意大利语 → Italian、`mg` 马达加斯加语 → Malagasy、`he` 希伯来语 → Hebrew、`fr` 法语 → French、`my` 缅甸语 → Burmese、`tr` 土耳其语 → Turkish、`de` 德语 → German、`ta` 泰米尔语 → Tamil、`id` 印尼语 → Indonesian。

### 第 1 步：上传底板视频 + 中文合并源稿（单段视频只传 1 次）
- 确认粗剪底板（`original` 原版组或 `padded` 补黑组）导出且核验无字幕画面后，须获你当次明确授权才执行上传；
- **上传文件与项目命名红线**：底板视频文件名必须为 `<course><content>-<序号>.mov`，来源纯中文 SRT 上传文件名必须为 `<course><content>-<序号>_中文.srt`（严禁直接上传 `merged.srt`），HeyGen 校对项目标题必须为 `<course><content>-<序号>`（严禁自造 `-段01` 后缀），由 `delivery_plan.py upload-packet`、`heygen_upload.py`、`heygen_api_upload.py` 与 `workspace_guard.py` 自动强校验。
- **网页端操作防坑核对表（提交/建项目前逐项检查，网页默认常为 Speed）**：
  - [ ] 翻译引擎已从 Speed 切换为 **Precision**（`mode: "precision"`）；
  - [ ] 动态时长 Dynamic Duration / Video Stretching **关闭**；语音优化 Speech Enhancement **关闭**；
  - [ ] 保留原音乐/背景声 Keep Background Sound / Music Track **关闭**；保留原始质量与格式 Keep Same Quality & Format **开启**；
  - [ ] 选择 **校对后再翻译（Proofread before translate）**，来源逐字稿为**同段合并纯中文 SRT**，蒙古语为 **Mongolian (Mongolia)**；
  - [ ] 只建校对项目，**不点击 Generate / Translate**；保存后回读以上全部配置。
- 需要保留的原声（笑声、掌声、无字幕/有字幕藏文念诵、原声视频中插）已由粗剪独立导出并写入 `handoff.json`，在精剪阶段原样恢复。

### 第 2 步：⏸ 强制等待停点 —— 人工选好 Track & Speaker 并保存（`await-manual-track-speaker-setup`）
- 视频和中文合并源稿建好 HeyGen 校对项目后，**Agent 必须在此强制暂停，严禁立即自动下载 Excel**！
- 请你打开该 HeyGen 校对页面，手动完成：
  1. 为每段发言选好准确的 **Speaker（说话人）**；
  2. 为每个说话人选好对应的 **Track / Voice（轨道与音色）**；
  3. 按下表复核全部固定设置，再点击页面 **Save（保存）**（等待保存版本号更新、页面无 `Unsaved` 提示）。
- **网页端操作防坑核对表（保存/提交前再查一次；网页默认常为 Speed，不假定首步已继承）**：
  - [ ] 实际选中 **Precision**，严禁 Speed；
  - [ ] 动态时长 Dynamic Duration / Video Stretching **关闭**；语音优化 Speech Enhancement **关闭**；
  - [ ] 保留原音乐/背景声 Keep Background Sound / Music Track **关闭**；保留原始质量与格式 Keep Same Quality & Format **开启**；
  - [ ] 保持 **校对后再翻译（Proofread before translate）**、同段合并纯中文 SRT 与正确平台语种（蒙古语 **Mongolian (Mongolia)**）；
  - [ ] 仅 Save，**永不自动点击 Generate / Translate**；回读全部设置并绑定项目 ID 和保存版本。
- 完成后回复 Agent「**已选好并保存**」。

### 第 3 步：同视频段只从 HeyGen 下载 1 次基准 Excel，全语种共享复用
- 收到你确认后，Agent 核验页面已保存且 Track/Speaker 非空，从 HeyGen **仅下载唯一 1 次**基准表，存入项目段级共享缓存：
  `临时/合并字幕/<内容>/shared-heygen-excel/<media_key>/<段号>/master-proofread.xlsx`（及 `.json`）。
- **后续全部语种（第 1..11 语种及之后随时新增的语种）均直接复用这份唯一的 `master-proofread.xlsx`**（同时作为 OOXML 结构模板和 Speaker/Track/Voice 映射来源），本地毫秒级生成各语种的 `待上传.xlsx` 并校验——**不再每加一个新语种就重复去 HeyGen 下载 `校对原表.xlsx`**！
- 仅当你主动在 HeyGen 上修改了基准版本（显式要求 `--refresh-master`）或某语种上传时平台明确报格式不兼容，才重新下载并自动归档旧表。

### 第 4 步：核对导入保存，最终由人工点击生成
- 获你当次明确授权后，Agent 将各语种 `待上传.xlsx` 导入同一校对项目对应语种并保存回读核验；
- **最后一步「生成（Generate / Translate）」永远由你亲自在 HeyGen 页面核对无误后点击**，Agent 绝不代点生成。

### 网页设置回读合同（由 Agent 按实际页面取证）

`official-proofread-page` profile 的 `proofread_controls` 逐字段提供实际可见且唯一的 `selector`（必要时带 `attribute` / `regex`）。`mode` 用 `values: {"Precision": "precision", "Speed": "speed"}` 映射实际文字；布尔开关提供各自实测的 `false_value` / `true_value`，不得猜选择器或默认值。旧 profile 的 `keep_background_sound` 控件继续支持，音乐两个字段按同一已观察开关互为反义。`generation_allowed: false` 由不触发生成的适配器保证；其余设置必须有页面观察依据。提交前和保存后均硬校验完整合同，缺项或违规即停止，保留已有项目和本地表。
