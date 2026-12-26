# RC.15 观众镜头与口译范围修订 · 离线验证

日期：2026-11-22。工作副本：当前项目 `long-video-resolve-rc15-work/long-video-resolve/`。

## 基线

通过本机 GitHub CLI 读取 `内部开发库` 的 `update/long-video-resolve-rc14`，本轮核对远端 HEAD 为 `13a8f91b87038563e5580461ef287fe48d6aaa00`。修改前按该提交递归树中的 Git blob SHA1 核对本地 Skill、参考文档、脚本、requirements 和 PACKAGE.json，差异为零。没有用已安装的 RC.14、旧 ZIP 或历史副本覆盖当前文件。

## 执行变化

- 一号仍完整记录原片镜头边界，原片观众镜头在 V1 基础画面；二号保留画面也在基础轨。画面分类及场检不证明口译。
- 粗剪编译输出 `confirmed_interpretation_ranges`，只从实际发声及角色已确认、非待核、无冲突且有原声/角色证据的区间生成。无需保留的口译声画同删，不能把其他删区（例如空段、中插或尾声）当成口译区。
- 三号仍复制原一号，再引用同一原片素材写入精确源帧：观众仅取与确认口译的交集到 V2，中插范围及 V1 规则不变，声画保留同步原片立体声和链接。跨界镜头在口译边界拆分，不借画、不补帧。
- 三号回读、媒体计划和交付核对共用交集函数。旧计划缺确认字段时须重新编译，不退回全量观众。原有轴与本次计划不同则报告差异，不自动改写旧轴。
- 完整掌声与笑声、有效互动一起保护。观众改轨后仍采用原有观众短镜头取舍条件，避免误套 V1 其他画面的短镜头规则。

## 修改文件

| 文件 | 变化 |
|---|---|
| `scripts/course_plan.py` | 基础画面映射、已确认口译源帧输出与一号底稿核对 |
| `scripts/resolve_course.py` | 共用交集计算、三号精确源帧及同期音频写入 |
| `scripts/course_workflow.py` | 三号写入/续跑回读使用相同交集，阶段输入绑定 edit.json |
| `scripts/course_runner.py` | 仅交付回执核对处增加同版 edit.json 参数；命令、参数和总入口推进机制不变 |
| `scripts/aux_media.py` | 三号出件计划只采用相同核定范围 |
| `scripts/speech_junctions.py` | 明确保留完整掌声 |
| `scripts/short_shots.py` | 改轨后保持观众原有短镜删除规则 |
| `scripts/test_audience_interpretation.py` | 新增 11 项离线回归 |
| `scripts/test_course_workflow.py` | 交付回执 fixture 增加实际口译范围 |
| `SKILL.md` | 默认执行说明及变更记录 |
| `references/resolve-workflow.md` | 一号基础画面、三号交集及源声规则 |
| `references/interpretation.md` | 跨界拆分、二号声画同删和反应保护 |
| `references/execution-chain.md` | 三号提取与无口译分支说明 |
| `references/audience-interpretation-validation.md` | 本验证记录 |
| `PACKAGE.json` | 开发副本文件哈希及离线验证计数，无打包 |
| 外层 `RC15-HANDOFF.md` | 修正当前基线并登记未发布修改 |

## 验证

使用配置启动器 `~/.local/bin/long-video-resolve-python`，执行：

```sh
long-video-resolve-python -m unittest discover -s <工作副本>/scripts -p 'test_*.py'
```

**195 项全部通过**，最后一次全量回归耗时 4.210 秒。新增 11 项覆盖：堪布画外音下的观众基础画面、纯口译观众声画同删及提取、跨界镜头、无口译且含中插、场检提示不可证明口译、口译前后夹受保护互动/完整笑声/掌声（三种子场景）、待核区不提取、掌声不可切断、三号 SDK 调用模拟、观众短镜规则改轨兼容、端点相接不算重叠。原有回归含合成片源帧/同期音频出件验证。

最初误用系统 Python 3.9 的测试结果不作为验收；最终结果来自已配置解释器。SDK 测试使用模拟对象，无真实课程连接、写入或试听。没有操作真实课程、修改总入口接口、安装、导出实际素材、打包、推送或发布。
