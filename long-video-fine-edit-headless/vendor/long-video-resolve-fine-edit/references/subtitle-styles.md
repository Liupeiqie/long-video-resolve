# 正文字幕统一模板 · 2026-12-01中文统一修正版

当前参数与模板只从 `assets/subtitle-styles/index.json` → `<语种>/profile.json` → `body.setting` 读取。11语种均为原生可编辑Text+双字体显示模板；原生字幕轨和唯一SRT继续保存最终文字、编号、顺序与时码，显示轨不改这些数据。旧“仅允许基本字幕轨样式”的实现已由本轮替换，旧JSON及原生.preset不是当前显示入口。

字体文件和安装集中在[字体入口](fonts.md)及 `assets/fonts/manifest.json`；按原模板精确核验文件版本与变量实例，不另存一套正文专用字体，不自动换字体。

中文字幕统一读取 `assets/subtitle-styles/chinese-common.json`，以印尼语已核验的中文为唯一基准。各语种仅允许行间距差异；不能再按语种另选中文字体、缩放或阴影。profile绑定共同基准哈希，查询、计划、实际应用和回读均检查。

| 全部11语种的中文 | 共同参数 |
|---|---|
| 字体／字形／源字号 | Noto Sans SC／Regular／45 |
| 字距 | 原检查器0；Text+ CharacterSpacing=1 |
| 字形比例 | CharacterSizeX=1、CharacterSizeY=1，禁止横压或纵压 |
| 对齐／位置 | 水平居中；原检查器X960/Y30，Text+位置以基准输入及底缘1040px为准 |
| 填充／描边 | 白色；白色描边1、仅外部 |
| 阴影 | 黑色100%，X3/Y−3，模糊4 |

字号及坐标保留来源和Text+实际值，不直接混用两套单位；中文Text+ Size固定为0.041666666666666664。长句只能换行、调整块内布局或按既有局部密度规则处理，不缩字号、字距或字形凑宽，不改正文和时码。LineSpacing及语种行间留量保留各自设定。

| 语种 | 外语字体／字重／源字号（保留） |
|---|---|
| mn 蒙古语 | Monaco Regular 48 |
| my 缅甸语 | Noto Sans Myanmar Regular 45 |
| de 德语、it 意大利语 | Sarasa UI SC Regular 48 |
| ta 泰米尔语 | Noto Sans Tamil Regular 45 |
| tr 土耳其语、fr 法语 | Arial Regular 48 |
| uk 乌克兰语 | Arial Unicode MS Regular 48 |
| id 印尼语 | Noto Sans SC Regular 45 |
| mg 马达加斯加语 | Noto Sans SemiBold 45 |
| he 希伯来语 | Heebo Regular 45 |

所有语种的外语与中文阴影均采用印尼语基准：黑100%、X3/Y−3、模糊4，无扩展。外语Offset3按来源字号换算为[3/size,−3/size]；不能把48号与45号的归一化值机械互抄。蒙古语保留Monaco字体，但停用旧Spread/Shadow/ShadowBlur专链及6px扩展/12模糊。执行前和实际回读都检查共同阴影，不沿用旧回执。

意大利语、德语、土耳其语、乌克兰语、法语保持原Regular、字号、缩放和黑描边2；在外语Text1/2用第4层0.25来源像素的白色细轮廓作轻微笔画补偿，不登记不存在的Medium/SemiBold，也不直接换成Bold。其余语种和共同中文不增加此层，实际Text3的第4–8层必须关闭。候选0.5过重，不采用。

缅甸语每条都按实际字形边界定位：外语与中文间隙8px、双行外语间隙10px；中文底缘1040px及共同样式保持。普通、不拥挤的字幕也执行，不能因未触发拥挤条件而保留原58–59px空档。

