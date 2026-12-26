# 当前飞标语言包 · 集中两行约束

当前唯一入口是 `assets/flying-titles/<locale>/pack.json`。内置mn、my、de、ta、tr、uk、it、id、mg、fr、he，11语种三类共33款，由集中layout-constraints.json控制两行和画面三分之一边界，保留各语种原文、字体、字重和固定声明。右下角与04/05独立角标同版；source/和旧validation文件只作历史来源，不回盖当前模板。

真实字体文件、许可、安装和缺项统一读[字体入口](fonts.md)及 `assets/fonts/manifest.json`，不在各语种重复打包。飞标排版/应用同时核验精确文件及Resolve可见字形，缺项不回退其他语种。

```sh
python scripts/fine_title_pack.py list
python scripts/fine_title_pack.py check --locale mn --fonts
python scripts/fine_title_pack.py style --language 蒙古语
python scripts/fine_title_layout.py fit --locale mn --category <lecture|qa|course> --text <已审定文字.json> --output <本课新fit目录>
python scripts/fine_flying_titles.py capture --handoff <handoff.json>
python scripts/fine_flying_titles.py plan --handoff <handoff.json> --snapshot <snapshot.json> --locale mn --review <review.json>
python scripts/fine_flying_titles.py apply --handoff <handoff.json> --plan <plan.json> --approval <已记录授权.json>
```

先按[视频类别](content-categories.md)取同课已审定字段：演讲保留三个角色；问答把两张信息卡映射成场地、问答／现场互动和日期；课程只取讲者，5分钟只显示目标语角标，1分钟讲者配中文角标。原生基础模板三款保持，类别变体由脚本确定生成。字体、字号、字距及固定角标读取当前包，逐课fit只定位实际字形、安排主题一行及地点/日期第二行、调整白条，不为等宽更改字体/字号。33版主标题约35px可见字高、讲者约25px、中文讲者约26px，以各包实测归一化值为准；字距仅按集中可读范围调整，两行字形两端差最多1px。长主题保持全文；一行放不下就报告本字段并等待团队审定短标题，不能增加第三行、缩小字体或删改文字。中文日期YYYY/MM/DD，外语日期保留本语种写法。

所有地点/日期均为独立节点，不再使用旧combined_metadata组合。新课程必须有同课文字哈希绑定的native fit与字幕同屏画面，不能把占位符的宽度或旧课回执用于新文字。正常调用从locale匹配当前包，缺包/字体/画幅只停止相应语种，不回退印尼语。希伯来当前三款已完成本机混排与逻辑顺序回读；每课的译文审核及RTL实际长行仍独立核对。

版本交付保留当次文字、模板、DRT、预览和ZIP及哈希；历史路径不写新版。当前包evidence明确指向validation-33-20261201.json；历史固定35/20/15/19中文底板只供旧版本追溯，本轮依据“统一33版式、保留各语种文字和字体”读取各包中文字体及归一化字号。
