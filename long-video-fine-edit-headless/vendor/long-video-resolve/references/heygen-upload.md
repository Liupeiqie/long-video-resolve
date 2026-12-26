# 单视频、多语种校对交接

同一底板视频段只上传一次。初次使用同版、已合并调时的纯中文 SRT；在同一个校对项目添加各语种，分别上传各自的合并调时 Excel（.xlsx）。合并同时生成 SRT 和 Excel 两份文件。各语种允许不同条数和时码，不为方便导入而强行统一分组。一次长片按共用段界拆成多份底板时，每份底板各上传一次，不是每个语种上传一次。

`delivery_plan.py` 与 `heygen_upload.py plan_upload` 只准备本地交接。`heygen_upload.py submit-existing` 是单独授权的既有项目 Excel 浏览器提交与保存回读入口，见[完整流程](heygen-excel-cycle.md)；不会上传视频、创建项目或生成。本地回执不能证明远端操作已经完成。实际外部操作沿用既有授权；人工检查并亲自点击最终生成的规则保留。

## 先准备中文及目标语稿

逐条中文原件仍用于译文保真与发言映射。初次上传的中文稿另行合并，保留原文、标点、换行及每条原编号的来源映射。中文分组继承已调好时的中文原声时窗；不把目标语速计算或向前借时的配音时码套给中文原声。复用二号轴确认的说话人、互动、中插和开口前保护区，不跨保护边界。

中文复核 JSON 含：

```json
{
  "binding": {"与 binding 命令输出完全一致": "此处为示意"},
  "timing_reviewed": true,
  "evidence": "同版中文时窗、语义组尾及说话人核对依据",
  "max_duration_ms": 90000,
  "speakers_by_cue": {"1": "lecturer", "2": "lecturer"},
  "groups": [{"cue_ids": ["1", "2"], "sentence_reviewed": true}]
}
```

`max_duration_ms` 明确提供，不把示例值当作其他语种默认上限。中文复核使用同一实际原声的逐条时窗，跨说话人、未知说话人跨条合并及受保护区会被拦截。目标语仍按各语种已审定稿、本语种语速、分组及借时规则独立准备，不继承中文分组。

```sh
python3 scripts/delivery_plan.py source-merge --course <课程.json> --run <运行目录> --review <中文复核.json>
python3 scripts/delivery_plan.py segments --course <课程.json> --run <运行目录> --review <自然段界复核.json> --source-merge <上一步merge.json> --merge <语种1merge.json> --merge <语种2merge.json>
```

中文整条稿及分段稿落在课程 `临时/合并字幕/<内容>/中文/…/source-<复核哈希>/merged.srt`，中文分段回执为运行目录 `languages/中文/source-segments.json`（MOV 迁移计划使用对应 `.mov.json`）。分段回执绑定中文合并、原编号映射和同版共用段界。缺合并回执不回退逐条稿；历史 `segments.json` 和旧逐条中文分段文件保持原样。

## 初次准备与重复调用

完成授权及本地文件核验后，沿用原命令：

```sh
python3 scripts/delivery_plan.py upload-packet --course <课程.json> --run <运行目录> --approval <上传授权.json> --segment 1 --language 蒙语 --version <定稿版本>
```

初次返回 schema 3、`action: upload-video-and-create-proofread`、`status: prepared-not-uploaded`，含视频文件、已合并中文 `source_srt` 及所选首语种 `initial_language`。该阶段只以中文源稿建立初始校对；目标语合并 Excel 在同一校对项目内导入。初始准备写入课程 `临时/heygen-upload/<media_key>/intent.json`，记录账号、工作区、完整视频 SHA256、计划及中文来源。

记录使用文件锁，多个语种同时准备时只发出一个初次视频动作。之后若尚无确认的远端回执，返回 `await-existing-proofread`，不再附视频上传入口或视频文件。不把本地 `intent` 当作已上传；即使进程中断或请求超时，也先核对原任务的上传资产及校对项目。发现已经上传的历史项目时，登记实际资产和项目即可复用，不执行刚准备的视频上传动作。

## 登记已有项目

