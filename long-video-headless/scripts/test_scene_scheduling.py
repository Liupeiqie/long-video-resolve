"""Offline scheduler and actual synthetic-frame detector regressions."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import copy
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from course_runner import Runner,SceneSlots,execute_courses
from course_workflow import profile
import scene_detection as scene


class SceneSchedulingTests(unittest.TestCase):
    def test_single_double_and_more_queue_weights(self):
        self.assertEqual(scene.worker_allocations(1,4),[4])
        self.assertEqual(scene.worker_allocations(2,4),[2,2])
        self.assertEqual(scene.worker_allocations(5,4),[2]*5)
        self.assertEqual(scene.worker_allocations(2,3),[2,1])
        self.assertEqual(scene.worker_allocations(2,2),[1,1])
        self.assertEqual(scene.worker_allocations(3,1),[1,1,1])

    def test_machine_and_config_limits_never_increase_default_budget(self):
        with patch('scene_detection.os.cpu_count',return_value=16):
            self.assertEqual(scene.worker_budget(),4)
            self.assertEqual(scene.worker_budget({'scene_scan_budget':3,'scene_scan_max_workers':2}),2)
            self.assertEqual(scene.worker_budget({'scene_scan_budget':8}),4)
        with patch('scene_detection.os.cpu_count',return_value=1):self.assertEqual(scene.worker_budget(),1)
        with self.assertRaises(ValueError):scene.worker_budget({'scene_scan_max_workers':0})

    def test_real_profile_uses_two_workers_per_course_and_one_four(self):
        with tempfile.TemporaryDirectory() as tmp,patch('scene_detection.os.cpu_count',return_value=8):
            course=Path(tmp)/'course.json';course.write_text(json.dumps({'content':'演讲', 'source':{'path':'synthetic.mov'}}))
            for n,expected in ((1,'4'),(2,'2'),(5,'2')):
                cfg=profile(course,'present',n);scan=cfg['stages'][0]
                self.assertEqual(scan['argv'][scan['argv'].index('--workers')+1],expected)
                self.assertEqual(scan['resource'],'scene-scan')
                ids={s['id']:s for s in cfg['stages']}
                self.assertIn('interpretation_evidence',ids['decisions']['needs'])
                self.assertIn('residual_evidence',ids['residual_review']['needs'])
            low=profile(course,'absent',2,{'scene_scan_max_workers':1})
            self.assertEqual(low['scene_process_budget'],1)

    def test_both_scan_phases_share_budget_and_more_courses_wait(self):
        for budget in (1,3,4):
            slots=SceneSlots(budget);lock=threading.Lock();active=0;peak=0;phases=[]
            def course(weight):
                nonlocal active,peak
                with slots.lease(weight):
                    for phase in ('initial','refine'):
                        with lock:active+=weight;peak=max(peak,active);phases.append(phase)
                        time.sleep(.005)
                        with lock:active-=weight
            with ThreadPoolExecutor(max_workers=5) as pool:list(pool.map(course,scene.worker_allocations(5,budget)))
            self.assertLessEqual(peak,budget);self.assertEqual(active,0);self.assertEqual(len(phases),10)

    def test_actual_stage_cache_ignores_worker_count_but_not_semantic_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);course=root/'course.json';course.write_text('{}')
            script=root/'fixture.py';script.write_text("import sys;from pathlib import Path;Path(sys.argv[1]).write_text('same verified scan')")
            cfg={'stages':[]};runner=Runner(course,cfg,root/'run',offline=True);runner.load_state();runner.binding={'source_sha256':'same'}
            step={'id':'scene_scan','kind':'analysis','resource':'scene-scan','argv':['{python}',str(script),'{run}/scan.json','--workers','1'],
                  'outputs':['{run}/scan.json'],'needs':[],'attempts':1}
            runner.scene_workers=1;runner.stage(step);before=runner.key(step)
            step['argv'][-1]='4';runner.scene_workers=4
            with patch('course_runner.subprocess.run',side_effect=AssertionError('must reuse valid report')):runner.stage(step)
            attempt=runner.state['stages']['scene_scan']['attempts'][-1]
            self.assertEqual(attempt['status'],'cache-hit');self.assertTrue(attempt['scene_scheduling']['cache_hit'])
            self.assertEqual(runner.key(step),before)
            changed=copy.deepcopy(step);changed['argv']+=['--block-seconds','300']
            self.assertNotEqual(runner.key(changed),before)

    def test_batch_sdk_writes_still_use_one_executor(self):
        lock=threading.Lock();active=0;peak=0
        def write():
            nonlocal active,peak
            with lock:active+=1;peak=max(peak,active)
            time.sleep(.005)
            with lock:active-=1
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);jobs=[]
            for n in range(5):
                job=SimpleNamespace(course=root/str(n),run=root/str(n),state_path=root/str(n)/'state.json',config={'scene_process_budget':4})
                def execute(files,sdk):sdk.submit(write).result();return {'status':'offline-verified'}
                job.execute=execute;jobs.append(job)
            result=execute_courses(jobs)
            self.assertEqual([r['status'] for r in result],['offline-verified']*5)
            self.assertEqual(peak,1);self.assertEqual([j.scene_workers for j in jobs],[2]*5)

    def test_scene_does_not_queue_behind_occupied_audio_file_slots(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);course=root/'course.json';course.write_text('{}')
            runner=Runner(course,{'stages':[]},root/'run',offline=True)
            occupied=threading.Event();release=threading.Event();scanning=threading.Event()
            def audio():occupied.set();release.wait(3)
            runner.stage=lambda step, submitted_at=None:scanning.set()
            step={'id':'scene_scan','kind':'analysis','resource':'scene-scan','needs':[]}
            with ThreadPoolExecutor(max_workers=1) as files,ThreadPoolExecutor(max_workers=1) as sdk, \
                    ThreadPoolExecutor(max_workers=1) as scans,ThreadPoolExecutor(max_workers=1) as control:
                files.submit(audio);self.assertTrue(occupied.wait(1));runner.scene_pool=scans
                result=control.submit(runner.advance,[step],files,sdk)
                try:self.assertTrue(scanning.wait(1),'scene must not wait for full-source audio analysis')
                finally:release.set()
                self.assertEqual(result.result(timeout=2),[])


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'local FFmpeg needed for synthetic fixture')
class DetectorOutputTests(unittest.TestCase):
    def test_workers_do_not_change_cut_frames_and_both_caches_reuse(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);video=root/'synthetic.mp4'
            colors=['black','white','red','white']
            command=['ffmpeg','-v','error','-nostdin']
            for color in colors:command+=['-f','lavfi','-i',f'color={color}:s=160x90:r=25:d=1']
            command+=['-filter_complex',''.join(f'[{i}:v]' for i in range(4))+'concat=n=4:v=1:a=0[v]',
                      '-map','[v]','-c:v','libx264','-pix_fmt','yuv420p',str(video)]
            subprocess.run(command,check=True,capture_output=True,timeout=30)
            source=scene.probe(video);one={};two={};cached={}
            a,cuts=scene.detect(source,1,1,root/'cache',timing=one)
            active=0;peaks={'initial':0,'refine':0};guard=threading.Lock();original=scene.ffmpeg
            def monitored(*args):
                nonlocal active
                phase='refine' if 'showinfo' in args[3] else 'initial'
                with guard:active+=1;peaks[phase]=max(peaks[phase],active)
                try:return original(*args)
                finally:
                    with guard:active-=1
            with patch('scene_detection.ffmpeg',side_effect=monitored):
                b,parallel=scene.detect(source,2,1,root/'parallel-cache',timing=two)
            four,four_cuts=scene.detect(source,4,1,root/'fresh-four-cache')
            self.assertEqual((a,cuts),(four,four_cuts))
            self.assertEqual(a,b);self.assertEqual(cuts,parallel)
            self.assertEqual([r['frame'] for r in cuts],[25,50,75])
            with patch('scene_detection.scan_block',side_effect=AssertionError('reuse initial cache')), \
                 patch('scene_detection.ffmpeg',side_effect=AssertionError('reuse refine cache')):
                c,reused=scene.detect(source,4,1,root/'cache',timing=cached)
            self.assertEqual((a,cuts),(c,reused));self.assertEqual(cached['initial_cache_hits'],4)
            self.assertEqual(cached['refine_cache_hits'],3)
            self.assertEqual(cached['initial_cache_misses']+cached['refine_cache_misses'],0)
            self.assertTrue(all(k in two for k in ('initial_seconds','refine_seconds','workers')))
            self.assertTrue(all(0<peak<=2 for peak in peaks.values()))


if __name__=='__main__':unittest.main()
