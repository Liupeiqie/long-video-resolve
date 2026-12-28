# 一次性接入你原来用的飞标

把[首页第 2 步的提示词](README.md)发给 Agent，告诉它旧设计在电脑上的位置。不要把工程发到 GitHub。请检查讲者译名、主题、日期、角标的拼写与排版。觉得不对就指着预览说哪一处需要改。看完短、中、长三套样例后再决定是否公开提交。

![西班牙语技术示例，未收录为默认语种](docs/example.png)

图中从左到右分别是目标语、讲者、中文、右下角标。每组三行是演讲、问答、课程。课程第一段只显示角标，所以左侧留空。右下角在总览中缩放，实际尺寸以单张 1920×1080 PNG 为准。

## 以下由 Agent 完成

### A　先收集，不重新设计

- 读根目录 AGENTS.md、[飞标规范](long-video-fine-edit-headless/references/flying-titles.md)和[示例](tools/example.json)。使用已安装同版本的精剪、配套解释器。优先在原电脑读取作者确认的 Fusion 设置、时间线、已有工程，再看参数表和截图。仅提取数据，不执行旧包脚本或陌生节点。明确区分设计原始值、换算值和待确认项。
- 先向本人核实语种全称、代码、文字方向、采用版本。已内置的 11 个语种用本机预览核对即可，不开同名重复 PR。内置设计确需修订，提脱敏问题给维护者。已有社区语种直接基于原目录更新。每个 PR 只处理一个语种。
- 把原设计与公共约束的差异列给本人。固定字号和字体，不能逐课缩字。地点、标签和日期共用第二行字号，字距自然。竖杠高 76 px、通常上下各 6 px、左区在 640 px 内、中文讲者行按可见宽 187 px 的公共母版保留。按原规则处理长文案、短标题字距上限、特殊文字。禁止裁字、隐瞒溢出、擅自改译文或重画中文。缺少可核验的字体、叠字或 RTL 所需能力时停在该语种，向维护者提交脱敏说明。

### B　生成可复用的模板

在自己账号 Fork 本仓库，从最新上游 main 建独立分支，例如 titles/es。未获授权公开前先在独立的本地克隆中工作，勿推送。复制 tools/example.json 到 `flying-title-templates/<代码>/template.json` 作为结构示范，逐项换成原设计。示例西语没有经过业务审定。

| 模板字段 | 如何取得 |
| --- | --- |
| locale / language / direction | 2–3 个小写英文字母、明确的语言名称、ltr 或 rtl |
| topic | 演讲标题和问答地点的共同主行样式 |
| metadata | 演讲地点或问答标签及日期，spacing 与 space 均为 0 |
| speaker | 目标语讲者固定译名与样式，不填写中文行 |
| badge / gap | 已确认的三行 AI 说明和样式，两行之间的像素间隔 |
| examples | short、medium、long 三组可公开的测试文字。title 为演讲题目，venue 为地点，date 为当地日期，qa 为当地“现场互动”用语 |

每种样式写 font、style、px、spacing、space。font 与 style 精确匹配基础清单或本语种原字体的 family、style。px 为 1080p 渲染字号，spacing 和 space 分别为额外字距和词距，单位 px。Fusion 归一化字号与 Premiere 数值不能直接当像素。只有已确认同一字体、基准和渲染器时才按参数换算，再用原片中可见字形边界复核。示例文案仅用于检查。每堂课的动态文案仍从该课审定资料读取。

#### 本语种使用额外字体时

基础清单已覆盖全部字体和字重时，直接进入 C。其余情况无需等待维护者改公共清单。先更新到 v1.0.2 或更新版本的配套安装包，并同步最新 main 的工具。保留已有设计和文案。在仓库外保留原设计采用的授权 TTF、OTF、TTC 文件或包含它们的 ZIP。直接传入 ZIP 或目录即可，无需解压或提供校验文本。工具从字体本身读取字形、版本和校验值。先将实际字体名称和字重填入样式，再执行以下命令。以下以瑞典语代号 sv 示范，替换为本语种代号。