V5是视频显示轨，不是原生SRT字幕轨（ST）。正文仍是Fusion Text+节点内的可编辑文字；透明PNG仅作空白合成载体，预览PNG只是验收静帧，均不把字幕正文烘焙为图片。Text+与原生字幕数据是两个对象，手工改Text+不会反向写回SRT。正文修订应回到审定字幕数据生成同版应用单并重新回读，不能将只改了显示层的文字作为已更新的最终SRT。SRT保存文字、换行和时码，不包含完整字体、阴影及行距样式。

> **刚性禁止退回基本字幕轨或手搓样式**：如果 `fine_body_templates.py`、`fine_fonts.py` 或达芬奇 FontManager 报错拦截（例如缺正文授权字体或行数/间隔不达标），**严禁自行改为启用达芬奇原生基本字幕轨样式出片，也严禁在 Fusion 中手工拼装非模板 Text+ 节点绕过校验**。必须安装匹配的授权字体（`python3 scripts/fine_fonts.py install --locale all`）并重启达芬奇，或按实际报错暂停并报告用户。

## 5.12 调用

5.11飞标先按最终字幕边界铺设，5.12再完成正文显示。先取得当前轴快照和与最终字幕逐条一致的已审定双语映射：cue_index、start、end、target、chinese。目标语／中文分界来自这份映射，不按字符种类或固定行号猜测。

```sh
python scripts/fine_edit.py subtitle-style --locale mn
python scripts/fine_edit.py subtitle-style --handoff <handoff.json> --style-action plan --snapshot <snapshot.json> --review <review.json>
python scripts/fine_body_templates.py apply --plan <应用单.json> --authorized
python scripts/fine_edit.py subtitle-style --handoff <handoff.json> --style-action verify --snapshot <写后快照.json> --review <实际回读.json>
```

show只读，plan只生成同版应用单。apply在当前工程、当前轴、空的独立V5或更高轨铺显示，避开V3备用素材和V4飞标；先导出备份，逐条登记载体ID，续跑不得双铺。全部回读通过后隐藏数据字幕轨并启用正文显示轨，防止双重显示。正式工程写入依据当前任务已有授权记录，不额外要求重复确认；模板测试只在归档测试工程进行。

每次计划检查实际全文的指定字体字形覆盖；缺字或缺字体只报对应语种，不能静默回退。固定字体与字号，拥挤条目仅调整文字块内部布局；超安全范围保留正文和时码，按既有局部密度规则处理。正文/中插/原声/锚点规则不因显示模板变更而改变。

显示行数严格为目标语最多2行＋中文1行，通常总共2行、最多3行。禁止把三行目标语藏进上方Text节点，再叠一行中文。计划、应用和回读检查同一行数上限；只重排显示换行，不删字或改时码。5.12按实际重叠时间读取V4文字字形域，与每条正文核验至少8px间隔；旧的固定“三行安全区”不能代替实际同屏边界。

应用后5.12证据须引用 body_style_profile、application_plan、native_style_readback。回读包含当前工程/轴/修订、原字幕哈希、逐条帧位、双语全文、实际节点字体/字号/颜色/外观、显示轨及隐藏的数据轨，以及首/长/尾播放图。全部语种核对共同阴影；五语种再核对微量白轮廓，缅语核对实际行间隙，不能只填通过复选框。时间线变化后重新回读。

采用副本已有同版显示轨时，在review明确body_track和reuse_existing_display=true，重新plan，再用 `fine_body_templates.py capture --plan …` 只读核对，不重复铺设；导出前重新执行实际节点核对。

## 最终成片交付

高清成片使用当前正文显示及V4飞标，关闭原生字幕重复烧录；不再导出纯净版视频、不复制纯净导出副本、也不再导出独立音频。采用轴不删、不静音、不改时码。导出计划记录`body_track`、同版应用单与同级`成品目录/<课程项目名>`；入队/渲染前重新核对实际字体和内容。原生字幕数据生成唯一SRT，随高清`.mov`一起落盘到`成品目录/<课程项目名>/{视频,字幕}`。

11语种模板及样例已在独立工程原生渲染与保存重开；样例不代表正式课程全片验收。每课仍检查普通/长双语、片头片尾、飞标同屏及实际输出。
