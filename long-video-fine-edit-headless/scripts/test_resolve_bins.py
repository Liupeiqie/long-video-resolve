"""Unit tests for DaVinci Resolve Media Pool auto-hierarchy normalization."""
from unittest import TestCase

import fine_resolve_bins as bins


class FakeClip:
    def __init__(self, name, clip_type='视频 + 音频', file_path='', uid=None):
        self._name = name
        self._type = clip_type
        self._path = file_path
        self._uid = uid or f'uid-{id(self)}'

    def GetName(self):
        return self._name

    def GetUniqueId(self):
        return self._uid

    def GetClipProperty(self, key):
        if key == 'Type':
            return self._type
        if key == 'File Path':
            return self._path
        return ''


class FakeTimelineItem:
    def __init__(self, mpi):
        self._mpi = mpi

    def GetMediaPoolItem(self):
        return self._mpi


class FakeTimeline:
    def __init__(self, name, items_by_track=None):
        self._name = name
        self._tracks = items_by_track or {}

    def GetName(self):
        return self._name

    def GetTrackCount(self, ttype):
        tracks = self._tracks.get(ttype)
        return len(tracks) if tracks is not None else None

    def GetItemListInTrack(self, ttype, idx):
        tracks = self._tracks.get(ttype) or []
        return list(tracks[idx - 1]) if 1 <= idx <= len(tracks) else []


class FakeFolder:
    def __init__(self, name, parent=None):
        self._name = name
        self.parent = parent
        self.clips = []
        self.subfolders = []

    def GetName(self):
        return self._name

    def GetClipList(self):
        return list(self.clips)

    def GetSubFolderList(self):
        return list(self.subfolders)

    def add_clip(self, clip):
        self.clips.append(clip)
        return clip

    def add_sub(self, folder):
        folder.parent = self
        self.subfolders.append(folder)
        return folder


class FakeMediaPool:
    def __init__(self):
        self.root = FakeFolder('Master')
        self.current = self.root

    def GetRootFolder(self):
        return self.root

    def GetCurrentFolder(self):
        return self.current

    def SetCurrentFolder(self, folder):
        self.current = folder
        return True

    def AddSubFolder(self, parent, name):
        f = FakeFolder(name, parent=parent)
        parent.subfolders.append(f)
        return f

    def _find_clip_parent(self, target, folder=None):
        folder = folder or self.root
        if target in folder.clips:
            return folder
        for sf in folder.subfolders:
            hit = self._find_clip_parent(target, sf)
            if hit is not None:
                return hit
        return None

    def MoveClips(self, clips, target_folder):
        for clip in clips:
            src = self._find_clip_parent(clip)
            if src is None:
                return False
            src.clips.remove(clip)
            target_folder.clips.append(clip)
        return True

    def MoveFolders(self, folders, target_folder):
        for f in folders:
            if f.parent is None:
                return False
            f.parent.subfolders.remove(f)
            f.parent = target_folder
            target_folder.subfolders.append(f)
        return True

    def DeleteFolders(self, folders):
        for f in folders:
            if f.parent is None:
                return False
            f.parent.subfolders.remove(f)
            f.parent = None
        return True


class FakeProject:
    def __init__(self, pool, timelines=()):
        self._pool = pool
        self._timelines = list(timelines)

    def GetMediaPool(self):
        return self._pool

    def GetTimelineCount(self):
        return len(self._timelines)

    def GetTimelineByIndex(self, idx):
        return self._timelines[idx - 1]