```sh
"<PY>" -B -X utf8 tools/titles.py fonts flying-title-templates/sv/template.json --title-fonts "<原字体 ZIP 或目录>"
"<PY>" -B -X utf8 tools/titles.py preview flying-title-templates/sv/template.json --skill "<已安装的精剪目录>" --title-fonts "<原字体 ZIP 或目录>" --out "<新的预览目录>"
"<PY>" -B -X utf8 tools/titles.py check flying-title-templates/sv/template.json --skill "<已安装的精剪目录>" --title-fonts "<原字体 ZIP 或目录>" --out "<新的复核目录>"
```

`fonts` 只向本语种模板写入 `font_dependencies`，记录字体家族、字重、PostScript 名称、head 版本号、文件 SHA256、字形索引和可变字体轴。每份模板最多六个实际使用的额外字形，不可覆盖基础字形。目录中同名字重有多个版本时先确认采用的版本。更换字体或字重后重新登记并重做预览。不要手填校验值。

本机的额外字体仅供该语种飞标使用。预览与复核使用临时副本。安装已收录的模板时，安装器将匹配的字体复制到本机精剪目录 `assets/title-fonts/<语种>/`。不安装到系统，不改正文。公开 PR 仍只有两个 JSON，不含字体、ZIP、下载地址或路径。维护者需要自行取得获授权的同版原字体，才能独立复核。

## C　生成、比对和确认

从仓库根目录运行。以下 es 换成本语种代号，临时输出放在仓库外的全新路径。使用额外字体时用上面的带参数命令，无需重复执行。两种情况都要查看预览、复核和确认。

```sh
"<PY>" -B -X utf8 tools/titles.py preview flying-title-templates/es/template.json --skill "<已安装的精剪目录>" --out "<新的预览目录>"
```

此命令在临时副本中生成可用模板、课程变体和透明图层，注册字号及语种，调用内置引擎渲染 3 种长度 × 3 种场景共 24 张图。仅在本语种目录写入 proof.json。主目录、全局安装及其他语种不变。关闭程序前给本人展示 overview.png 和对应原尺寸图；原设计在本机并排对照，逐项确认没有漏字、重叠或错误间隔，尤其关注日期基线、重音、连写、标点及词序。修改后换新输出目录重新生成。不要把原始工程、图片、字体和日志加入 Git。禁止自己填摘要。

```sh
"<PY>" -B -X utf8 tools/titles.py check flying-title-templates/es/template.json --skill "<已安装的精剪目录>" --out "<新的复核目录>"
```

复核会重新渲染，要求与 proof.json 中的 24 项像素摘要一致。仅飞标使用空白字幕轨样例。不会建立正文样式，也不能代替真实课程验收。

### D　得到本人确认后才提交

1. 说明两个文件、文字样例、账号署名、提交历史与 PR 描述都会公开。等本人明确说“通过，可以提交 PR”。在自己的账号创建 Fork、登录 GitHub，使用 GitHub 隐私邮箱并核对远端。不要借用维护者或他人的账号。
2. 确认分支源头为上游 main，只暂存下面两个文件。检查所有将要推送的提交，旧历史里也不能出现原始资料、路径和凭据。不要执行 git add .。
3. 运行下列命令，按当前账号、分支与语种替换示例。origin 必须是本人的 Fork，upstream 指向 pantoneray/long-video-resolve。PR 正文沿用[模板](.github/pull_request_template.md)，写明实际验收结果，不给未完成的项目打勾。

```sh
git add -- flying-title-templates/es/template.json flying-title-templates/es/proof.json
git diff --cached --name-only
git commit -m "Add Spanish flying title template"
python3 -I tools/template_schema.py "$(git rev-parse upstream/main)" "$(git rev-parse HEAD)"
git push -u origin titles/es
gh pr create --repo pantoneray/long-video-resolve --base main --head "<本人账号>:titles/es" --title "飞标 · 西班牙语 es" --body-file "<已完成的PR说明>"
```

Windows PowerShell 用实际 Python 解释器和解析后的两个提交号执行检查。将 PR 链接交给本人。同一条 PR 的修改继续推到原分支。常规课程只换这堂课的文案，无需再提交。

公共校验只读数据并限制文件范围。维护者会在有匹配字体的电脑上重渲染，确认后合并。合并后安装器自动接入，不需要维护者手动重新做模板。
