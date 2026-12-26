#!/usr/bin/env python3
# coding: utf-8
"""Regression tests for batch_merge, bilingual SRT guard, handoff protected audio events,
setup_env HeyGen config, and heygen_api_upload v3 client.
"""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from batch_merge import discover_languages_from_dir, extract_target_only_srt
from heygen_api_upload import HeyGenApiError, HeyGenV3Client, execute_intent_upload
from heygen_return import extract_protected_audio_events
from heygen_upload import (REQUIRED_HEYGEN_PROOFREAD_SETTINGS, ledger, media_key,
                           onboarding_guide, plan_upload, proofread_contract)
import setup_env
from subtitles import Cue, parse, serialize


class _FakeHeyGenV3Client:
    def __init__(self, *, fail_on_proofread_once: bool = False, reject_video: bool = False):
        self.calls = []
        self.fail_on_proofread_once = fail_on_proofread_once
        self.reject_video = reject_video
        self._counter = 0

    def create_direct_upload(self, filename, content_type, size_bytes):
        self.calls.append(('create_direct_upload', filename, content_type, size_bytes))
        if self.reject_video and content_type.startswith('video/'):
            raise HeyGenApiError('create-direct-upload', 'File too large', http_status=413, body='{"error":"too_large"}')
        self._counter += 1
        aid = f'asset-{self._counter:03d}'
        return {
            'asset_id': aid,
            'upload_url': f'https://uploads.example.invalid/s3/{aid}',
            'upload_headers': {'x-amz-acl': 'private'},
        }

    def put_presigned_file(self, upload_url, file_path, upload_headers, *, content_type):
        self.calls.append(('put_presigned_file', upload_url, Path(file_path).name, content_type))
        return 200

    def complete_direct_upload(self, asset_id):
        self.calls.append(('complete_direct_upload', asset_id))
        return {'status': 'completed', 'asset_id': asset_id}

    def create_proofread(self, *, video_asset_id, srt_asset_id, output_language, title,
                         idempotency_key, speaker_num=None, folder_id=None):
        self.calls.append(('create_proofread', video_asset_id, srt_asset_id, output_language, idempotency_key))
        if self.fail_on_proofread_once:
            self.fail_on_proofread_once = False
            raise HeyGenApiError('create-proofread', 'Temporary 503', http_status=503, body='unavailable')
        return {
            'proofread_project_id': 'pr-999001',
            **proofread_contract(),
            'raw': {'data': {'proofread_ids': ['pr-999001']}},
            'request_payload': {
                'video': {'type': 'asset_id', 'asset_id': video_asset_id},
                'srt': {'type': 'asset_id', 'asset_id': srt_asset_id},
                'output_languages': [output_language],
                'mode': 'precision',
                'enable_video_stretching': False,
                'disable_music_track': True,
                'enable_speech_enhancement': False,
                'keep_the_same_format': True,
            },
        }