class ResolveBinsTest(TestCase):
    def test_language_detection_ignores_workspace_ancestor_path(self):
        self.assertEqual(
            bins.detect_language_from_file_path(
                r'D:\pr_projects\资料组-印尼语\项目目录\2017.09.24. 课程\xx视频素材\课程-01_蒙语.mp4'
            ),
            '蒙古语',
        )
        self.assertIsNone(
            bins.detect_language_from_file_path(
                r'D:\pr_projects\资料组-印尼语\项目目录\2017.09.24. 课程\临时\课程-01.mov'
            )
        )
        self.assertEqual(
            bins.detect_language_from_file_path(
                r'D:\pr_projects\资料组-印尼语\项目目录\2017.09.24. 课程\临时\课程\fine-edit\泰米尔语\titles\corner.png'
            ),
            '泰米尔语',
        )
        self.assertEqual(
            bins.detect_language_from_timeline_name('【对齐与静音刀口对照·课程】_泰米尔语'),
            '泰米尔语',
        )
        self.assertEqual(
            bins.detect_language_from_timeline_name('全球 直播课程_蒙古语 过程'),
            '蒙古语',
        )
        self.assertIsNone(
            bins.detect_language_from_timeline_name('【粗剪·课程】全球 直播_印尼语')
        )

    def test_ensure_language_bins_creates_hierarchy_and_reuses_alias(self):
        pool = FakeMediaPool()
        lang_bin, assets_bin, run_bin = bins.ensure_language_bins(
            pool, '泰米尔语', language_code='ta', asset_bin_name='Headless Silence 1234567890ab'
        )
        self.assertEqual(lang_bin.GetName(), '泰米尔语')
        self.assertEqual(assets_bin.GetName(), '素材')
        self.assertEqual(run_bin.GetName(), 'Headless Silence 1234567890ab')
        self.assertEqual([f.GetName() for f in pool.root.subfolders], ['口型翻译前', '口型翻译后'])

        # Pre-existing alias folder under 口型翻译后 is reused without duplicating.
        post = pool.root.subfolders[1]
        existing_mg = pool.AddSubFolder(post, '马尔加什语')
        mg_bin, _, _ = bins.ensure_language_bins(pool, '马达加斯加语', language_code='mg')
        self.assertIs(mg_bin, existing_mg)

    def test_auto_adjust_organizes_messy_media_pool_safely(self):
        pool = FakeMediaPool()

        # Rough-cut assets and timelines loose in Master/
        src_mp4 = pool.root.add_clip(FakeClip('原片.mp4', '视频 + 音频', r'D:\pr_projects\资料组-印尼语\原片.mp4', 'u-src'))
        rough_tl_clip = pool.root.add_clip(FakeClip('【粗剪·课程】莲师_印尼语', '时间线', '', 'u-rough-tl'))
        merged_sub_bin = pool.AddSubFolder(pool.root, '合并字幕_中文主基准对齐')
        merged_sub_bin.add_clip(FakeClip('ST1.srt', '字幕', r'D:\tmp\ST1.srt', 'u-srt'))

        # Loose language bin at Master/ root
        loose_fr = pool.AddSubFolder(pool.root, '法语')
        fr_tl_clip = loose_fr.add_clip(FakeClip('课程_法语 过程', '时间线', '', 'u-fr-tl'))

        # Loose Headless Silence bin at Master/ root with referenced Tamil clips + timeline
        ta_bin = pool.AddSubFolder(pool.root, 'Headless Silence aabbccddeeff')
        ta_clip = ta_bin.add_clip(FakeClip(
            '课程-01_泰米尔语.mp4', '视频 + 音频',
            r'D:\pr_projects\资料组-印尼语\xx视频素材\课程-01_泰米尔语.mp4', 'u-ta-1'
        ))
        ta_tl_clip = ta_bin.add_clip(FakeClip('【对齐与静音刀口对照·课程】_泰米尔语', '时间线', '', 'u-ta-tl'))

        # Loose duplicate Headless Silence bin with 0 referenced clips -> should be pruned
        dup_bin = pool.AddSubFolder(pool.root, 'Headless Silence 000000000000')
        dup_bin.add_clip(FakeClip(
            '课程-01_泰米尔语.mp4', '视频 + 音频',
            r'D:\pr_projects\资料组-印尼语\xx视频素材\课程-01_泰米尔语.mp4', 'u-ta-dup'
        ))

        # Custom user bin at Master/ root -> must be preserved untouched
        user_bin = pool.AddSubFolder(pool.root, '自定义参考素材')
        user_bin.add_clip(FakeClip('ref.png', '静帧', r'D:\ref.png', 'u-user'))

        project = FakeProject(pool, timelines=[
            FakeTimeline('【粗剪·课程】莲师_印尼语', {'video': [[FakeTimelineItem(src_mp4)]]}),
            FakeTimeline('课程_法语 过程', {}),
            FakeTimeline('【对齐与静音刀口对照·课程】_泰米尔语', {'video': [[FakeTimelineItem(ta_clip)]]}),
        ])

        report = bins.ensure_media_pool_hierarchy(project, pool)
        self.assertTrue(report['checked'])
        self.assertTrue(report['adjusted'])
        self.assertEqual([f.GetName() for f in pool.root.subfolders], ['自定义参考素材', '口型翻译前', '口型翻译后'])
        self.assertEqual(pool.root.clips, [])

        pre = bins._find_subfolder(pool.root, '口型翻译前')
        post = bins._find_subfolder(pool.root, '口型翻译后')
        self.assertIn(src_mp4, pre.clips)
        self.assertIn(rough_tl_clip, pre.clips)
        self.assertIsNotNone(bins._find_subfolder(pre, '合并字幕_中文主基准对齐'))

        fr_dir = bins._find_subfolder(post, '法语')
        self.assertIn(fr_tl_clip, fr_dir.clips)

        ta_dir = bins._find_subfolder(post, '泰米尔语')
        self.assertIn(ta_tl_clip, ta_dir.clips)
        ta_assets = bins._find_subfolder(ta_dir, '素材')
        self.assertIsNotNone(bins._find_subfolder(ta_assets, 'Headless Silence aabbccddeeff'))
        self.assertIsNone(bins._find_subfolder(ta_assets, 'Headless Silence 000000000000'))
        self.assertEqual([p['folder'] for p in report['pruned_headless_bins']], ['Headless Silence 000000000000'])

        # Second call is a clean no-op
        second = bins.ensure_media_pool_hierarchy(project, pool)
        self.assertTrue(second['checked'])
        self.assertFalse(second['adjusted'])
