import tempfile
import unittest
from pathlib import Path
import sys
import math
import struct
import subprocess
import wave
from unittest.mock import patch

FINE = Path(__file__).resolve().parent
sys.path[:0]=[str(FINE),str(FINE.parents[1]/'long-video-resolve'/'scripts')]
from delivery_plan import adopt, record
from fine_subtitle_display import POLICY, prepare_display, publish_sentences, time_display
from fine_subtitle_pauses import detect_pauses, prepare_pause_evidence
from subtitles import Cue, parse, serialize


class Display(unittest.TestCase):
    def test_short_gap_silence_boundaries_and_unchanged_tail(self):
        for gap,silences,joined in [(0,[],False),(800,[],True),(801,[],True),
                                    (1999,[],True),(2000,[],False),(2001,[],False),
                                    (800,[[1000,1599]],True),(800,[[1000,1600]],False),
                                    (800,[[900,1600]],False),
                                    (800,[[1000,1350],[1450,1800]],True),
                                    (1999,[[1000,1599]],True),(1999,[[1000,1600]],False)]:
            with self.subTest(gap=gap,silences=silences):
                rows=[Cue('007',100,1000,('x','中')),Cue('19',1000+gap,4000,('y','文'))]
                raw=serialize(rows);decisions=[]
                shown=parse(time_display(raw,250,25,silence_intervals_ms=silences,decisions=decisions)).cues
                self.assertEqual([(c.id,c.start,c.lines) for c in shown],[(c.id,c.start,c.lines) for c in rows])
                self.assertEqual([c.end for c in shown],[1000+gap if joined else 1000,4000])
                self.assertEqual(decisions[-1]['reason'],'last-end-preserved')

    def test_missing_evidence_overlap_bounds_and_insert_protection(self):
        source=serialize([Cue('1',100,1000,('x',)),Cue('2',1500,2000,('y',))])
        with self.assertRaisesRegex(ValueError,'静音区间证据'):
            time_display(source,250,25)
        shown=parse(time_display(source,250,25,protected_after={'1'},silence_intervals_ms=[])).cues
        self.assertEqual(shown[0].end,1000)
        with self.assertRaisesRegex(ValueError,'重叠'):
            time_display(serialize([Cue('1',0,1000,('x',)),Cue('2',990,2000,('y',))]),250,25,silence_intervals_ms=[])
        with self.assertRaisesRegex(ValueError,'结束帧'):
            time_display(source,49,25,silence_intervals_ms=[])
        with self.assertRaisesRegex(ValueError,'区间无效'):
            time_display(source,250,25,silence_intervals_ms=[[1000,1600],[1500,1800]])

    def make_audio(self,path,silent=False):
        samples=[0 if silent or 16000 <= i < 25600 else round(12000*math.sin(i*2*math.pi*440/16000))
                 for i in range(51200)]
        with wave.open(str(path),'wb') as stream:
            stream.setparams((1,2,16000,0,'NONE','not compressed'))
            stream.writeframes(struct.pack('<'+'h'*len(samples),*samples))

    def test_real_detector_interior_tail_and_no_silence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);audio=root/'test.wav';self.make_audio(audio)
            measured=detect_pauses(audio,root/'detector.log')
            self.assertEqual(measured['silence_intervals_samples'],[[16000,25601]])
            self.make_audio(audio,silent=True)
            self.assertEqual(detect_pauses(audio,root/'tail.log')['silence_intervals_samples'],[[0,51200]])
            with wave.open(str(audio),'wb') as stream:
                stream.setparams((1,2,16000,0,'NONE','not compressed'))
                stream.writeframes(struct.pack('<'+'h'*16000,*[12000 if i%2 else -12000 for i in range(16000)]))
            self.assertEqual(detect_pauses(audio,root/'none.log')['silence_intervals_samples'],[])

    def test_final_srt_uses_longest_pause_at_sample_precision(self):
        raw = serialize([Cue('1',100,400,('x',)),Cue('2',1600,2000,('y',))])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio = root/'test.wav'
            for lengths, expected_end in [((6400,6400),1600), ((9599,),1600), ((9600,),400)]:
                with self.subTest(lengths=lengths):
                    signal = struct.pack('<h', 16000)
                    # Start between millisecond boundaries, with one non-silent
                    # sample between pauses.
                    samples = signal*9601
                    samples += signal.join(b'\x00\x00'*size for size in lengths)
                    samples += signal*(48000-len(samples)//2)
                    with wave.open(str(audio),'wb') as stream:
                        stream.setparams((1,2,16000,0,'NONE','not compressed'))
                        stream.writeframes(samples)
                    evidence = detect_pauses(audio,root/'detector.log')
                    self.assertEqual(len(evidence['silence_intervals_samples']),len(lengths))
                    output = time_display(raw,150,50,3000,pause_evidence=evidence)
                    self.assertEqual([cue.end for cue in parse(output).cues],[expected_end,2000])

    def test_distinct_pauses_can_overlap_at_millisecond_precision(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio, log = root/'test.wav', root/'detector.log'
            self.make_audio(audio)
            prefix = b'Output #0\nsilence_start: 1e-4\nsilence_end: 0.9005 | silence_duration: 0.9004\n'

            def detector(second_start):
                def run(*args, stdout, **kwargs):
                    stdout.write(prefix + b'silence_start: ' + second_start
                                 + b'\nsilence_end: 1.6005 | silence_duration: 0.7\naudio:0KiB\n')
                return run

            with patch('fine_subtitle_pauses.subprocess.run', side_effect=detector(b'0.900562')):
                self.assertEqual(detect_pauses(audio, log)['silence_intervals_samples'],
                                 [[2, 14408], [14409, 25608]])
            with patch('fine_subtitle_pauses.subprocess.run', side_effect=detector(b'0.9004')):
                with self.assertRaisesRegex(ValueError, '重叠'):
                    detect_pauses(audio, log)

    def test_legacy_reuse_and_honest_publish(self):
        with tempfile.TemporaryDirectory() as tmp:
            work=Path(tmp)
            srt=work/'existing.srt'; srt.write_bytes(serialize([Cue('1',120,1000,('x','文字'))]))
            video=work/'legacy.wav'; self.make_audio(video)
            canonical=work/'original-aligner.wav'
            subprocess.run(['ffmpeg','-nostdin','-v','error','-i',str(video),'-map','0:a:0','-vn',
                            '-ac','1','-ar','16000','-c:a','pcm_s16le',str(canonical)],check=True,timeout=30)
            vr,sr=record(video),record(srt)
            from course_plan import sha
            old_evidence={'audio_sha256':sha(canonical),'audio_duration_ms':3200}
            adopted={'handoff_id':'id','segments':[{'basis':{'ordinal':1,'video':vr,'srt':sr},'aligned':sr,
                                                   'evidence':old_evidence}]}
            handoff={'handoff_id':'id','language':'蒙语','segments':[{'ordinal':1,'video':vr,'srt':sr,
                      'video_frames':80,'video_rate':'25'}]}
            adopt(work/'alignment.json',adopted)
            legacy = work/'align'/'01'/f"subtitle-pauses-v1-{vr['sha256'][:16]}-{old_evidence['audio_sha256'][:16]}.json"
            adopt(legacy, {'schema':1,'silence_intervals_ms':[[900,1800]]})
            path=prepare_display(work,handoff)
            from course_plan import load
            receipt=load(path)
            self.assertIn('subtitle-pauses-v2-',receipt['segments'][0]['pause_evidence']['path'])
            self.assertEqual(load(legacy),{'schema':1,'silence_intervals_ms':[[900,1800]]})
            self.assertEqual(receipt['policy'],POLICY)
            self.assertEqual(parse(Path(receipt['segments'][0]['display']['path']).read_bytes()).cues[-1].end,1000)
            with patch('fine_edit.run_alignment_tool',side_effect=AssertionError('must reuse pause evidence')):
                self.assertEqual(prepare_display(work,handoff),path)
            self.assertEqual(load(work/'alignment.json'),adopted)
            self.assertEqual(record(srt),sr)
            review={'handoff_id':'id','segments':{'1':{'display_sha256':receipt['segments'][0]['display']['sha256'],
                      'cues':{'1':{'one_sentence':False,'bilingual_match':True,'evidence':'checked'}}}}}
            evidence=work/'review.json'; adopt(evidence,review)
            course={'root':str(work),'course':'课程【标题】','content':'演讲'}
            with self.assertRaisesRegex(ValueError,'不发布'):
                publish_sentences(work,handoff,course,evidence)
            self.assertFalse((work/'临时').exists())
            review['segments']['1']['cues']['1']['one_sentence']=True
            evidence2=work/'review-ok.json'; adopt(evidence2,review)
            result=publish_sentences(work,handoff,course,evidence2)
            dest=Path(result['drafts'][0]['path'])
            self.assertEqual(dest.parent,work.resolve()/'临时'/'字幕'/'精剪拍屏字幕稿')
            self.assertTrue(dest.name.endswith('-逐句双语定稿.srt'))
            self.assertNotIn('legacy',dest.name)
            self.assertEqual(dest.read_bytes(),Path(receipt['segments'][0]['display']['path']).read_bytes())
            with self.assertRaisesRegex(ValueError,'哈希或音频时长'):
                prepare_pause_evidence(work/'missing',vr,{})
            with self.assertRaisesRegex(ValueError,'哈希不同'):
                prepare_pause_evidence(work/'mismatch',vr,dict(old_evidence,audio_sha256='0'*64))
