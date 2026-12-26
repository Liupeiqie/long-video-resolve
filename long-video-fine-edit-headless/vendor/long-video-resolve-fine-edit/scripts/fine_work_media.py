"""Place new fine-edit dependencies below, not beside, the active language assets."""
from pathlib import Path

from course_plan import require
from resolve_safety import sdk_list

DEPENDENCIES_BIN = '工作依赖'


def internal_media(pool, language_folder, path):
    """Reuse exact-path legacy or child media; never migrate, relink, delete or duplicate."""
    target=Path(path).resolve(strict=True)
    children=[folder for folder in sdk_list(language_folder.GetSubFolderList(),'media_subfolders')
              if folder.GetName()==DEPENDENCIES_BIN]
    require(len(children)<=1,'工作依赖素材箱重名，不能自动选择')
    def exact(folder):
        found=[]
        for item in sdk_list(folder.GetClipList(),'media_clips'):
            actual=item.GetClipProperty('File Path')
            if actual and Path(actual).resolve()==target:
                found.append(item)
        return found
    found=exact(language_folder)+(exact(children[0]) if children else [])
    require(len(found)<=1,f'现有精剪工作依赖的相同路径重复：{target.name}；不移动或删除')
    if found:
        return found[0]
    previous=pool.GetCurrentFolder()
    require(previous,'无法读取原媒体箱，不导入依赖')
    dependency=children[0] if children else pool.AddSubFolder(language_folder,DEPENDENCIES_BIN)
    require(dependency,'无法建立工作依赖素材箱')
    require(pool.SetCurrentFolder(dependency),'无法选择工作依赖素材箱')
    try:
        items=sdk_list(pool.ImportMedia([str(target)]),'media_import')
        matches=exact(dependency)
        require(len(items)==len(matches)==1 and items[0].GetUniqueId()
                and matches[0].GetUniqueId()==items[0].GetUniqueId(),
                f'工作依赖导入或素材箱回读不明确：{target.name}；不重复导入')
        return matches[0]
    finally:
        require(pool.SetCurrentFolder(previous),'未能恢复原媒体箱选择')
