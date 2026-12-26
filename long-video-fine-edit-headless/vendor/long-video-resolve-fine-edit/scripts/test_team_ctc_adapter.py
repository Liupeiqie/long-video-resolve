"""Offline adapter contract tests; fixtures do not establish language accuracy."""
from copy import deepcopy
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from tempfile import TemporaryDirectory
import json
import hashlib
import wave

sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'long-video-resolve/scripts'))
import team_ctc_adapter as t
from fine_alignment_sample import validate_raw_contract,sample_alignment
from fine_subtitle_display import time_display
from subtitles import parse


class TeamCTCTests(unittest.TestCase):
    def fixtures(self):
        source='007\r\n00:00:09,000 --> 00:00:10,000\r\nӨглөөний мэнд.\r\n早上好。\r\n\r\n19\r\n00:00:20,000 --> 00:00:21,000\r\nСайн уу.\r\n你好。\r\n'
        display=source.replace('00:00:09,000 --> 00:00:10,000','00:00:01,000 --> 00:00:02,500').replace('00:00:20,000 --> 00:00:21,000','00:00:02,500 --> 00:00:04,000')
        audit={'input_timestamps_used':False,'reference_used':False,'display_policy':{'strategy':'gap-midpoint'},'audio_seconds':5,
               'cues':[{'index':7,'raw_start':1.0,'raw_end':2.0,'start':1.,'end':2.5},
                       {'index':19,'raw_start':3.,'raw_end':4.,'start':2.5,'end':4.}]}
        return source.encode(),display.encode(),audit

    def test_recovers_raw_and_keeps_ids_body_order_and_crlf(self):
        source,display,audit=self.fixtures();raw,rows=t.raw_srt(source,display,audit)
        self.assertTrue(raw.startswith(b'007\r\n'))
        self.assertEqual([r['cue_id'] for r in rows],['007','19'])
        self.assertEqual([(c.id,c.lines) for c in parse(raw).cues],[(c.id,c.lines) for c in parse(source).cues])
        self.assertEqual([(c.start,c.end) for c in parse(raw).cues],[(1000,2000),(3000,4000)])
        shown=parse(time_display(raw,5000,'1000',5000,silence_intervals_ms=[])).cues
        self.assertEqual([(c.start,c.end) for c in shown],[(1000,3000),(3000,4000)])

    def test_accepts_german_hold_to_next_start_display_policy(self):
        source,display,audit=self.fixtures()
        audit['display_policy']['strategy']='hold-to-next-start'
        raw,rows=t.raw_srt(source,display,audit)
        self.assertEqual([(c.start,c.end) for c in parse(raw).cues],[(1000,2000),(3000,4000)])
        self.assertEqual([r['cue_id'] for r in rows],['007','19'])

    def test_missing_raw_or_mismatched_display_is_rejected(self):
        source,display,audit=self.fixtures()
        for mutate in [lambda a:a['cues'][0].pop('raw_start'),
                       lambda a:a['cues'][1].update(index=20),
                       lambda a:a['cues'][1].update(start=2.4),
                       lambda a:a.update(reference_used=True),
                       lambda a:a['cues'][1].update(raw_start=1.9),
                       lambda a:a['display_policy'].update(strategy='unknown')]:
            changed=deepcopy(audit);mutate(changed)
            with self.assertRaises(ValueError):t.raw_srt(source,display,changed)
        with self.assertRaisesRegex(ValueError,'changed subtitle'):
            t.raw_srt(source,display.replace('你好。'.encode(),'另一句话。'.encode()),audit)

    def test_decimal_floor_has_no_float_one_millisecond_loss(self):
        self.assertEqual(t.milliseconds(1.001),1001)
        for bad in [float('nan'),float('inf'),-1,True]:
            with self.assertRaises(ValueError):t.milliseconds(bad)

    def test_adoption_requires_raw_report_bound_to_actual_srt(self):
        source,display,audit=self.fixtures();raw,rows=t.raw_srt(source,display,audit)
        import hashlib
        report={'output_timing':'raw-acoustic','display_policy_applied':False,
                'aligned_sha256':hashlib.sha256(raw).hexdigest(),'raw_intervals':rows,
                'raw_timing_provenance':{'fields':['raw_start','raw_end']},'team_audit':audit}
        config={'output_timing':'raw-acoustic'}
        validate_raw_contract(config,report,raw)
        with self.assertRaisesRegex(ValueError,'重复留缝'):validate_raw_contract(config,report,display)
        report['raw_intervals'][1]['start_ms']=2500
        with self.assertRaisesRegex(ValueError,'编号或时间'):validate_raw_contract(config,report,raw)

    def test_successful_machine_run_without_reference_never_promotes_registry(self):
        source,display,audit=self.fixtures();raw,intervals=t.raw_srt(source,display,audit)
        with TemporaryDirectory() as tmp:
            root=Path(tmp);media=root/'sample.wav';media.write_bytes(b'fixture')
            target=root/'source.srt';target.write_bytes(source)
            config=root/'config.json'
            config.write_text(json.dumps({'language_code':'mn','method':'acoustic','output_timing':'raw-acoustic',
             'argv':[sys.executable,'fixture','--aligned','{aligned}','--report','{report}','--audio','{audio}','--target','{target}']}))
            record=lambda p:{'path':str(p),'sha256':t.sha(p)}
            registry=root/'registry.json';registry.write_text(json.dumps({'schema':1,'languages':{'mn':{
                'status':'pending','config':record(config),'installation':{}}}}))
            before=registry.read_bytes()
            manifest=root/'sample.json';manifest.write_text(json.dumps({'schema':1,'language_code':'mn',
                'media':record(media),'srt':record(target)}))
            output=root/'output'
            def fake(command,*args,**kwargs):
                if command[0]=='ffmpeg':
                    with wave.open(command[-1],'wb') as w:
                        w.setnchannels(1);w.setsampwidth(2);w.setframerate(16000);w.writeframes(bytes(16000*2*5))
                    return
                value=lambda flag:Path(command[command.index(flag)+1])
                value('--aligned').write_bytes(raw)
                points={k:{'cue_id':ident,'matched':True,'evidence':'synthetic test fixture'}
                        for k,ident in [('head','007'),('middle','19'),('tail','19')]}
                t.write(value('--report'),{'audio_sha256':t.sha(value('--audio')),'target_sha256':t.sha(value('--target')),
                    'aligned_sha256':hashlib.sha256(raw).hexdigest(),'output_timing':'raw-acoustic',
                    'display_policy_applied':False,'raw_intervals':intervals,'team_audit':audit,
                    'raw_timing_provenance':{'fields':['raw_start','raw_end']},'checkpoints':points})
            with patch('fine_edit.run_alignment_tool',side_effect=fake):
                result=sample_alignment(manifest,output,registry)
            self.assertTrue(result['unified_entry_ran'])
            self.assertTrue(result['acoustic_checkpoints_passed'])
            self.assertFalse(result['unified_entry_test_passed'])
            self.assertEqual(result['status'],'pending-no-independent-reference')
            self.assertEqual(result['display_passes'],1)
            self.assertEqual(before,registry.read_bytes())


if __name__=='__main__':unittest.main()
