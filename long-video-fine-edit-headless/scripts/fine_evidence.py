"""Extract actual local picture and isolated audio for a frame-bounded review."""
from argparse import ArgumentParser
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import json

from fine_runtime import Runtime, require, load, fingerprint, obs, bound_file, wait_for_lock
from fine_timeline import rate_of, rebind, PROVENANCE
from fine_media import cached_media, render_master, render_pcm


def render_picture(runtime, master, picture):
    renderer = runtime.render_environment
    options = ['-map', '0:v:0', '-an', '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '18']
    basis = obs.digest([runtime.ref(master)['sha256'], renderer, options])
    receipt = picture.with_suffix('.receipt.json')
    existing = cached_media(receipt, 'picture', picture, basis=basis)
    if existing:
        return existing['picture']
    with TemporaryDirectory(dir=picture.parent) as temporary:
        staged = Path(temporary) / picture.name
        runtime.command([renderer['ffmpeg']['path'], '-nostdin', '-v', 'error', '-y',
                         '-i', master, *options, staged])
        staged.replace(picture)
    ref = runtime.ref(picture)
    obs.atomic(receipt, {'basis': basis, 'picture': ref})
    return ref


def extract(snapshot_path, start, end, output):
    raw = snapshot_path.read_bytes()
    snapshot = json.loads(raw.decode('utf-8-sig'))
    snapshot_sha256 = sha256(raw).hexdigest()
    require(snapshot['fingerprint']==fingerprint(snapshot),'Evidence snapshot changed')
    require(0<=start<end<=snapshot['main_frames'],'Evidence range outside main timeline')
    clipped=deepcopy(snapshot)
    clipped.update(main_frames=end-start,end=end-start,markers={})
    for kind,rows in snapshot['tracks'].items():
        result=[]
        for row in rows:
            a,b=max(start,row['start']),min(end,row['end'])
            if a>=b or row['track']>(3 if kind=='video' else 2):
                continue
            require(not any(row.get(k) for k in ('fade_in_frames','fade_out_frames')) or
                    (a,b)==(row['start'],row['end']),
                    f'Evidence range must include the entire faded clip {row["start"]}:{row["end"]}')
            copy={**row,'start':a-start,'end':b-start}
            if kind!='subtitle':
                copy['src']=row['src']+a-row['start']
            result.append(copy)
        clipped['tracks'][kind]=result
    clipped=rebind(clipped)
    output = obs.io_path(output.absolute())
    output.mkdir(parents=True, exist_ok=True)
    with wait_for_lock(output / '.evidence.lock'):
        runtime = Runtime(output, {'snapshot': snapshot_sha256, 'range': [start, end]})
        source_snapshot = runtime.ref(snapshot_path)
        require(source_snapshot['sha256'] == snapshot_sha256, 'Evidence snapshot changed')
        master = render_master(runtime, clipped)
        picture = render_picture(runtime, master, output / 'picture.mp4')
        a1 = render_pcm(runtime, clipped, 1, output / 'A1.wav')
        a2 = render_pcm(runtime, clipped, 2, output / 'A2.wav')
        require(runtime.ref(snapshot_path)['sha256'] == snapshot_sha256, 'Evidence snapshot changed')
        data = {'source_snapshot': source_snapshot, 'timeline_frames': [start,end],
                'rate': str(rate_of(snapshot)), 'picture': picture, 'A1': a1, 'A2': a2,
                'main_frames': end-start}
        obs.atomic(output / 'evidence.json', data)
    return data


def analyze_cleanup(input_path, handoff_path, config_path, output, ranges):
    from fine_audio_analysis import analyze
    from fine_edit import read_handoff
    handoff, _ = read_handoff(handoff_path)
    review = load(input_path)
    if ranges:
        start,end = review['main_frames']
        require(all(start<=a<b<=end for a,b in ranges),'Analysis range outside main timeline')
        review['analysis_regions'] = ranges
    snapshot = load(bound_file(review['snapshot']))
    result = analyze(output,handoff,snapshot,review,load(config_path),provenance=PROVENANCE)
    obs.atomic(output/'audio-analysis.json',result)
    return {'audio_analysis':str(output/'audio-analysis.json'),'status':result['status']}


if __name__=='__main__':
    p=ArgumentParser(description=__doc__)
    p.add_argument('--run',type=Path)
    p.add_argument('--snapshot',type=Path)
    p.add_argument('--range',type=int,nargs=2,action='append')
    p.add_argument('--cleanup-input',type=Path)
    p.add_argument('--handoff',type=Path)
    p.add_argument('--audio-analysis-config',type=Path)
    p.add_argument('--output',type=Path,required=True)
    args=p.parse_args()
    if args.cleanup_input:
        require(args.handoff and args.audio_analysis_config and not args.snapshot,
                'Local audio analysis needs --cleanup-input, --handoff and --audio-analysis-config')
        action = lambda: analyze_cleanup(args.cleanup_input,args.handoff,args.audio_analysis_config,args.output,args.range)
    else:
        require(args.snapshot and args.range and len(args.range)==1,'Picture evidence needs --snapshot and one --range')
        action = lambda: extract(args.snapshot,*args.range[0],args.output)
    result = obs.traced_cli(action, 'fine_evidence.py')
    print(json.dumps(result,ensure_ascii=False))
