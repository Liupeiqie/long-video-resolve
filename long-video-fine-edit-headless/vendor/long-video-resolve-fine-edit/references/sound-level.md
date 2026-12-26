# 5.3 当前A1音量标准

本页按用户2026-11-28截图执行，机器参数在assets/fine-audio-policy.json。检查当前A1全片讲话段落差、局部渐强渐弱和剪点两侧音量变化；源素材测量不能代替当前混音。

测整体LUFS、LRA、采样峰值、真峰值，以及实际讲话的400ms短窗（每100ms取样）。正常讲话峰值主要−12至−6dBFS、常见靠近−6dBFS；最高采样峰值不超过−3dBFS。轻声、句尾和停顿可以更低，不能机械全部推高到同一电平。

默认至少6个可测讲话段，段落400ms分布的P20–P80响度差严格超过4LU，而且两端各至少2段时，作为明显不均的复核起点，再结合局部试听。少于6段如实报告样本量，不凑段数；它不是直接拉平全片的指令。整体LUFS与LRA只作描述，不设全片固定LUFS目标。

仅调整受影响的讲话，平滑衔接，保留句内语气和自然动态。正常音量不生成处理音频。调整后重测讲话分布、采样峰值及真峰值；生成的调整音频默认真峰值≤−3dBTP，同时核对同步和接缝听感。通过后继续5.5，听感疑点可并入后续复核。

## 本地入口

使用fine_edit.py sound-level --handoff … --snapshot … --review …，可选--config指定ffmpeg和测量超时。review提供binding、main_frames、tracks.A1的当前独立实音PCM及vad_report；复用audio-analysis生成的同一份A1 VAD，不为音量或两种颜色重复推理。FFmpeg测量input_*数据，输出丢弃，不生成处理后课程文件。

回执保留整体指标、每段400ms分布、剪点前后变化、PCM与VAD哈希。progress不能只凭actual_a1_measured和levels_verified两个勾选通过：必须提供sound_level_report。达到明显不均条件须有uneven_regions_auditioned及natural_dynamics_accepted或locally_adjusted_and_remeasured；已调整还须adjusted_distribution_remeasured、sync_verified、cut_joints_auditioned。正式A1实际听审与调整写回未由离线测试代替。