经授权执行实际上传并建立校对后，或已找到同视频既有项目时，保存真实回读 JSON：

```json
{
  "media_key": "初次准备输出的完整键",
  "account": "与初次准备相同的账号",
  "workspace": "与初次准备相同的工作区",
  "video_sha256": "同一底板文件的SHA256",
  "asset_id": "实际已有的视频资产ID",
  "proofread_project_id": "实际同一个校对项目ID",
  "remote_verified": true,
  "evidence": "实际回读位置、时间和账号/项目核对依据"
}
```

```sh
python3 scripts/delivery_plan.py register-proofread --course <课程.json> --run <运行目录> --remote-receipt <真实回读.json>
```

命令只登记，不访问 HeyGen。缺 ID、账号或工作区不一致、视频哈希不同、无远端回读依据时拒绝。同一视频登记了校对项目后，不通过修改记录改成另一个项目；遇到历史版本冲突先核实，禁止自动新建重复项目。

## 在同一项目添加语言

登记完成后，对每个语种再次运行 `upload-packet --workbook-bundle <upload-bundle.json>`。输出为 `add-language-in-same-proofread`，固定同一 `asset_id` 和 `proofread_project_id`，`upload_video: false`、`allow_create_project: false`，不附视频文件路径。

- `upload_xlsx`：实际提交校对页的核验后 Excel；`upload_format` 固定为 `xlsx`。
- `companion_srt`：纯目标语 SRT，供本地核对，不作为后续语种上传文件。
- `final_srt`：保留原用途的双语合并稿，供回片下载配对和精剪使用，不能传入纯目标语输入。这样既有回片任务的 `final_srt_sha256` 绑定仍保持一致。
- `source_ids_by_cue`：本语种组到原中文逐条编号的映射。Speaker、Track、Voice 通过这个映射继承，不按行号或条数照抄；某组涉及不同实际角色时报告该组。

各语种的上传包分别按版本留在同一视频记录的 `languages/` 中。不同语种即使是 1 组、3 组，而初始中文是 2 组，也不因此被拦截。若实际网页或 API 在某个导入入口要求模板兼容，应处理该语种的导入方式或匹配模板，保留其正文和时码；不能把这种限制泛化为所有语种必须同条数，更不能重传同一视频绕过。

保存后回读正文、时码、说话人、声音轨和对嘴人物；实际远端保存、音频试听、对嘴和最终生成分别核实，不把本地测试当成 HeyGen 实测通过。

## SRT 与 Excel 双份输出（RC.16）

`merge`、`source-merge` 和 `segments` 在 `merged.srt` 旁生成 `merged.xlsx`，回执分别记录 `srt`、`xlsx` 哈希。Excel 每行对应一条合并字幕，保持原顺序、毫秒时间、原文和译文；编号及原句对应保存在同版回执。中文表只填 Original。合并草表的 Speaker／Track／Voice 留空，不能当已核准上传表。

沿用 `heygen_xlsx.py`：以该语种平台模板和已校对参考 Excel 为依据，按原句映射转填 Speaker／Track／Voice，验证本语种正文及时码不变。现有 `--plan` 转填操作成功后额外生成 `upload-bundle.json`，记录 plan、reference、template、output、report 五个文件的 path/sha256；随后传入 `upload-packet --workbook-bundle`。若本地草表表头不匹配实际平台模板，先按真实模板生成底表，不能声称草表已获平台认可。

上传交接会重新执行现有 Excel 核验，绑定同一校对项目、语种、版本、分段、SRT 和来源映射。缺 bundle 返回 `await-verified-excel`；哈希、正文、时码、Speaker／Track／Voice 或项目不符则拒绝。旧 schema 2 的 `upload_srt` 不再用于后续提交，重新准备 schema 3 交接包；沿用已有视频记录，绝不因此重传视频。

本轮没有在线导入 Excel，平台实际导入兼容性仍待授权后核验。


当前模板位置、原表与已校对表命名、缓存、六列表 Voice／Track 核验及实际提交命令，以[Excel 完整流程](heygen-excel-cycle.md)为准。本轮只有离线及真实下载样本脱敏验证，尚无在线回传证明。
