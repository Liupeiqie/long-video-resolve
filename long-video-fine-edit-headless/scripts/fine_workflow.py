"""Inspect the single-handoff workflow, diagnose one run, or run one synthetic case."""
import argparse
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import subprocess
import sys


@dataclass(frozen=True)
class Step:
    key: str
    task: str
    inputs: str
    outputs: str  # Required result keys, verified alongside the existing file receipts.
    worker: str
    judgment: str = ''  # Empty means deterministic.


STEPS = (
    Step('handoff_check', '核验交接', 'handoff、回片、原稿、课程帧率及辅助素材', 'media_grid', 'fine_probe.py'),
    Step('5.1_alignment', '冻结原稿并逐句对齐', '同版回片音轨、SRT、语种适配器配置', 'alignment display', 'fine_edit.py / fine_headless_integrity.py', '按原稿和本机声学证据核验对齐结果'),
    Step('5.1_subtitle_selection', '核验指定字幕（仅在指定时执行）', '批准的 SRT、5.1 对齐结果', 'segments policy', 'fine_headless.py'),
    Step('5.2_source_reference', '原片与回片源帧对应', '底板、锚点、原画及现场事件证据', 'reference', 'fine_source_reference.py', '确认事件类型和源帧映射'),
    Step('5.2_scene_scan', '扫描回片镜头', '回片、帧率、PySceneDetect', 'scene_reports', 'fine_edit.py / scene_detection.py'),
    Step('5.2_assembly', '组装过程轴与 5.4 对照轨', '对齐结果、镜头报告、源帧对应', 'snapshot process', 'fine_timeline.py', '复核有争议的镜头切点'),
    Step('5.7_restore', '5.5 前置恢复原声画中插并回读', '5.2 组装轴及已核定的现场事件映射', 'snapshot restore restored_audio', 'fine_finishing_headless.py', '核实现场内容与两端边界，念诵/原声中插强制声画同步恢复 V1+A1'),
    Step('5.2_silence_audio', '提取已含中插的过程轴音频', '回接后过程轴及 FFmpeg 配置', 'tracks', 'fine_media.py'),
    Step('5.5_5.6_silence', '标记、保护、人工审阅刀口对照轴并波纹删剪', 'A1/A2、粗剪字幕组、已回接中插、语音边界、字幕、现场事件、人工静音刀口审核回执', 'snapshot blue_plan', 'fine_speech_silence.py / fine_review_resolve.py', '听辨现场声及可疑声响，保留中插/念诵结束后紧接的静音；删静音前须先生成并经人工审阅【对齐与静音刀口对照】'),
    Step('5.8_cuts', '判定剪口', '恢复轴、短镜及前后声画', 'snapshot', 'fine_cut_evidence.py / fine_timeline.py', '逐项核对所有剪口候选的闪帧、跳切或保留依据'),
    Step('5.8_finishing', '补观众和处理淡化', '剪口决定、三号轴候选、现场声边界', 'snapshot', 'fine_finishing_headless.py', '确认遮挡、人物、掌声及可用画面'),
    Step('5.8_final_short_scan', '复扫短镜', '收尾轴、V3 覆盖范围、保留依据', 'scan prefilter', 'fine_headless.py', '核对未覆盖或新增的短镜'),
    Step('5.9_subtitle_timing', '核验字幕边缘', '收尾轴与字幕边缘候选', 'snapshot', 'fine_timeline.py', '逐项核对所有字幕边缘候选'),
    Step('5.9_final_caption_gaps', '闭合全部无保护字幕间隙并回读', '当前字幕、现场声范围、中插和保护证据', 'snapshot receipt', 'fine_caption_gaps.py', '核实需要留白的例外'),
    Step('5.10_a1_volume', '剪后逐段调音与复测', '最终剪口、A1、讲话轮次和现场声范围', 'snapshot sound_level volume_decision', 'fine_a1_leveling.py / fine_media.py', '试听剩余疑点及自然收声'),
    Step('5.11_5.12_overlays', '排飞标和双语字幕，检测首尾并规划画面淡化', '同版审定文案、类别、语种模板、当前轴', 'plan snapshot subtitle', 'fine_overlay.py / fine_caption_layout.py / fine_video_fades.py', '核实文案来源、类别及异常字形'),
    Step('pre_render_index', '绑定渲染前交接', '最终轴、SRT、飞标、A1 与各项回执', 'index', 'fine_headless.py'),
)


