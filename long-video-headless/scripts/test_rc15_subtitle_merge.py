from pathlib import Path
from fractions import Fraction
import json
import tempfile
import unittest

from borrow_timing import planned_rate_windows
from course_plan import sha
from delivery_plan import _borrow_guard, _grouping_speech
from merge_policy import language_policy, validate_sentence_groups
from subtitles import merge, parse, serialize, Cue, sha as content_sha, translate


class RC15SubtitleMergeTest(unittest.TestCase):
    def test_profiles_never_borrow_mongolian_defaults(self):
        self.assertEqual(language_policy('mn-MN')['rate'],750)
        self.assertEqual(language_policy('mn')['check_duration_ms'],120000)
        with self.assertRaisesRegex(ValueError,'该语种缺少'):
            language_policy('x-test')
        with self.assertRaisesRegex(ValueError,'固定使用'):
            language_policy('mn',{'rate':800})
        x=language_policy('x-test',dict(rate='55/2',counter='whitespace_words',rate_unit='words_per_minute',
            check_duration_ms=111,max_group_units=2,max_group_cues=3))
        self.assertEqual((x['rate'],x['check_duration_ms'],x['max_group_units'],x['max_group_cues']),('55/2',111,2,3))

    def test_sentence_is_one_group_with_all_source_fragments(self):
        lookup={k:None for k in ['a','b','c','d']}
        p={'a':'Q','b':'Q','c':'R'}
        validate_sentence_groups([{'cue_ids':['a','b']},{'cue_ids':['c']},{'cue_ids':['d']}],lookup,['a','b','c'],p)
        for partition in [[['a'],['b'],['c'],['d']],[['a','b','c'],['d']],[['a','b'],['c','d']]]:
            with self.assertRaisesRegex(ValueError,'须每个实质句'):
                validate_sentence_groups([{'cue_ids':k} for k in partition],lookup,['a','b','c'],p)
        with self.assertRaisesRegex(ValueError,'缺少经审核'):
            validate_sentence_groups([{'cue_ids':['a','b']}],lookup,['a','b'],{'a':'Q'})

    def test_gap_borrow_earlier_only_and_at_designated_seam(self):
        rows=[dict(cue_ids=['a'],start_ms=0,units=1,rate=60),
              dict(cue_ids=['b'],start_ms=2200,units=2,rate=60),
              dict(cue_ids=['c'],start_ms=4600,units=1,rate=60)]
        good={'2':{'start_ms':1900,'available_picture_ms':[1800,2200],'evidence':'local source audio and V1'}}
        calls=[]
        def safe(i,a,b,p):calls.append((i,a,b));return None
        starts,takes,alerts=planned_rate_windows(rows,{1:700},good,[],7000,safe)
        self.assertEqual((starts,calls,alerts),([0,1900,4600],[(1,1900,2200)],[]))
        self.assertEqual(takes[0]['from_ms'],2200)
        starts,takes,alerts=planned_rate_windows(rows,{1:700},{},[],7000,safe,auto=True)
        self.assertEqual((starts,alerts),([0,1900,4600],[]))
        calls.clear()
        starts,takes,alerts=planned_rate_windows(rows,{},good,[],7000,safe)
        self.assertEqual((starts,takes,alerts,calls),([0,2200,4600],[],[],[]))
        self.assertEqual(planned_rate_windows(rows,{1:700},{},[],7000,safe)[2][0]['code'],'borrow_missing')
        unsafe=planned_rate_windows(rows,{1:700},good,[],7000,lambda *a:'禁止借用观众')
        self.assertEqual(unsafe[2][0]['code'],'borrow_unsafe')
        self.assertEqual(unsafe[2][0]['timecode'],'00:00:02,200')
        later={'2':{'start_ms':2300,'available_picture_ms':[1800,2500],'evidence':'source'}}
        self.assertEqual(planned_rate_windows(rows,{1:700},later,[],7000,safe)[2][0]['code'],'borrow_invalid')

    def test_read_only_borrow_guard_actual_speaker_and_picture(self):
        with tempfile.TemporaryDirectory() as tmp:
            run=Path(tmp)
            course=run/'course.json'
            def dump(path, obj):path.write_text(json.dumps(obj))
            src=str((run/'source.mov').resolve())
            dump(course,{'source':{'frames':100,'path':src,'rate':'50'}})
            dump(run/'scenes.json', {'course_sha256':sha(course),'shots':[{'start':0,'end':100,'class':'lecturer'}]})
            dump(run/'speech.json', {'course_sha256':sha(course),'source_frames':100,
                                   'sample_rate':16000,'channels':{k:{'samples':32000,'interval_samples':[[0,32000]]}
                                                                 for k in ('mix','left','right')}})
            edit={'deleted':[],'retained':[[0,100,0,1]]}
            constraints={'picture_windows_by_role':{'lecturer':{'mode':'on_screen','evidence_ref':'q',
                           'allowed_ranges_ms':[[0,2000]],'forbidden_ranges_ms':[]}}}
            turns=[{'start':0,'end':100,'role_confirmed':True,'actual_speakers':['lecturer'],'action':'keep','purpose':'speech'}]
            rows=[{'role':'lecturer','cue_ids':['1']}]
            original={'track':1,'start':0,'end':100,'src':0,'path':src}
            snap={'tracks':{'video':[original],'audio':[original]}}
            def runcheck(prot=None,anchors=None):
                cb=_borrow_guard(run,course,edit,snap,Fraction(50),constraints,turns,
                                prot or {'points':set(),'regions':[]},rows,anchors or {})
                return cb(0,600,1000,{})
            self.assertIsNone(runcheck())
            snap['tracks']['audio']=[{**original,'path':'other'}]
            self.assertIn('同期音轨',runcheck())
            snap['tracks']['audio']=[original]
            turns[0]['protected']=True
            self.assertIn('保护',runcheck())
            turns[0]['protected']=False
            self.assertIn('锚点', runcheck({'points':{700}, 'regions':[]}))
            self.assertIn('保护', runcheck({'points':set(), 'regions':[(650,680)]}))
            self.assertIn('锚点', runcheck(anchors={'1':1000}))
            snap['tracks']['video']=[original,{'track':2,'start':32,'end':42}]
            self.assertIn('V2',runcheck())
            snap['tracks']['video']=[original]
            dump(run/'scenes.json', {'course_sha256':sha(course),'shots':[{'start':0,'end':100,'class':'insert'}]})
            self.assertIn('PPT',runcheck())
            dump(run/'scenes.json', {'course_sha256':sha(course),'shots':[{'start':0,'end':100,'class':'lecturer'}]})
            dump(run/'speech.json', {'course_sha256':sha(course),'source_frames':100,
                                   'sample_rate':16000,'channels':{k:{'samples':32000,'interval_samples':[[16100,32000]]}
                                                                 for k in ('mix','left','right')}})
            self.assertIn('静默',runcheck())

    def test_q_and_a_does_not_hide_two_real_roles_inside_one_cue(self):
        with tempfile.TemporaryDirectory() as tmp:
            r=Path(tmp)
            t=[{'start':0,'end':40,'action':'keep','actual_speakers':['host'],'role_confirmed':True},
               {'start':40,'end':100,'action':'keep','actual_speakers':['lecturer'],'role_confirmed':True}]
            (r/'scope.json').write_text(json.dumps({'turns':t}))
            with self.assertRaisesRegex(ValueError,'横跨两位'):
                _grouping_speech(r,{'deleted':[]},{},[Cue('1',650,1000,('追问和回答',))],
                                 {'1':'host'},{},Fraction(50))
            t[-1].update(interaction=True,purpose='response')
            (r/'scope.json').write_text(json.dumps({'turns':t}))
            _,ids=_grouping_speech(r,{'deleted':[]},{},[Cue('1',850,1000,('回答',))],
                                  {'1':'lecturer'},{},Fraction(50))
            self.assertEqual(ids,['1'])

    def test_non_mongolian_limits_and_no_cross_speaker(self):
        src=serialize([Cue('1',0,2000,('甲',)),Cue('2',2300,3600,('乙',))])
        out,l=translate(src,{'source_sha256':content_sha(src),'source_language':'zh','target_language':'x-test',
                            'translations':{'1':['bonjour là'],'2':['votre monde']}})
        raw=out['bilingual']
        config={'rate':120,'counter':'whitespace_words','rate_unit':'words_per_minute',
                'check_duration_ms':10000,'max_group_units':2}
        common={'source_sha256':content_sha(raw),'target_language':'x-test','mode':'inherit','layout':l['layout'],
                'language_policy':config,'groups':[{'cue_ids':['1'],'sentence_reviewed':True},
                  {'cue_ids':['2'],'sentence_reviewed':True}],
                'merge_constraints':{'speakers_by_cue':{'1':'lecturer','2':'host'},'protected_ranges_ms':[]}}
        good,audit=merge(raw,common)
        self.assertEqual([q.lines for q in parse(good).cues],[('bonjour là','甲'),('votre monde','乙')])
        self.assertEqual([q['units'] for q in audit['groups']],[2,2])
        with self.assertRaises(ValueError):
            merge(raw,{**common,'groups':[{'cue_ids':['1','2'],'sentence_reviewed':True}]})
        with self.assertRaisesRegex(ValueError,'每组计数'):
            merge(raw,{**common,'language_policy':{**config,'max_group_units':1}})


if __name__ == '__main__':
    unittest.main()
