# HeyGen 官方 Excel 样本

`official-v1/official-sanitized.xlsx` 来自本机已留存且带 ego-browser-download、同版 SHA256 的官方导出表。只保留平台原六列表头与结构，去除数据行、共享字符串、项目表名、文档属性、私有 Speaker／Track／Voice 与外部引用。`template.json` 只含哈希和状态，不含课程、账号或项目 ID。

当前 `pending-online-roundtrip`，`reusable: false`。没有在 HeyGen 实际成功回传、保存、下载并逐项一致前，不可把它当可复用生产模板。此时必须采用当前页面的 `校对原表.xlsx`；平台若固定项目、语种或分组，保留并报告限制，不能改正文或时码适配平台。

本样本是六列表：speaker、start_time、end_time、original_subtitles、translated_subtitles、notes。Voice／Track 必须从同版官方页面实际读取，随参考回执保存；不能为满足本地脚本自行加列。不同平台结构以后按真实样本单独登记，不覆盖已验模板。

命令及现场 profile 契约见 `../../references/heygen-excel-cycle.md`。
