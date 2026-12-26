"""Version-bound local content decisions, independent of absolute noise energy."""
from delivery_plan import load, bound_file
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'long-video-resolve'/'scripts'))
from course_plan import require

POLICY = 'fine-empty-content-v1'
EMPTY_AUDIO = {'silence', 'background-only', 'breath-only'}
CHECKS = ('effective_speech_absent', 'required_sound_absent', 'required_picture_absent',
          'target_content_complete', 'speech_edges_safe', 'tail_margin_reviewed', 'subtitle_edges_checked')


def checked_decisions(review, binding, source_reference):
    """A VAD hit, model execution or absent ASR text alone never grants deletion."""
    rows = review.get('empty_content', [])
    require(isinstance(rows, list), '无效内容清单须为数组')
    decisions = {}
    for ref in rows:
        proof = load(bound_file(ref))
        frames = proof.get('frames')
        require(proof.get('policy') == POLICY and proof.get('binding') == binding
                and proof.get('source_reference') == source_reference
                and proof.get('tracks') == {k: v['pcm'] for k, v in review['tracks'].items()},
                '无效内容证据未绑定当前回片、原画、轨道或修订')
        require(isinstance(frames, list) and len(frames) == 2
                and all(type(x) is int for x in frames) and frames[0] < frames[1], '无效内容缺整数半开帧')
        require(proof.get('audio_class') in EMPTY_AUDIO and all(proof.get(k) is True for k in CHECKS)
                and proof.get('method') in {'local-agent-av-review', 'human-local-av-review', 'verified-local-classifier-and-av-review'}
                and all(isinstance(proof.get(k), str) and proof[k].strip()
                        for k in ('audio_evidence', 'picture_evidence', 'content_evidence', 'tail_evidence')),
                '缺讲话、呼吸或背景声的同版核查及必须保留画面核查；不能仅凭 VAD/ASR 放行')
        if proof['method'] == 'verified-local-classifier-and-av-review':
            analysis = load(bound_file(proof['classification']))
            require(analysis.get('status') == 'verified-local' and analysis.get('binding') == binding
                    and analysis.get('frames') == frames and analysis.get('audio_class') == proof['audio_class']
                    and analysis.get('speech_boundary_checked') is True,
                    '分类器未通过同版实际样例核验，不能冒充精度已通过')
        key = tuple(frames)
        require(key not in decisions, '无效内容范围重复登记')
        decisions[key] = {'proof': proof, 'record': ref}
    return decisions


def source_allows(source_check, decision):
    if source_check['status'] == 'confirmed-empty-wait':
        return True
    # Original Chinese may occupy more time; only its actual information, not its
    # old speech clock, is protected after complete target-language expression.
    kinds = {r['kind'] for r in source_check.get('contexts', [])}
    return (source_check['status'] == 'protected' and kinds <= {'waiting', 'speech'}
            and source_check.get('protected_events', []) == ['speech']
            and decision['proof'].get('source_content_represented') is True)
