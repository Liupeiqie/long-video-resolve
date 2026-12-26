"""Re-link a copied OTIO to identical source data on another disk or machine."""
import argparse
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import os

import opentimelineio as otio

from course_plan import load, require, sha
from headless_timeline import read_snapshot
from resolve_revision import fingerprint,source_identity
from course_workflow import write


def relink(timeline,snapshot,source,source_sha,output,caption=None,caption_sha=None,*,resolve_compatible=False):
    from headless_timeline import export_resolve_compatible
    before=load(snapshot);require(before['fingerprint']==fingerprint(before),'Old timeline snapshot invalid')
    require(not output.exists(),'Choose a new timeline output path')
    require(sha(source)==source_sha and len(before['sources'])==1,'Source full SHA256 differs or timeline has multiple sources')
    old_source=next(iter(before['sources']));source=str(source.resolve(strict=True))
    t=otio.adapters.read_from_file(str(timeline));metadata=t.metadata['rc16']
    require(metadata['timeline_id']==before['timeline_id'] and metadata['project_id']==before['project_id'],'Timeline identity differs')
    for clip in t.find_clips():
        require(clip.media_reference.target_url==old_source,'Unexpected original media reference')
        clip.media_reference.target_url=source
    expected=deepcopy(before);expected['timeline_id']=str(output.resolve());expected['sources']={source:source_identity(source)}
    for kind in ('video','audio'):
        for row in expected['tracks'][kind]:row['path']=source
    if before['track_meta']['subtitle']:
        require(caption is not None and caption_sha and sha(caption)==caption_sha,'Relinked caption content must match its original SHA256')
        metadata['caption']=str(caption.resolve(strict=True))
    metadata['timeline_id']=expected['timeline_id'];expected['fingerprint']=fingerprint(expected)
    output.parent.mkdir(parents=True,exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as tmp:
        p=Path(tmp)/output.name;otio.adapters.write_to_file(t,str(p));actual=read_snapshot(p)
        require(actual['fingerprint']==expected['fingerprint'],'Relinked frames, tracks, captions or markers differ')
        os.replace(p,output)
    actual=read_snapshot(output);snap_out=output.with_suffix('.snapshot.json');write(snap_out,actual)
    result={'status':'relinked','timeline':str(output),'source_sha256':source_sha,'fingerprint':actual['fingerprint']}
    if resolve_compatible:
        resolve_out=output.with_name(output.stem+'.resolve.otio')
        exported=export_resolve_compatible(output,snap_out,resolve_out,caption_path=caption)
        result['resolve_compatible']=exported
    return result


def main():
    p=argparse.ArgumentParser(description=__doc__)
    for k in ('timeline','snapshot','source','output'):p.add_argument('--'+k,type=Path,required=True)
    p.add_argument('--source-sha256',required=True);p.add_argument('--caption',type=Path);p.add_argument('--caption-sha256')
    p.add_argument('--resolve-compatible',action='store_true',
                   help='Also export a DaVinci Resolve-compatible read-only .resolve.otio review copy with file:// URIs, TC available_range & marker comments')
    a=p.parse_args();print(json.dumps(relink(a.timeline,a.snapshot,a.source,a.source_sha256,a.output,a.caption,a.caption_sha256,
                                             resolve_compatible=a.resolve_compatible),ensure_ascii=False))


if __name__=='__main__':main()
