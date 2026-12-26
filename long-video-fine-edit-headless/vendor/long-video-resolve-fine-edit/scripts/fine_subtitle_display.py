"""Duration-aware display timing, distinct from verified acoustic subtitle onsets."""
from dataclasses import replace
from fractions import Fraction
from hashlib import sha256

from course_plan import course_temporary_path, frame_cues, load, require, sha
from delivery_plan import adopt, bound_file, record
from subtitles import parse, serialize
from fine_subtitle_pauses import prepare_pause_evidence, sample_intervals, validate_intervals
from resolve_revision import digest

POLICY = 'display-v4-short-gap-2s'
POLICY_RULE = {'max_gap_ms':2000,'max_gap_inclusive':False,'keep_continuous_silence_ms':600,
               'next_onset':'unchanged','last_end':'unchanged','display_passes':1}


def time_display(raw, frames, rate, audio_duration_ms=None, protected_after=(), *,
                 silence_intervals_ms=None, pause_evidence=None, decisions=None):
    rate = Fraction(rate)
    require(type(frames) is int and frames > 0 and rate > 0, '回片帧数或帧率无效')
    limit = int(Fraction(frames * 1000, rate))
    if audio_duration_ms is not None:
        require(type(audio_duration_ms) is int and audio_duration_ms > 0, '回片音频长度无效')
        limit = min(limit,audio_duration_ms)
    if pause_evidence is None:
        silences = validate_intervals(silence_intervals_ms,audio_duration_ms or limit)
        units_per_ms = 1
    else:
        require(silence_intervals_ms is None, '字幕显示只能使用一份停顿证据')
        samples, units_per_ms = sample_intervals(pause_evidence, audio_duration_ms)
        # Integer units represent both the sample grid and SRT millisecond boundaries.
        silences = [(start*1000, end*1000) for start, end in samples]
    rows = parse(raw).cues  # Reject overlap; don't move the next verified acoustic onset.
    require(rows[-1].end <= limit, '声学字幕超出回片实际结束帧或已核实的音频时长')
    rendered = []
    for i,cue in enumerate(rows):
        end = cue.end
        silence = 0
        if i+1 < len(rows):
            next_start = rows[i+1].start
            gap = next_start - cue.end
            # The longest continuous silence inside this gap, not their total.
            left, right = cue.end*units_per_ms, next_start*units_per_ms
            silence = max((max(0,min(b,right)-max(a,left)) for a,b in silences),default=0)
            if cue.id in protected_after:
                reason = 'protected-insert-anchor'
            elif gap == 0:
                reason = 'already-contiguous'
            elif gap >= POLICY_RULE['max_gap_ms']:
                reason = 'long-gap-preserved'
            elif silence >= POLICY_RULE['keep_continuous_silence_ms']*units_per_ms:
                reason = 'real-pause-preserved'
            else:
                end = next_start
                reason = 'short-gap-joined'
        else:
            reason = 'last-end-preserved'
        rendered.append(replace(cue,end=end))
        if decisions is not None:
            decisions.append({'cue_id':cue.id,'raw_start_ms':cue.start,'raw_end_ms':cue.end,
                              'display_end_ms':end,'longest_gap_silence_ms':silence//units_per_ms,'reason':reason})
    output = serialize(rendered)
    # Check physical frames as well as SRT millisecond intervals.
    physical = frame_cues(parse(output).cues, rate, frames)
    require(all(b <= c for (_,b,_),(c,_,_) in zip(physical,physical[1:])), '字幕在 Resolve 帧网格上重叠')
    return output


def prepare_display(root, handoff):
    adopted = load(root/'alignment.json')
    require(adopted['handoff_id'] == handoff['handoff_id'], '对齐回执属于其他交接')
    policy = POLICY
    output = []
    for segment,aligned in zip(handoff['segments'],adopted['segments'],strict=True):
        ordinal = segment['ordinal']
        require(aligned['basis']['ordinal']==ordinal and aligned['basis']['video']==segment['video']
                and aligned['basis']['srt']==segment['srt'], '对齐回执串段')
        media = bound_file(segment['video'])
        acoustic = aligned.get('acoustic', aligned['aligned'])
        acoustic_path = bound_file(acoustic)
        require(not acoustic_path.name.startswith('display-') and
                (aligned.get('evidence',{}).get('display_policy_applied') is not True or 'acoustic' in aligned),
                '显示版不能再次作为原声学输入；先接回同版原声学字幕，不重跑声学模型')
        raw = acoustic_path.read_bytes()
        protected = set()
        groups=aligned.get('source_ids_by_sentence') or segment.get('source_ids_by_cue',{})
        for event in handoff.get('inserts',[]):
            if event['ordinal'] == ordinal:
                before = event['before']['cue_id']
                mapped = [key for key,ids in groups.items() if before in ids]
                require(len(mapped)==1,'中插前锚点无法映射到唯一字幕，不能安全补时')
                protected.update(mapped)
        folder = root/'align'/f'{ordinal:02d}'
        pause_path,pauses = prepare_pause_evidence(folder,segment['video'],aligned.get('evidence',{}))
        decisions = []
        display = time_display(raw,segment['video_frames'],segment['video_rate'],
                               pauses['audio_duration_ms'],protected,
                               pause_evidence=pauses,decisions=decisions)
        display_path = folder/f'{policy}-{sha256(display).hexdigest()}.srt'
        adopt(display_path,display)
        output.append({'ordinal':ordinal,'video':record(media,segment['video']['sha256']),
                       'acoustic':acoustic,'display':record(display_path),
                       'pause_evidence':record(pause_path),'decisions':decisions})
    result={'handoff_id':handoff['handoff_id'],'policy':policy,'rule':POLICY_RULE,
            'status':'provisional-display','segments':output}
    path = root/f'alignment-{policy}-{digest(result)}.json'
    adopt(path,result)
    return path


def publish_sentences(root, handoff, course, review_path):
    from fine_naming import return_stem
    review = load(review_path)
    require(review.get('handoff_id')==handoff['handoff_id'], '逐句确认与本轮交接不符')
    adopted = load(prepare_display(root,handoff))
    checks = review.get('segments')
    require(isinstance(checks,dict) and checks and set(checks) <= {str(s['ordinal']) for s in adopted['segments']},
            '逐句确认须按实际回片段编号登记')
    pending = []
    for item in adopted['segments']:
        key = str(item['ordinal'])
        if key not in checks:
            continue
        check = checks[key]
        require(isinstance(check,dict) and check.get('display_sha256')==item['display']['sha256'], f'第 {key} 段未绑定当前双语拍屏字幕')
        path = bound_file(item['display'])
        raw = path.read_bytes()
        cues = parse(raw).cues
        by_cue = check.get('cues',{})
        require(isinstance(by_cue,dict) and set(by_cue)=={c.id for c in cues},f'第 {key} 段并非逐条核准')
        for cue in cues:
            item_check = by_cue[cue.id]
            require(isinstance(item_check,dict) and item_check.get('one_sentence') is True and item_check.get('bilingual_match') is True
                    and isinstance(item_check.get('evidence'),str) and item_check['evidence'].strip(),
                    f'第 {key} 段字幕 {cue.id} 未证明是同一句双语，不发布逐句定稿')
        name = return_stem(course,handoff['language'],item['ordinal'],len(adopted['segments'])) + '-逐句双语定稿.srt'
        pending.append((course_temporary_path(course,'字幕','精剪拍屏字幕稿',name),raw))
    require(len({p for p,_ in pending})==len(pending), '回片视频同名，不能用同一路径发布两份逐句定稿')
    for path,raw in pending:
        require(not path.exists() or path.read_bytes()==raw, f'已有不同的逐句双语定稿，不覆盖：{path.name}')
    for path,raw in pending:
        adopt(path,raw)
    result = {'status':'published-sentence-display','handoff_id':handoff['handoff_id'],
              'review':record(review_path),'drafts':[record(p) for p,_ in pending]}
    adopt(root/f'sentence-publication-{sha(review_path)}.json',result)
    return result
