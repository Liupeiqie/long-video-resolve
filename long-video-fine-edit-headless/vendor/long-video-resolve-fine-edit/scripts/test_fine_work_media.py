from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

import fine_flying_titles  # Load shared SDK helpers as the real entry does.
from fine_work_media import DEPENDENCIES_BIN, internal_media


def folder(name, children=None, contents=None):
    handle=Mock()
    handle.GetName.return_value=name
    handle.GetSubFolderList.return_value=[] if children is None else children
    handle.GetClipList.return_value=[] if contents is None else contents
    return handle


def media(path, id='media-id'):
    handle=Mock()
    handle.GetClipProperty.return_value=str(path)
    handle.GetUniqueId.return_value=id
    return handle


class WorkingMedia(unittest.TestCase):
    def test_reuses_existing_exact_legacy_without_switch_or_bin_creation(self):
        with TemporaryDirectory() as d:
            path=Path(d)/'title.png'; path.touch()
            existing=media(path)
            root=folder('蒙语',contents=[existing])
            pool=Mock()
            self.assertIs(internal_media(pool,root,path),existing)
            pool.AddSubFolder.assert_not_called()
            pool.ImportMedia.assert_not_called()
            pool.SetCurrentFolder.assert_not_called()

    def test_fresh_asset_enters_single_reused_child_then_restores_active_bin(self):
        with TemporaryDirectory() as d:
            path=Path(d)/'title.png'; path.touch()
            contents=[]; subfolders=[]
            root=folder('蒙语',children=subfolders); child=folder(DEPENDENCIES_BIN,contents=contents)
            pool=Mock()
            pool.GetCurrentFolder.return_value=root
            item=media(path)
            def create(parent,name):
                self.assertIs(parent,root); self.assertEqual(name,'工作依赖')
                subfolders.append(child)
                return child
            def import_media(args):
                self.assertEqual(args,[str(path.resolve())])
                contents.append(item)
                return [item]
            pool.AddSubFolder.side_effect=create
            pool.ImportMedia.side_effect=import_media
            self.assertIs(internal_media(pool,root,path),item)
            self.assertIs(internal_media(pool,root,path),item)
            pool.AddSubFolder.assert_called_once()
            pool.ImportMedia.assert_called_once()
            self.assertEqual([call.args[0] for call in pool.SetCurrentFolder.call_args_list],[child,root])
            self.assertEqual(root.GetClipList(),[])

    def test_same_exact_reference_in_two_places_is_not_migrated_or_duplicated(self):
        with TemporaryDirectory() as d:
            path=Path(d)/'title.png'; path.touch()
            child=folder(DEPENDENCIES_BIN,contents=[media(path,'a')])
            root=folder('蒙语',children=[child],contents=[media(path,'b')])
            pool=Mock()
            with self.assertRaisesRegex(ValueError,'相同路径重复'):
                internal_media(pool,root,path)
            self.assertEqual(pool.mock_calls,[])
