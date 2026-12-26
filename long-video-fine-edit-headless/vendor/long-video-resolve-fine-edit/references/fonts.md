# 字体随包与一次性安装

当前字体入口为 `assets/fonts/manifest.json`，覆盖11语种正文及55个活动飞标组件所用的20个家族、26种字形、24个原始字体文件。模板的字体、字重、字号、字距、阴影及排版不变。正文中文仍统一Noto Sans SC Regular；不得因安装不全更改模板或静默回退。

Skill内实际附带全部24个原字节文件（114,280,596 bytes，约114.3MB），覆盖20个字体家族、26种所需字形。11语种正文与55个活动飞标组件的字体payload均已齐全，不再要求另找12份飞标字体。全部TTC保留完整face，逐文件SHA与采用版一致，字体、字重、字号及模板不改。

9个可分发字体沿原OFL或ParaType许可。另15个原字体按用户明确要求随此团队仓库附带，原版权和嵌入许可说明一并保存在 `assets/fonts/licenses/`；打包行为不额外授予字体使用或再分发权。新增飞标文件来源与SHA见 `assets/fonts/all-fonts-provenance.json`，此前3个正文字体的来源仍见 `four-body-fonts-provenance.json`。历史仅本机备份保留，不将备份里的旧说明冒充当前随包清单。

在安装/迁移 Skill（例如团队新 Mac 更新后）时执行一次；课程制作只做本地只读核验，不联网下载、不安装 Python 依赖：

```sh
python3 scripts/fine_fonts.py list --locale all
python3 scripts/fine_fonts.py check --locale all
python3 scripts/fine_fonts.py install --locale all
```

- **macOS / Windows 系统字体跨版本兼容**：位于 `/System/Library/Fonts/`（macOS）或 `C:\Windows\Fonts\`（Windows）的系统自带字体，若因系统版本差异导致文件 SHA256 与基准略有不同但 `family/style/PostScript` 与变量轴完全一致，`fine_fonts.py` 会判定为 `system-compatible` 并在 `preflight` 与 `install` 中直接放行（不覆盖系统字体目录）；其余随包字体安装至用户目录（macOS `~/Library/Fonts`；Windows `%LOCALAPPDATA%\Microsoft\Windows\Fonts` 并自动写入 `HKCU` 字体注册表及通知缓存，详见[Windows 环境指引](windows-setup.md)），均严格核对精确 SHA256 并需重启达芬奇。

可用 `--locale mn --scope body` 只检查当前语种正文，或 `--scope flying` 检查飞标。`--bundle-dir <已授权字体包目录>`读取同SHA的补充payload；`extract --dest <目录>`只提取，不激活字体。安装仅写用户字体目录，不改系统目录，已有完全相同文件不重复安装。遇到不同版本、同名冲突、缺少payload或许可外部依赖，只报具体项；不得覆盖当前字体、换字体、虚构Medium或把变量字体的Regular/SemiBold实例混用。

**严禁绕过字体报错**：当 `fine_fonts.py` 或达芬奇 `FontManager` 报缺字形时，**严格禁止擅自更换替代字体、改回基本字幕轨或手动拼装其他字号/节点强行出片**；必须安装随包字体后重启达芬奇并重新通过核验，否则阻塞并如实报告用户。

核验以实际AppKit/CoreText的家族、字形、PostScript名称、变量轴及文件SHA256为准，不能只查到名称就通过。正文计划和应用、飞标排版和应用均使用同一精确依赖检查。新安装后重新读取本机字体；Resolve是否可见仍以其FontManager及原生画面为准，需要重启时明确报告，不能替用户重启正式工程。字体文件打包/安装通过不提升课程验收或原生模板实测状态。
