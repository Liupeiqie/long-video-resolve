# HeyGen 校对 Excel：模板、参考表与保存回读

本功能属于粗剪 `long-video-resolve`。维护源为项目 AGENTS 指定的 RC.16 目录，安装和联合包从维护源同步。精剪只读取交接，不维护这批脚本。

## 平台能力与验证边界

2026-11-24 检查当前 OAuth 工具列表：只有视频翻译创建、状态、列表、改标题等，没有 Excel 校对项目编辑入口。官方 API 文档有 `/v3/video-translations/proofreads/{proofread_id}/srt`，只说明 SRT 替换，不能据此宣称支持 Excel 或可保持 Voice／Track。本功能使用已登录的官方校对页面，禁止调用未公开的内部接口、重传视频、新建项目或点生成。

官方依据：[外部编辑及版本历史](https://help.heygen.com/en/articles/10024431-how-to-use-proofreading-for-video-translation)、[SRT API](https://developers.heygen.com/reference/upload-proofread-srt)。SRT 条数限制不能推定为 Excel 一定支持不同条数；必须按真实导入结果判断。

本轮只进行离线回归。没有找到已授权测试项目，不连接正式课程页面。浏览器选择器、六列表 Voice／Track 页面映射、Excel 不同分组回传兼容性仍待一次已授权测试。代码具备实际提交路径不等于线上通过。

## 文件及版本

沿用 `课程/临时/合并字幕/<演讲或问答标识>/<语种>/<视频段号>/`，段号为 01、02 等：

| 文件 | 作用 |
|---|---|
| `校对原表.xlsx` / `校对原表.json` | 当前项目、语种页面的官方原始下载，尚未校对，绝不能作为已核准参考 |
| `已校对.xlsx` / `已校对.json` | 首语种 Speaker／Track／Voice 经核对并保存后下载一次，后续按原句映射继承 |
| `字幕底表.xlsx` | 保留目标语自己的正文、分组及毫秒时码，结构来自已验模板或本页原表 |
| `待上传.xlsx` / `上传表检查.json` | 按原句对应填写设置，并回读核验后的采用表 |
| `upload-bundle.json` | 绑定 plan、reference、template、output、report 的哈希；不是已上传证明 |

快照绑定 `account`、`workspace`、`proofread_project_id`、`ordinal`、`language`、`video_identity`、页面 URL、保存版本及文件 SHA256。缓存只在同身份、同版本、同设置、文件未变时复用，不重复下载；保存版本变化先核对再下载，旧表存 `历史/v<旧版本>/`。界面实际读取不到字段就报缺，不拿配置预期值冒充实际读取。

`已校对.xlsx` 必须与其语种自己的分段 SRT 逐组匹配；原句映射缺失、不同设置被并到同组时，只报受影响语种及起止时码，不改变分组或猜角色。

## 官方模板样本与复用

技能样本在 `assets/heygen-excel/official-v1/`。来源是已存在、带实际官方下载和同版哈希回执的表。脱敏保留表头和 OOXML 结构，删除正文、数据行、项目表名、共享字符串、文档属性及私有设置。当前状态为 `pending-online-roundtrip`，**不能通用复用**。

```sh
long-video-resolve-python "$SKILL/scripts/heygen_xlsx.py" template-check --directory "$SKILL/assets/heygen-excel/official-v1"
# 以后登记新的官方样本，输出新目录，不能覆盖旧样本：
long-video-resolve-python "$SKILL/scripts/heygen_xlsx.py" template-sample --sample <官方下载.xlsx> --receipt <下载回执.json> --directory <新模板目录>
```

现有生成入口增加 `--template-directory <目录> --template-receipt <校对原表.json>`：模板未验时，按 `plan.page_binding` 核对当前页面原表并退回原表；缺当前原表时明确报缺。经实际回传成功的模板可经 `template-verify --directory ... --roundtrip <实际保存回读result.json>` 登记；回执必须绑定实际使用的模板哈希和完整回读。转填计划用 `template_sample` 和 `template_build_report` 两份 path/sha256 记录，将该样本、build 的 `底表检查.json`、实际字幕底表连成哈希链；缺链路不能登记模板已验。不用本地生成、模拟测试、HTTP 成功或模型下载提升模板状态。一次成功仅证明已观察的结构；在另一个页面不兼容时立即使用该页原表，报告平台限制。

如果已验模板需要填成底表，build 计划可设 `draft_roles: true`，允许暂空角色；生成结果只用于后续按映射填设置，不能把空设置当可上传。未通过的样本不得用这个开关绕过复用检查。当前官方六列表没有独立 Voice／Track 列，声音与轨道从同版页面快照读取，不加造列。

## 下载参考表与生成

以下命令由 Agent 根据课程资料生成配置，用户不必手写 JSON。使用现有已登录、已归属任务的页面，不自动登录或新开项目。

```sh
SKILL="$HOME/.codex/skills/long-video-resolve"
# 尚未校对的原表；不能进入 reference：
long-video-resolve-python "$SKILL/scripts/proofread_snapshot.py" raw --course <课程.json> --profile <本页profile.json> --evidence <下载用途>
# 角色及声音轨道核对并保存后：
long-video-resolve-python "$SKILL/scripts/proofread_snapshot.py" reference --course <课程.json> --profile <首语种profile.json> --roles-reviewed --evidence <实际核对依据>
# 目标语底表按既有 build 计划生成，不重跑字幕合并：
long-video-resolve-python "$SKILL/scripts/heygen_xlsx.py" --course <课程.json> --plan <底表计划.json> --input <采用分段.srt> --template <本页校对原表.xlsx> --template-directory "$SKILL/assets/heygen-excel/official-v1" --template-receipt <本页校对原表.json>
# 按原句对应转填，再检查采用文件：
long-video-resolve-python "$SKILL/scripts/heygen_xlsx.py" --course <课程.json> --plan <转填计划.json>
long-video-resolve-python "$SKILL/scripts/heygen_xlsx.py" --course <课程.json> --plan <转填计划.json> --verify-upload
```

转填计划沿用 `reference`、`target` 的表头映射、分段回执和哈希。六列表另需 `reference_snapshot: {path, sha256}`，指向该下载的 `已校对.json`，其 `settings` 是实际页面的 `{speaker,track,voice}` 列表。八列表可直接逐行读取，但实际提交仍须确认目标页当前设置。不按表格行号继承、不挪用首语种时码。后续语种未经核准的设置不能自动当已确认；有已观察的原生 SELECT 控件可按本页 profile 选择已核准值，复杂控件尚未适配时报告具体缺项。

## 已有项目提交与保存回读

```sh
# 沿用已有上传交接；只返回 Excel 添加语言包，不再次传视频：
long-video-resolve-python "$SKILL/scripts/delivery_plan.py" upload-packet --course <课程.json> --run <运行目录> --approval <原上传授权.json> --language <目标语> --version <版本> --segment 1 --workbook-bundle <upload-bundle.json>
# 将上述输出保存为 packet.json。实际提交需要本次明确授权：
long-video-resolve-python "$SKILL/scripts/heygen_upload.py" submit-existing --packet <packet.json> --profile <目标语profile.json> --authorization <本次Excel授权.json> --state-directory <课程临时目录/heygen-upload/已有视频键/excel-submit>
```

授权是 `purpose: "heygen-excel-existing"`、`approved: true`、`evidence`、与页面完全一致的 `binding`、`upload_sha256` 和已核对 `saved_version`。本轮只授权离线准备，没有对应测试项目授权，不能生成虚假授权去操作正式页面。

提交前重新核验本地 bundle、课程/语种/分段/SRT 哈希及页面身份，并先下载当前保存表核对：已一致就返回 `already_saved`，不重复导入；保存版本变化则报告，不覆盖他人修改。提交记录先落盘，发生超时或结果不明时，下次只核对远端，不盲重传。

唯一的写入动作是向已确认页面的 Excel 文件输入导入 `待上传.xlsx`，必要时按已经观察的原生控件填写已确认 Voice／Track，再点击该页已观察的保存控件。等保存版本推进后，重新从官方菜单下载表，并比较完整行序、正文、分组、毫秒时码、Speaker、表内或页面中的 Track／Voice。只有全部一致才报 `saved-readback-verified`。行数固定、隐式合并、时码或角色改写均报告具体限制，保留前后文件与本地结果，不自动改字幕适配，不点生成。

## profile：现场观察契约

profile 只放课程临时目录，不打包账号、项目或私有控件值。字段如下，所有选择器来自实际已登录页面的观察，不预填猜测的通用选择器：

- `route: "official-proofread-page"`、`observed_profile_evidence`、`space`、`page`、`project_url`。
- `binding`：上述六个身份字段，`video_identity` 与上传包已存在资产 ID 相同。
- `identity`：六字段各提供 `{selector, attribute?, regex?}`，必须能从可见页面唯一读出当前实际值；版本用 `version` 同结构且正则捕获数字。看不见资产/段号等时需进一步打开官方详情核实，不能填常量充当读取。
- `settings`：`row` 为可见角色/轨道行 CSS，`speaker`、`track`、`voice` 各是该行内唯一的读取 selector；实际读不到就待适配。
- `actions.download_open`、`upload_open`、`import_confirm`、`save` 是已观察动作数组 `{kind: "click"或"hover", selector, text: "控件实际完整文字"}`；`download_excel` 是一个动作，`file_input` 是本页唯一 Excel 输入 selector。
- 可选 `settings_controls`：按实际 speaker 键给出 track/voice 的原生 SELECT selector；仅能选择实际存在且与已核准值相同的选项，不猜 Voice ID，不支持的自定义控件应停止该语种。

脚本校验 app.heygen.com 的现有 proofread 路径、唯一可见元素及完整控件文字，禁止生成/翻译控件。读取使用超时及三次指数退避；变更不自动重试。没有经过真实页面适配验证的 profile 不宣称线上可用。