def ordered_steps(selected):
    return tuple(s for s in STEPS if selected or s.key != '5.1_subtitle_selection')


def check_result(step, result):
    if not isinstance(result, dict) or not result.get('files'):
        raise ValueError(f'{step.key}: 缺少可回读的 files')
    missing = [name for name in step.outputs.split() if result.get(name) is None]
    if missing:
        raise ValueError(f'{step.key}: 缺少输出 {", ".join(missing)}')


def describe_run(run, *, last_failure=False):
    state = json.loads((run / 'state.json').read_text(encoding='utf-8-sig'))
    invocation = (state.get('invocations') or [{}])[-1]
    trace_id = invocation.get('trace_id')
    stages = []
    for key, row in state.get('stages', {}).items():
        attempts = row.get('attempts') or []
        if attempts and attempts[-1].get('invocation_id') == trace_id:
            stages.append({'stage': key, 'status': attempts[-1]['status']})
    report = {'run': str(run.resolve()), 'handoff': state['binding'], 'status': state.get('status'),
            'stages_this_invocation': stages, 'pending': state.get('pending'),
            'failure': invocation.get('failure'), 'error': invocation.get('error'),
            'review_index': str(run / 'pre-render.json') if state.get('status') == 'pre-render-ready' else None}
    if last_failure:
        previous = next((i for i in reversed(state.get('invocations', [])) if i.get('status') == 'failed'), None)
        report['last_failure'] = None if previous is None else {
            'invocation': previous.get('trace_id'), 'failure': previous.get('failure'), 'error': previous.get('error')}
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('plan', help='Print fixed order, inputs, result keys, workers and evidence decisions')
    status = commands.add_parser('status', help='Inspect the latest invocation without modifying the run')
    status.add_argument('--run', type=Path, required=True)
    status.add_argument('--last-failure', action='store_true', help='Also report the most recent failed invocation')
    smoke = commands.add_parser('smoke', help='Run one 6-second, single-language test case')
    smoke.add_argument('--output', type=Path, help='Retain fixture and receipts in a NEW directory')
    args = parser.parse_args()
    if args.command == 'smoke':
        # The fixture launches bare ffmpeg. Use the same verified binaries and
        # dependency search path as environment_check, even in a fresh shell.
        from fine_runtime import media_subprocess_env, resolve_media_binary
        ff = resolve_media_binary('ffmpeg')
        fp = resolve_media_binary('ffprobe')
        env = media_subprocess_env(bin_path=ff) or os.environ.copy()
        env = {**os.environ, **env}
        env['PATH'] = os.pathsep.join([str(Path(ff).parent), str(Path(fp).parent), env.get('PATH', '')])
        env.pop('LV_SINGLE_WORKFLOW_FIXTURE', None)
        if args.output:
            folder = args.output.resolve()
            folder.mkdir(parents=True, exist_ok=False)
            env['LV_SINGLE_WORKFLOW_FIXTURE'] = str(folder)
        return subprocess.call([sys.executable, '-X', 'utf8', '-m', 'unittest', '-v',
                                'test_fine_headless.FineHeadlessTest.test_full_pipeline'],
                               cwd=Path(__file__).resolve().parent, env=env)
    result = ([asdict(step) for step in STEPS] if args.command == 'plan'
              else describe_run(args.run, last_failure=args.last_failure))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
