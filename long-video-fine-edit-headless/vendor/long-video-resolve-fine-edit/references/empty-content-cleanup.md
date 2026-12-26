# 5.5／5.6 确定空段自动删除

当前政策：fine-rbg-v2-caption-empty-tail6、fine-blue-ripple-v6-caption-empty-tail6；用户纠正2026-12-03-02优先于历史记录。唯一判断是当前字幕空段 AND 当前A1无讲话 AND 非中插 AND 无真实互动／笑声／掌声／念诵。旧绿标、自然停顿、教学手势、无声笑容不提供保护权。旧Green必须重新分类，不能以已有颜色为依据跳过。

上一段尾部总留6帧，以实际讲话与前条字幕末端较晚者为起点；下一句起音沿用60ms，50fps为3帧。先从可删候选扣除这些范围，再删除剩余半开整数帧；不叠加旧尾音60ms或再加第二份6帧。无600ms下限、无4帧上限，剩1帧也处理。没有足够空档则不删，不改实际开口、正文或原速源帧。

绿标只保护同版source-reference里的laughter/applause/interaction/chanting/insert实际范围，必须有对应原画／原声与回片证据。原画指实际上传HeyGen的同版粗剪成片。继承Green颜色、只有reason/evidence自由文字、把动作称为必要内容均不生效；已登记的普通visual标签也不自动回填。缺少实际事件对应只补对应局部，不能编造保护理由或将全片当作待定。

## 同一次A1检测

依次调用audio-analysis、sound-level、silence-markers、cleanup-plan，共用当前A1的vad_report。review包含同版binding、main_frames、tracks.A1（current-timeline-isolated-track、frames、evidence、pcm文件及SHA）、source_reference、protection_scan_complete、protection_evidence和protected列表。字幕必须已经导入；缺字幕不等于全片字幕空段。A2用于原声取证，不用于红蓝能量阈值。

VAD的speech为未加留量的半开绝对帧；speech_padding_ms为0。兼容已加60ms报告时必须同时携带原始raw_speech，不倒推合并区间。short_sounds记录短声范围及同版A1依据，uncertain_edges仅记录真实剪口疑点与previous_tail/next_onset。峰值/RMS和手势不推翻空段规则。真实声音识别仍依赖本课当前音频，合成测试不冒充真实VAD精度。

silence-markers输出新Blue/Red/Green及失效旧Green清单；5.5按新范围写入并实际回读。cleanup-plan直接从当前输入重算，不要求先存在蓝标，也不接受旧绿标扣完后的“无可删内容”。某条完整字幕被判在无人声区间会返回blocked-content-conflict，回5.1核对实际发声；原始声学完整性账本另行阻止误删讲话。不能通过删字幕、改原稿或挪开口制造空段。

## 实际执行与续跑

使用fine_edit.py cleanup-apply --handoff … --plan … --approval …。approval沿用用户已有精剪授权，由agent保存purpose=fine-cleanup、approved=true、user_instruction原话及plan_sha256/project_id/timeline_id，不新增逐段确认。独立测试使用purpose=isolated-cleanup-test，仅允许精剪测试_工程。

执行器先验证当前轴、完整性、源帧、属性和API能力，再存真实DRT备份。原速媒体内部空段采用原生边缘裁剪、追加保留源段及同步移动，保留视频属性、音量、声道、启用状态和原外边界淡化。每个操作回读并登记游标；丢失响应先读现场，确认已完成的步骤不重做。后续字幕、其他轨道和标记同步，最后保存并回读。不要重建整条轴，也不要以备份另起一个正式过程轴。

Resolve 21.2本机独立轴已验证内部裁剪、属性保留、追加响应丢失续跑、重复执行及保存重开。换机运行时实际检测GetSpeed/GetProperties/GetFades/SetLeftOffset/SetRightOffset等能力；缺API、变速、跨Fusion显示层或其他不支持情况必须明确报告未执行的具体范围，不能报告已删。按业务顺序先5.6，再5.11/5.12显示层；不删除正式课的其他编辑来绕过能力限制。

5.6完成只接受实际编辑后快照与全轨预测一致、原文／讲话完整性通过。还有合格未删空段时不能skipped/passed。删前删后不足3秒镜头复扫继续执行；3秒只用于复扫，不是自动保留或删除线。原声8帧淡化、补镜及最终全片听看仍按原流程独立核验。