class BatchMergeAndHeyGenTests(unittest.TestCase):
    def test_onboarding_and_each_entry_doc_publish_full_contract_and_languages(self):
        guide=onboarding_guide()
        self.assertEqual(guide['proofread_settings'],REQUIRED_HEYGEN_PROOFREAD_SETTINGS)
        for key,want in REQUIRED_HEYGEN_PROOFREAD_SETTINGS.items():self.assertEqual(guide[key],want)
        text=' '.join(guide['steps'])
        self.assertIn('Precision',text);self.assertIn('Speed',text)
        from heygen_api_upload import DEFAULT_PLATFORM_LANGUAGES
        root=Path(__file__).resolve().parents[1]
        for rel in ('SKILL.md','references/business-rules.md','references/heygen-onboarding-and-upload.md'):
            doc=(root/rel).read_text()
            with self.subTest(doc=rel):
                for term in ('Precision','Speed','Dynamic Duration','Video Stretching','Speech Enhancement',
                             'Keep Background Sound','Music Track','Keep Same Quality & Format',
                             'Proofread before translate','同段合并纯中文 SRT'):
                    self.assertIn(term,doc)
                for field,want in REQUIRED_HEYGEN_PROOFREAD_SETTINGS.items():
                    self.assertIn(field+': '+json.dumps(want),doc)
                for language in set(DEFAULT_PLATFORM_LANGUAGES.values()):self.assertIn(language,doc)

    def upload_fixture(self, root):
        from delivery_plan import record
        course={'root':str(root),'course':'离线合同测试','content':'演讲'}
        course_path=root/'course.json';course_path.write_text(json.dumps(course))
        video=root/'01.mov';video.write_bytes(b'local synthetic video')
        srt=root/'zh.srt';srt.write_text('1\n00:00:00,000 --> 00:00:01,000\n你好。\n')
        result=plan_upload(course,{
            'binding':{},'shared_plan':{},'ordinal':1,'frames':[0,25],
            'account':'offline@test.invalid','workspace':'offline','route':'heygen-oauth-proofread',
            'video':record(video),'source_srt':record(srt),'source_merge':{},
            'language':'mn','team_version':'v1'})
        return course,course_path,Path(result['intent']['path'])

    def test_api_rejects_all_unsafe_missing_or_conflicting_intents_before_network(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);course,course_path,intent_path=self.upload_fixture(root)
            original=json.loads(intent_path.read_text())
            for field,want in REQUIRED_HEYGEN_PROOFREAD_SETTINGS.items():
                for state in ('flat','nested','missing','wrong-type'):
                    value=json.loads(json.dumps(original))
                    bad='speed' if field=='mode' else not want
                    if state=='flat':value[field]=bad
                    elif state=='nested':value['proofread_settings'][field]=bad
                    elif state=='wrong-type':value[field]='Precision' if field=='mode' else str(want).lower()
                    else:value.pop(field);value['proofread_settings'].pop(field)
                    intent_path.write_text(json.dumps(value));client=_FakeHeyGenV3Client()
                    with self.subTest(field=field,state=state),self.assertRaisesRegex(ValueError,field):
                        execute_intent_upload(course_path,intent_path,account='offline@test.invalid',client=client)
                    self.assertEqual(client.calls,[])
            self.assertFalse((intent_path.parent/'proofread.json').exists())

    def test_official_create_uses_contract_and_rejects_explicit_remote_conflicts(self):
        client=HeyGenV3Client('offline-test-key')
        args=dict(video_asset_id='v',srt_asset_id='s',output_language='Mongolian (Mongolia)',
                  title='offline',idempotency_key='offline-key')
        with patch.object(client,'_json_request',return_value={'data':{'proofread_ids':['p']}}) as request:
            result=client.create_proofread(**args)
        self.assertEqual(result['proofread_settings'],REQUIRED_HEYGEN_PROOFREAD_SETTINGS)
        self.assertEqual(request.call_args.args[1],'/v3/video-translations/proofreads')
        payload=request.call_args.args[2]
        for key in ('mode','enable_video_stretching','disable_music_track',
                    'enable_speech_enhancement','keep_the_same_format'):
            self.assertEqual(payload[key],REQUIRED_HEYGEN_PROOFREAD_SETTINGS[key])
        for key in ('generation_allowed','proofread_before_translate','keep_background_sound'):
            self.assertNotIn(key,payload) # local controls are encoded by endpoint/music flag
        for field,want in REQUIRED_HEYGEN_PROOFREAD_SETTINGS.items():
            bad='speed' if field=='mode' else not want
            with self.subTest(field=field),patch.object(client,'_json_request',return_value={
                    'data':{'proofread_ids':['p'],'proofread_settings':{field:bad}}}):
                with self.assertRaisesRegex(ValueError,field):client.create_proofread(**args)
        with patch.object(client,'_json_request') as request:
            with self.assertRaisesRegex(ValueError,'SRT'):client.create_proofread(**{**args,'srt_asset_id':None})
            request.assert_not_called()

    def test_registered_legacy_ledger_is_read_only_but_explicit_speed_is_blocked(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);course,course_path,intent_path=self.upload_fixture(root)
            intent=json.loads(intent_path.read_text());key=intent['media_key']
            for field in REQUIRED_HEYGEN_PROOFREAD_SETTINGS:
                if field not in ('keep_background_sound','generation_allowed'):intent.pop(field)
            intent.pop('proofread_settings');intent_path.write_text(json.dumps(intent))
            remote={key:intent[key] for key in ('media_key','account','workspace','video_sha256')}
            remote.update(asset_id='v',proofread_project_id='p',remote_verified=True,
                          keep_background_sound=False,evidence='historical readback')
            path=ledger(course,key)/'proofread.json';path.write_text(json.dumps(remote))
            original=path.read_bytes();client=_FakeHeyGenV3Client()
            result=execute_intent_upload(course_path,intent_path,account='offline@test.invalid',client=client)
            self.assertEqual(result['status'],'already-registered')
            self.assertEqual(path.read_bytes(),original);self.assertEqual(client.calls,[])
            path.write_text(json.dumps({**remote,'mode':'speed'}))
            with self.assertRaisesRegex(ValueError,'mode'):
                execute_intent_upload(course_path,intent_path,account='offline@test.invalid',client=client)
            self.assertEqual(client.calls,[])

    def test_interrupted_legacy_journal_requires_settings_without_duplicate_create(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);course,course_path,intent_path=self.upload_fixture(root)
            journal={'video_asset_id':'v','video_completed':True,'srt_asset_id':'s',
                     'srt_completed':True,'proofread_project_id':'p'}
            path=intent_path.parent/'api-upload-journal.json';path.write_text(json.dumps(journal))
            client=_FakeHeyGenV3Client()
            with self.assertRaisesRegex(ValueError,'mode'):
                execute_intent_upload(course_path,intent_path,account='offline@test.invalid',client=client)
            self.assertEqual(client.calls,[])
            self.assertFalse((intent_path.parent/'proofread.json').exists())

    def test_extract_target_only_srt_strips_bilingual_chinese_lines(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = [
                Cue('1', 0, 2000, ['可以 提问有时间吗']),
                Cue('2', 2000, 5000, ['上师您好 我有个问题']),
            ]
            bilingual_cues = [
                Cue('1', 0, 2000, ['Ja. Haben wir noch Zeit?', '可以 提问有时间吗']),
                Cue('2', 2000, 5000, ['Guten Tag, Lehrer.', '上师您好 我有个问题']),
            ]
            bi_path = root / '德语.srt'
            bi_path.write_bytes(serialize(bilingual_cues))
            out_path, stripped = extract_target_only_srt(bi_path, src, root / 'de-clean.srt')
            self.assertTrue(stripped)
            parsed = parse(out_path.read_bytes()).cues
            self.assertEqual([list(c.lines) for c in parsed], [['Ja. Haben wir noch Zeit?'], ['Guten Tag, Lehrer.']])

            # Pure target SRT stays untouched
            pure_path = root / 'de-pure.srt'
            pure_path.write_bytes(serialize([
                Cue('1', 0, 2000, ['Ja. Haben wir noch Zeit?']),
                Cue('2', 2000, 5000, ['Guten Tag, Lehrer.']),
            ]))
            out2, stripped2 = extract_target_only_srt(pure_path, src, root / 'de-clean2.srt')
            self.assertFalse(stripped2)
            self.assertEqual(out2, pure_path)

    def test_discover_languages_from_dir(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            for fn in ('德语.srt', '蒙古语.srt', 'he.srt', '泰米尔语.srt'):
                (d / fn).write_text('1\n00:00:00,000 --> 00:00:01,000\nhi\n', encoding='utf-8')
            found = discover_languages_from_dir(d)
            codes = {x['code'] for x in found}
            self.assertEqual(codes, {'de', 'mn', 'he', 'ta'})

    def test_extract_protected_audio_events_filters_gaps_and_maps_segments(self):
        anchors_snap = {
            'markers': {
                '100': {'color': 'Cyan', 'name': '开口前空档', 'note': 'pre_speech_gap', 'duration': 50},
                '500': {'color': 'Cyan', 'name': '藏文念诵', 'note': '不配音原声保护区', 'duration': 150},
                '2600': {'color': 'Cyan', 'name': '掌声', 'note': '现场鼓掌', 'duration': 100},
                '2800': {'color': 'Blue', 'name': '说话人切换', 'note': '堪布回答', 'duration': 1},
            }
        }
        base = {
            'rate': '50',
            'segments': [
                {'ordinal': 1, 'frames': [0, 2000]},
                {'ordinal': 2, 'frames': [2000, 4000]},
            ],
        }
        events = extract_protected_audio_events(anchors_snap, [], base)
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]['ordinal'], 1)
        self.assertEqual(events[0]['kind'], 'chanting')
        self.assertEqual(events[0]['protected_audio_kind'], 'tibetan-in-chinese-lecture')
        self.assertEqual(events[0]['segment_frames'], [500, 650])
        self.assertEqual(events[1]['ordinal'], 2)
        self.assertEqual(events[1]['kind'], 'applause')
        self.assertEqual(events[1]['segment_frames'], [600, 700])

    def test_setup_env_heygen_config_and_v3_upload_lifecycle(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            old_cfg_env = os.environ.get('LV_HEADLESS_HEYGEN_CONFIG')
            old_key_env = os.environ.get('HEYGEN_API_KEY')
            try:
                os.environ['LV_HEADLESS_HEYGEN_CONFIG'] = str(root / 'cfg' / 'heygen.json')
                os.environ.pop('HEYGEN_API_KEY', None)
                status0 = setup_env.check_heygen_config()
                self.assertFalse(status0['api_key_configured'])

                key_src = root / 'secret.txt'
                key_src.write_text('hg-test-secret-123\n', encoding='utf-8')
                # Write config directly through setup_env CLI helper logic
                kp = setup_env.heygen_key_path()
                kp.parent.mkdir(parents=True, exist_ok=True)
                kp.write_text('hg-test-secret-123\n', encoding='utf-8')
                os.chmod(kp, 0o600)
                setup_env.heygen_config_path().write_text(
                    json.dumps({'account': 'ops@test.invalid', 'workspace': 'ws-prod'}),
                    encoding='utf-8',
                )
                status1 = setup_env.check_heygen_config()
                self.assertTrue(status1['api_key_configured'])
                self.assertEqual(status1['account'], 'ops@test.invalid')

                # Prepare a schema-3 upload intent
                course = {'root': str(root / 'course'), 'content': '问答', 'course': '测试课程【测试】'}
                course_path = root / 'course.json'
                course_path.write_text(json.dumps(course, ensure_ascii=False), encoding='utf-8')
                video = root / 'seg01.mov'
                video.write_bytes(b'\x00\x00\x00\x14ftypqt  ' + b'A' * 1024)
                srt = root / 'zh01.srt'
                srt.write_text('1\n00:00:00,000 --> 00:00:02,000\n你好世界\n', encoding='utf-8')
                from delivery_plan import record
                payload = {
                    'binding': {'project': 'p', 'timeline_id': 't1'},
                    'shared_plan': {'path': str(root / 'sp.json'), 'sha256': 'a' * 64},
                    'ordinal': 1,
                    'frames': [0, 500],
                    'account': 'ops@test.invalid',
                    'workspace': 'ws-prod',
                    'route': 'heygen-oauth-proofread',
                    'video': record(video),
                    'source_srt': record(srt),
                    'source_merge': {'path': str(root / 'sm.json'), 'sha256': 'b' * 64},
                    'language': '蒙古语',
                    'team_version': 'v1',
                }
                planned = plan_upload(course, payload)
                intent_path = Path(planned['intent']['path'])

                # 1) Dry run executes zero network calls
                dry = execute_intent_upload(course_path, intent_path, account='ops@test.invalid', dry_run=True)
                self.assertEqual(dry['status'], 'dry-run-ready')
                self.assertFalse(dry['network_executed'])
                self.assertEqual(dry['platform_language'], 'Mongolian (Mongolia)')
                self.assertTrue(dry['proofread_settings']['disable_music_track'])
                self.assertEqual(dry['proofread_settings'],REQUIRED_HEYGEN_PROOFREAD_SETTINGS)
                self.assertEqual(json.loads(intent_path.read_text())['proofread_settings'],REQUIRED_HEYGEN_PROOFREAD_SETTINGS)

                # 2) Rejection writes rejection-diagnostics.json
                bad_client = _FakeHeyGenV3Client(reject_video=True)
                with self.assertRaises(HeyGenApiError):
                    execute_intent_upload(course_path, intent_path, account='ops@test.invalid', client=bad_client)
                folder = ledger(course, planned['media_key'])
                self.assertTrue((folder / 'rejection-diagnostics.json').is_file())

                # 3) Transient failure on create_proofread, then resume reuses completed video & srt asset IDs!
                flaky = _FakeHeyGenV3Client(fail_on_proofread_once=True)
                with self.assertRaises(HeyGenApiError):
                    execute_intent_upload(course_path, intent_path, account='ops@test.invalid', client=flaky)
                uploads_first = [c for c in flaky.calls if c[0] == 'put_presigned_file']
                self.assertEqual(len(uploads_first), 2)

                resumed = execute_intent_upload(course_path, intent_path, account='ops@test.invalid', client=flaky)
                self.assertEqual(resumed['status'], 'uploaded-and-registered')
                self.assertFalse(resumed['generation_started'])
                self.assertEqual(resumed['proofread_project_id'], 'pr-999001')
                for name in ('proofread.json','api-remote-receipt.json','api-upload-journal.json'):
                    saved=json.loads((folder/name).read_text())
                    self.assertEqual(saved['proofread_settings'],REQUIRED_HEYGEN_PROOFREAD_SETTINGS)
                    if name!='api-upload-journal.json':
                        for field,want in REQUIRED_HEYGEN_PROOFREAD_SETTINGS.items():self.assertEqual(saved[field],want)
                uploads_total = [c for c in flaky.calls if c[0] == 'put_presigned_file']
                self.assertEqual(len(uploads_total), 2)  # zero re-uploads!

                # 4) Calling again returns already-registered with zero network calls
                calls_before = len(flaky.calls)
                again = execute_intent_upload(course_path, intent_path, account='ops@test.invalid', client=flaky)
                self.assertEqual(again['status'], 'already-registered')
                self.assertFalse(again['network_executed'])
                self.assertEqual(len(flaky.calls), calls_before)
            finally:
                if old_cfg_env is None:
                    os.environ.pop('LV_HEADLESS_HEYGEN_CONFIG', None)
                else:
                    os.environ['LV_HEADLESS_HEYGEN_CONFIG'] = old_cfg_env
                if old_key_env is not None:
                    os.environ['HEYGEN_API_KEY'] = old_key_env


if __name__ == '__main__':
    unittest.main()
