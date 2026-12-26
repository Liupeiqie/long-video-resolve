"""Apply a verified A1 plan to an existing Resolve timeline under its caller's SDK lock."""
from bisect import bisect_right
from contextlib import contextmanager

from fine_runtime import require
from fine_edit import append_media


def audio_items(timeline):
    return sorted(timeline.GetItemListInTrack('audio', 1) or [], key=lambda item: item.GetStart())


def volume(item):
    return float(item.GetProperty('AudioVolume'))


@contextmanager
def apply_native_a1(project, timeline, original, planned):
    """Yield new clip IDs for readback and roll back gain, trims and links on failure."""
    active = project.GetCurrentTimeline()
    require(active and active.GetUniqueId() == timeline.GetUniqueId(), 'The bound A1 timeline is not active')
    require(not timeline.GetIsTrackLocked('audio',1), 'A1 is locked')
    items = audio_items(timeline)
    initial_ids = {item.GetUniqueId() for item in items}
    require([(c.GetUniqueId(), c.GetStart(), c.GetEnd()) for c in items] ==
            [(row['id'], row['start'], row['end']) for row in original], 'Current A1 differs from its measurement')
    starts = [row['start'] for row in original]
    groups = [[] for _ in original]
    for part in planned:
        i = bisect_right(starts, part['start']) - 1
        require(i >= 0, 'A1 plan starts outside an original clip')
        base = original[i]
        require(part['end'] <= base['end'] and part['path'] == base['path']
                and part['src'] == base['src'] + part['start'] - base['start'], 'A1 plan changes source timing')
        groups[i].append(part)
    touched = []
    appended = []
    relink = {}
    added_ids = {}
    pool = project.GetMediaPool()
    try:
        for item, row, parts in zip(items, original, groups, strict=True):
            require(parts and parts[0]['start'] == row['start'] and parts[-1]['end'] == row['end'] and
                    all(a['end'] == b['start'] for a,b in zip(parts,parts[1:])), 'A1 gain plan changes coverage')
            old = volume(item)
            require(abs(old-row['gain_db']) < .005, 'Current A1 gain differs from its measurement')
            if len(parts) == 1 and abs(parts[0]['gain_db']-old) < .005:
                continue
            offset = None
            native_fades = item.GetFades()
            if len(parts)>1:
                require(row.get('allow_gain_split') is not False and not item.GetMarkers() and
                        not any(native_fades.values()), 'Split would change an A1 marker or fade')
                offset = item.GetRightOffset()
            touched.append((item,old,offset,native_fades))
            first = parts[0]
            if offset is not None:
                peers = {x.GetUniqueId(): x for x in (item.GetLinkedItems() or [])}
                link = None
                if peers:
                    peers[item.GetUniqueId()] = item
                    link = relink.setdefault(frozenset(peers), (peers, []))
                require(item.SetRightOffset(offset + row['end'] - first['end'],False,False) and
                        item.GetEnd() == first['end'], 'Resolve could not trim A1 at the planned frame')
                ranges = []
                for part in parts[1:]:
                    require(part['src'] == int(part['src']), 'Fractional source position requires native review')
                    src = int(part['src'])
                    ranges.append((src,src+part['end']-part['start'],part['start']))
                try:
                    new_items = append_media(pool,item.GetMediaPoolItem(),ranges,2,1)
                except BaseException:
                    expected = {start for _,_,start in ranges}
                    appended.extend(child for child in audio_items(timeline)
                                    if child.GetUniqueId() not in initial_ids
                                    and child.GetStart() in expected
                                    and child.GetMediaPoolItem()
                                    and child.GetMediaPoolItem().GetUniqueId() == item.GetMediaPoolItem().GetUniqueId())
                    raise
                appended.extend(new_items)
                for child, part in zip(new_items,parts[1:],strict=True):
                    require((child.GetStart(),child.GetEnd())==(part['start'],part['end'])
                            and child.SetProperty('AudioVolume',part['gain_db']),
                            'Resolve could not apply the planned A1 gain')
                    added_ids[part['start']] = child.GetUniqueId()
                    if link is not None:
                        link[1].append(child)
            require(item.SetProperty('AudioVolume',first['gain_db']), 'Resolve could not set A1 clip gain')
        for peers,children in relink.values():
            require(timeline.SetClipsLinked([*peers.values(),*children],True), 'Resolve could not restore A1 links')
        yield added_ids, {key: {c.GetUniqueId() for c in children} for key,(_,children) in relink.items()}
    except BaseException:
        if appended:
            require(timeline.DeleteClips(appended,False), 'Cannot roll back appended A1 clips')
        for item,previous,offset,fades in reversed(touched):
            if offset is not None:
                require(item.SetRightOffset(offset,False,False), 'Cannot roll back A1 trim')
            require(item.SetProperty('AudioVolume',previous), 'Cannot roll back A1 gain')
            if item.GetFades() != fades:
                require(item.SetFades(fades), 'Cannot roll back A1 fades')
        for peers,_ in relink.values():
            require(timeline.SetClipsLinked(list(peers.values()),True), 'Cannot roll back A1 links')
        raise
