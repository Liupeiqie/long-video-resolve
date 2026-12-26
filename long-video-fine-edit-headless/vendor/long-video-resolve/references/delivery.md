# 导出、HeyGen 与回片交接

**粗剪经人工验收且明确授权后，才开始相应的导出或上传。** 执行前回读最终采用时间线的指纹，确认与验收版本一致。

## 无字幕底板与分段配对

已确认的共同补时例外沿[蒙古语参考、分组并行与共同补时](translation-review.md#全部语种共用补时底板)执行：所有语种先合并/测时，汇总成一份共同映射，不单独为某语种导片。`segments --padding-plan ...`要求每个采用语种绑定同一映射，统一生成派生底板的段界、中文及目标语SRT/XLSX。新底板保留正式文件主干，临时目录按底板版本隔离；不覆盖旧视频、字幕或旧分段回执。导出、上传授权绑定新的共同计划哈希，不拿旧授权顶替。

授权导出时`queue_deliver.py`才通过`shared_base.py`建立内部共用底板轴：嵌套采用版二号的无字幕副本，按同一已核映射构建减速、同镜头补画及剩余黑场，保留原二号效果和内容。v2经`shared_base_timing.py`使用官方`SetSpeed/GetSpeed`及源起止接口写入和回读，同期原声保持音高修正；原一二三号不修改。内部轴、局部审查片和被引用依赖留既有临时工作区，不冒充粗剪交付轴。范围标记和具体顺序只按[补时细则](translation-review.md#全部语种共用补时底板)执行。最终MOV继续使用本机已核定的原生预设；缺能力或参数不符报具体缺项，不换编码或静默换路径。旧v1底板照原回执续跑。原生嵌套、变速后实际声画和补画接头需独立工程验证，最终画面无字幕、实际编码及文件大小仍过原检查。

从最终采用的二号轴（有共同补时时从其已核派生底板轴）只导正片，末段在正片结束帧收尾，备用尾段留在工程里。用本批各语种已合并调时的定稿和对应底板选共同切点。每个源视频段只导一份底板，所有语种共用；普通借时只改字幕，不为该语种另导视频。每段约15分钟、最多20分钟，渲染后实际小于2GB。切点避开完整句子、合并条目、受保护互动和中插；视频和各语种字幕按同一连续帧交接。后加语种沿用已定段界；若需要改变共同补时或段界，先核实已有上传版本，不重复上传/新建项目来绕过冲突。

底板沿用精剪 Skill `references/fine-edit-workflow.md` 第 6 节的统一 QuickTime/H.265 预设。关闭字幕导出，画面无烧录字幕，文件无内嵌字幕轨。同段 SRT 单独放在 `临时/字幕/`。底板、同段各语种 SRT 和正式回片统一按[文件命名](resolve-workflow.md#文件命名的唯一规则)生成，同段字幕按实际段首归零。采用字幕内部缓存仍在 `临时/合并字幕/`，正式分段字幕统一归位到 `临时/字幕/`，不以内部 `merged.srt` 作为交接名称。实际文件超限时记录本段字节数，核定更早的共同段界后再申请重导。

用 `delivery_plan.py segments --course ... --run ... --review ... --merge ...` 传入本批所有语种合并回执，`--merge` 可重复。初次审查包含同版 `binding`、`languages` 和 `natural_breaks: [{frame, evidence}]`。脚本生成可供新增语种复用的 `shared-segments.json`，及中文和各采用语种的分段 SRT、段映射与哈希。

`queue_deliver.py --course ... --run ... --segment ... --approval ... --preset ... --preset-evidence ...` 只入队。授权记录含 `binding`、`purpose: "shared-base-export"`、共用计划的 `plan_sha256`、`human_reviewed` 和 `approved` 均为 true、有据的 `evidence`，及批准的 `segments`、`preset`、`format: "mov"`、实际 SDK `codec` 和 `preset_evidence: {path, sha256}`。两套入口使用下述同一份预设凭据。三号出件沿用 `aux_media.py export` 的独立 `aux-assets` 授权。

渲染后用 `verify_deliver.py --course ... --run ... --segment ... --deliver-settings-evidence ...` 校验实际容器、H.265 档位、AAC 立体声、分辨率、帧率、段帧数、字幕轨和大小，并复用 `verified-exports/` 下的文件身份回执。画面核对 JSON 含本文件的 `video_sha256`、`picture_without_subtitles: true` 和打开确认的 `evidence`。文件平均码率记录在回执里，目标码率和编码器等选项由预设凭据及 SDK 可读字段核对。

已有 MP4 共用计划时，沿用原段界生成 `shared-segments.mov.json`，配套新增 `segments.mov.json` 和 `*.mov.json` 的导出回执。历史 MP4 计划、文件和任务照原登记续跑。

### 已核定的 Deliver 预设凭据

共用规格在 `scripts/render_preset.json`，粗剪和精剪脚本均读取。它只规定目标参数，不是达芬奇原生预设，也不能代替每台机器实际核对的预设凭据。

两套入口均读取已在 Deliver 界面确认的 JSON。字段为 `preset`、`format: "mov"`、`codec`（实际 SDK H.265 标识）、`encoder`、`video_kbps`、`multipass`、实际 `profile`、`audio_codec`、`audio_kbps`、`audio_channels` 和实际确认的 `evidence`。授权绑定该文件的 `path` 和 `sha256`。SDK 可读的活动格式及队列参数逐项比对，未暴露字段列入回执。当前 SDK 的多次编码写入字段只注明 H.264，H.265 从核定预设继承；缺预设或发现差异即停。

## 团队字幕定稿及交接文件

字幕按[团队定稿接收与正式合并顺序](translation-review.md)准备。`heygen_xlsx.py` 按同项目实际模板生成表格，读取真实表头，保留 Speaker、编号顺序和时码，notes 只有表头，所有数据行留空。表格与同段底板、字幕配对交接。

首语种在 HeyGen 核对完后，将同一视频段下载到 `课程/临时/合并字幕/<演讲或问答标识>/<语种>/<视频段号>/已校对.xlsx`。视频段号是上传的 01、02 等，不是字幕组。每个其他语种同名主目录内使用 `字幕底表.xlsx`、`待上传.xlsx`、`上传表检查.json`；`heygen_xlsx.py --course ... --plan ... --print-paths` 给出唯一预期路径。脚本生成和检查输出目录、文件名，不另猜路径。首次下载时按查出的路径保存；用只读核对确认它存在且来自同段。

用 `heygen_xlsx.py --course ... --plan ...` 填写并检查待上传表。计划字段为 `reference_reviewed: true`、`proofread_project_id`、`evidence`、`ordinal`、`reference` 和 `target`。两份表格记录各含 `xlsx_sha256`、本语种分段回执 `segments: {path, sha256}`、实际 `sheet`、`time_format`、`columns` 及 `expected_headers`。用各语种自己的时码和正文匹配其组，再按原 cue ID 填已校对的 Speaker、Track、Voice；不复制首语种时码，也不按行号复制。正文、行数、时码、说话人与轨道/声音逐项回读比对。实际上传前用同命令加 `--verify-upload` 复验硬盘上那份 `待上传.xlsx`，不符则只拦该表。实际模板若缺字段或同一组映射到不同声音/轨道，报告具体问题，不编造。

## 上传和校对

1. 优先使用 HeyGen OAuth 登录授权。对照选定账户、工作区、余额和同名校对项目。用 `delivery_plan.py upload-packet --course ... --run ... --approval ... --segment ... --language ... --version ...` 生成本地交接，包含实测字节数、`video/quicktime`、H.265 档位、MOV/SRT 哈希与段界。上传许可绑定同版计划，`purpose: "heygen-upload"`，并登记 `segments`、`account`、`workspace`、`route: "heygen-oauth-proofread"`。脚本只准备交接数据。实际提交后登记账号、校对项目 ID 和设置。网络超时先回读远端。
2. 每个源视频段先选一个语种建立校对。通过[官方校对接口](https://developers.heygen.com/reference/create-proofread-session)提交可访问的 HTTPS 视频地址或已上传的资材 ID。逐段核对所选角色配置及实际设置。蒙古语选 Mongolian (Mongolia)，使用 Precision，关闭动态时长、语音优化及保留原音乐，开启保留原始质量与格式。来源逐字稿为同段的纯中文 SRT。在 HeyGen 选择「校对后再翻译」的平台选项；这不是本 Skill 的译审步骤。
3. HeyGen 公布的视频翻译网页支持 MOV。现有 OAuth 入口对本规格 H.265 及两个档位的实际接收尚待确认。若拒收，保存上传、资材完成或校对创建阶段的具体错误、MIME、档位和实际字节数，保留本地包，沿用原授权路线。 [HeyGen 文件要求](https://help.heygen.com/en/articles/10029081-how-to-get-started-with-video-translation)
4. 网页人工生成的 webhook 送达尚未证实。默认用下面的任务 ID 查询入口。校对稿就绪与回片完成单独记录。
5. 确认首语种进入可校对状态后，核对实际发言、Speaker、Track、Voice 和对嘴人物；重点检查从观众镜头起的主讲字幕。无法可靠自动判定的条目，集中请人工核对 Speaker 和 Track；确定无误后下载同一项目的已确认 Excel 作该源视频段的参考。
6. 其他语种计划在同一视频的校对项目里添加语言。先核实当前账号可用入口和字段是否继承，不自行创建重复项目。从已保存的同段已校对 Excel 按原发言对应填 Speaker、Track、Voice，不重复逐行核对校对页；不按行号照抄，不重填起止时间，不改正文或分组。采用已验证的 Excel 导入方式，保存后回读语种、文字、时码及 Speaker、Track、Voice；入口或映射无法核实就报告，生成由人工在 HeyGen 校对页面检查完并亲自点击，Agent 不代点、不自动提交生成。

## 已有人工修改的校对项目

先用 `proofread_snapshot.py capture` 真实下载当前项目最新Excel，绑定账号/项目、保存版本、观察时间与哈希；定点写入前用 `proofread_revision.py preflight` 重新观察远端保存版本，版本变化即重新下载和重建差异。不能拿Resolve SDK快照或历史回归当作当前下载。已完成的其他分段排除本轮修改。优先局部编辑；不能验证全部设置时不全表覆盖人工时码。

保存后重新下载，用 `proofread_revision.py verify` 逐来源还原中蒙文字、标点、空白及拆分连接符。范围外六字段逐项一致。声音轨与对嘴人物分别核对实际页面，并核对合并采用的互动声画窗口、实际说话人和锚点。界面设置、保存回读、实际合成声音和最终对嘴分别核验；生成由人工亲自确认并点击。字段和命令见[现场定点接口](resolve-revision.md)及 `proofread_revision.py --help`。

## 回片与精剪交接

人工点击生成后，登记 `binding`、`language`、`team_version`、`account`、实际查询用的 `platform_language`、`generation: "human-clicked"` 和全部 `segments`。MOV 任务由上传交接的 `shared_plan.sha256` 填 `shared_plan_sha256`。逐段写 `ordinal`、`task_id`、`proofread_project_id`、`base_sha256`、`final_srt_sha256` 及操作证据 `evidence`。

`heygen_return.py --course ... --run ... --request ... --status-json ...` 从已选账户的 HeyGen OAuth 查询结果接续。临时回执包含 `account` 和 `responses_by_task`，每个任务保存 Get Video Translation 返回对象或其 `data`，包括任务 ID、状态、语种和完成视频 URL。若有已核实属于同一工作区的独立 API key，可用 `--api-account` 直接执行 [Get Video Translation](https://developers.heygen.com/reference/get-video-translation)，从环境变量 `HEYGEN_API_KEY` 取凭据并有限轮询。脚本只处理有视频下载地址的完成态，使用超时、有限退避及逐段回执。查询、下载及自动交接组合待实测。

同语种回片视频归位到 `xx视频素材/`，采用的定稿双语 SRT 位于 `临时/字幕/`。HeyGen 返回的字幕链接仅作平台信息。每个语种的全套应到回片、同版定稿、三号素材及锚点齐全才写回执。接单键绑定课程内容、语种、任务及版本，同一交接再次执行返回已交接。

回片按平台任务 ID 绑定课程、语种、分段、字幕版本及共用底板校验，由 `heygen_return.py` 生成本地正式名称；不采用平台下载名，不自动重复创建项目，不因本地改名重新上传。回片实际容器核验后决定扩展名；同名异版不覆盖，旧交接按原路径续跑。

交接回执约定为 `临时/<内容名称>/fine-edit/<目标语言>/handoff.json`，记录课程与内容编号、语种、当前粗剪指纹、02/03 轴身份；逐段记录平台任务 ID、段序、实际视频和配对 SRT 路径、哈希与段界；附可复用的中插编号、独立文件内范围、三号位置、最终二号对应范围和成对锚点/相关字幕条目，以及明确的 keep／replace／insert 与恢复组件；精剪不需回原片查找来源。schema 2 采用留轴替换约定，schema 1 按旧插入约定只读接续，不自动改写旧素材，以及可用观众补镜列表。无须回插时明确记空，不要求重找素材。采用共用补时版本时，交接另绑定同一签名映射，保留原二号位置并记录派生底板位置；精剪按派生坐标恢复中插，校验原锚点身份和映射，不重打原轴锚点。完备时交 精剪 Skill（`long-video-resolve-fine-edit/SKILL.md`） 从字幕对齐（拍屏）开始；精剪读取现成素材，不重造前段结果。


## RC.16 当前 Excel 交接

以[HeyGen Excel 完整流程](heygen-excel-cycle.md)及[单视频上传交接](heygen-upload.md)为当前契约。初次合并中文 SRT；后续同项目上传合并 Excel。未校对下载名为 `校对原表.xlsx`，设置核对保存后下载为 `已校对.xlsx`，目标语采用表为 `待上传.xlsx`。模板未实际回传前使用本页原表。合并结果沿用已有同版 SRT，不因模板复用重做合并或改字调时。
