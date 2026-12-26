from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock,patch
from contextlib import nullcontext
import unittest
import json

import fine_cleanup_apply as w
import fine_silence as f
from test_fine_silence import fixture
from course_workflow import write
from resolve_revision import fingerprint
from delivery_plan import record


def setup(root, split=False):
    h,p,s,r=fixture(root)
    if split:
        for kind in ('video','audio'):
            rows=[]
            for c in s['tracks'][kind]:
                if c['start']!=1000 or c['end']!=1100:rows.append(c);continue
                for a,b in ((1000,1019),(1019,1027),(1027,1100)):
                    new={**c,'start':a,'end':b,'src':a-1000}
                    if 'audio_links' in c:new['audio_links']=[[a,b]]
                    rows.append(new)
            s['tracks'][kind]=rows
        s['fingerprint']=fingerprint(s);r['binding']['timeline_revision']=s['fingerprint']
    for name,data in (('process',p),('snapshot',s),('review',r)):write(root/(name+'.json'),data)
    plan=f.make_plan(h,p,s,r);plan['inputs']={k:record(root/(k+'.json')) for k in ('process','snapshot','review')}
    path=root/'plan.json';write(path,plan)
    approval=root/'approval.json';write(approval,{'purpose':'isolated-cleanup-test','approved':True,
        'project_id':'p','timeline_id':'t','plan_sha256':f.record(path)['sha256']})
    api=Mock();pm=api.GetProjectManager.return_value;project=pm.GetCurrentProject.return_value
    project.GetUniqueId.return_value='p';project.GetName.return_value='精剪测试_离线夹具'
    tl=project.GetCurrentTimeline.return_value;tl.GetUniqueId.return_value='t';pm.SaveProject.return_value=True
    def items(t,kind):
        rows=[]
        for row in s['tracks'][kind]:
            clip=Mock();clip.GetStart.return_value=row['start'];clip.GetEnd.return_value=row['end'];clip.GetFusionCompCount.return_value=0;clip.GetName.return_value=row.get('name','')
            rows.append((row['track'],clip))
        return rows
    def backup(path,*_):Path(path).write_bytes(b'synthetic backup');return True
    tl.Export.side_effect=backup;tl.DeleteClips.return_value=True
    return h,s,plan,path,approval,api,project,tl,items


class CleanupWriter(unittest.TestCase):
    def test_formal_project_and_partial_range_are_rejected_before_any_mutation(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);h,s,plan,path,approval,api,project,tl,items=setup(root)
            with patch.object(w,'sdk_lock',return_value=nullcontext()),patch.object(w,'sdk',return_value=api),\
                 patch.object(w,'collect',return_value=s),patch.object(w,'all_items',side_effect=items):
                project.GetName.return_value='正式课程'
                with self.assertRaisesRegex(ValueError,'不操作正式'):w.execute(root/'run',h,path,approval)
                project.GetName.return_value='精剪测试_离线'
                with self.assertRaisesRegex(ValueError,'精确拆夹'):w.execute(root/'run',h,path,approval)
            tl.Export.assert_not_called();tl.DeleteClips.assert_not_called()

    def test_exact_clips_require_actual_readback_and_reruns_do_not_delete_twice(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);h,s,plan,path,approval,api,project,tl,items=setup(root,split=True)
            after={**s,**plan['predicted']};after['fingerprint']=fingerprint(after)
            with patch.object(w,'sdk_lock',return_value=nullcontext()),patch.object(w,'sdk',return_value=api),\
                 patch.object(w,'collect',side_effect=[s,after,after,after]),patch.object(w,'all_items',side_effect=items):
                first=w.execute(root/'run',h,path,approval)
                again=w.execute(root/'run',h,path,approval)
            self.assertEqual(first,again);self.assertEqual(first['status'],'applied-sdk-readback')
            tl.DeleteClips.assert_called_once()

    def test_a_caption_or_marker_mismatch_never_becomes_success(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);h,s,plan,path,approval,api,project,tl,items=setup(root,split=True)
            after={**s,**plan['predicted']};after['markers']={};after['fingerprint']=fingerprint(after)
            with patch.object(w,'sdk_lock',return_value=nullcontext()),patch.object(w,'sdk',return_value=api),\
                 patch.object(w,'collect',side_effect=[s,after,after]),patch.object(w,'all_items',side_effect=items):
                with self.assertRaisesRegex(ValueError,'不符'):w.execute(root/'run',h,path,approval)
            saved=json.loads(next((root/'run').glob('apply-*.json')).read_text())
            self.assertEqual(saved['status'],'executing-readback-required')
