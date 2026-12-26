"""Fine-edit must import and route handoffs without a sibling rough checkout."""
import json
from pathlib import Path
import subprocess
import sys
import unittest


class StandaloneContentContractTests(unittest.TestCase):
    def test_independent_vendor_import_and_speech_to_lecture_handoff(self):
        root = Path(__file__).resolve().parents[1]
        # -I removes PYTHONPATH, cwd and user-site influence. The guard makes a
        # sibling import an error even if a developer accidentally adds its path.
        program = r'''
import importlib, json, pathlib, sys
root = pathlib.Path(sys.argv[1])
sys.path[:0] = [
    str(root / 'scripts'),
    str(root / 'vendor/long-video-resolve/scripts'),
    str(root / 'vendor/long-video-resolve-fine-edit/scripts'),
]

class RejectSibling:
    def find_spec(self, fullname, path=None, target=None):
        assert not any('long-video-headless/scripts' in str(p) for p in sys.path), sys.path
        return None

sys.meta_path.insert(0, RejectSibling())
names = [
    'content_contract',
    'category_router',
    'frame_rates',
    'course_plan',
    'course_runner',
    'course_workflow',
    'resolve_course',
    'delivery_plan',
    'heygen_return',
    'workspace_guard',
    'fine_content_category',
]
for name in names:
    mod = importlib.import_module(name)
    assert pathlib.Path(mod.__file__).is_relative_to(root), (name, mod.__file__)

import content_contract as cc, fine_content_category as fc
assert fc.canonical('开示演讲') == 'lecture'
assert fc.canonical('讲座') == 'lecture'
assert fc.canonical('答疑') == 'qa'
assert fc.canonical('第3课') == 'course'
for sp in cc.ALL_SUBPROFILES:
    route = cc.build_content_route(video_subprofile=sp)
    handoff = {'content_route': route}
    expected = {'speech': 'lecture', 'course': 'course', 'qa': 'qa'}[route['video_category']]
    assert fc.resolve(handoff, required=True)['category'] == expected

bad = {'content_route': cc.build_content_route(video_subprofile='speech.solo_direct'), 'content': '问答'}
try:
    fc.resolve(bad, required=True)
except ValueError:
    pass
else:
    raise AssertionError('conflicting handoff was accepted')

print(json.dumps({'independent_imports': len(names), 'subclasses': len(cc.ALL_SUBPROFILES), 'speech_mapping': 'lecture'}))
'''
        result = subprocess.run([sys.executable, '-I', '-B', '-c', program, str(root)],
                                cwd=root, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)['subclasses'], 8)


if __name__ == '__main__':
    unittest.main()
