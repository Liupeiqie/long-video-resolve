"""Fixed visual type scale for the 76 px RC19 rail. Never fit size to copy."""
from contextlib import contextmanager
from functools import wraps

# Original 1080p lecture metrics (topic, metadata), then one optical scale per
# script/locale. Lecture and Q&A share the same pair. Chinese uses one pair.
SIZES = {
    'de': (28.871, 19.608, 1.25),
    'fr': (28.547, 16.260, 1.28),
    'it': (28.547, 19.608, 1.25),
    'uk': (35.746, 15.840, 1.10),
    'tr': (28.871, 19.608, 1.11),
    'he': (46.980, 28.925, 1.08),
    'id': (32.625, 25.641, 1.14),
    'ta': (28.350, 18.480, 1.21),
    'mn': (33.585, 18.480, 1.20),
    'my': (42.768, 26.568, 1.00),
    'mg': (36.540, 18.480, 1.16),
    'zh': (30.803, 22.597, 1.25),
}


from pathlib import Path
import json
_registry=Path(__file__).resolve().parents[1]/'vendor/long-video-resolve-fine-edit/assets/flying-titles/community.json'
if _registry.is_file():
    for _code, _item in json.loads(_registry.read_bytes()).items():
        if _code in SIZES:
            raise ValueError('不能覆盖内置飞标字号')
        SIZES[_code]=(_item['topic_px'],_item['metadata_px'],1)

def type_size(locale, key, height):
    heading, metadata, scale = SIZES[locale]
    return round((heading if key == 'topic' else metadata) * scale * height / 1080, 3)


def align_rows(placements, rows, bar, height, geometry):
    """Use ink bounds, not font ascenders. Keep each metadata baseline intact."""
    _, top, bottom = bar
    upper, lower = rows
    scale = height / 1080
    room = bottom - top - (upper[3]-upper[1]) - (lower[3]-lower[1])
    min_gap = max(1, round(5 * scale))
    # Stacked marks can use more of the rail, without changing type size.
    inset = min(round(6 * scale), (room - min_gap) // 2)
    if inset < 0 or (inset < round(6 * scale) and not geometry.get('my_target')):
        raise ValueError('两行实际字形超出竖杠可用高度，请检查叠字或审定文案')
    limit = round(geometry['max_bottom_px'] * scale)
    if geometry.get('my_target'):
        limit += round(8 * scale)
    lower_edge = min(limit, bottom - inset)
    # Local Q&A exception. Translate both fields by the same amount while
    # retaining at least 3 px of lower padding at 1080p and the original bar.
    if geometry.get('lower_qa_metadata'):
        lower_edge = min(lower_edge + round(3 * scale), bottom - max(1, round(3 * scale)))
    dy = (top + inset - upper[1], lower_edge - lower[3])
    if lower[1] + dy[1] - upper[3] - dy[0] < min_gap:
        raise ValueError('飞标行距不足，请核对审定文案')
    def move(box, delta):
        return [box[0], box[1]+delta, box[2], box[3]+delta]
    result = []
    for original, line, x, y, box in placements:
        delta = dy[0] if box[3] <= upper[3] else dy[1]
        if line.size != original.size:
            raise ValueError('飞标字号已锁定，禁止按文案缩放')
        result.append((original, line, x, y+delta, move(box, delta)))
    return result, [move(row, delta) for row, delta in zip(rows, dy)], bar


def align_speaker(image):
    """Move the pre-rendered upper speaker row only, preserving every glyph."""
    w,h = image.size
    x0,x1 = round(43*w/1920), w//2
    alpha = image.getchannel('A').crop((x0,0,x1,h))
    ink = alpha.point(lambda v: 255 if v>32 else 0).getbbox()
    # All fixed speaker plates end at 803. The tall Burmese first row once
    # overhung the rail. Dynamic cards already fit inside the rail.
    # At small proxy resolutions the two y coordinates may round to
    # the same pixel. Do not split a card that requires no displacement.
    if not ink or ink[1] >= round(739*h/1080) or ink[3] != round(803*h/1080):
        return False
    cut = round(770*h/1080)
    shift = round(739*h/1080) - ink[1]
    first = alpha.crop((0,0,x1-x0,cut)).getbbox()
    last = alpha.crop((0,cut,x1-x0,h)).getbbox()
    if not first or not last or first[3]+shift >= cut+last[1]:
        raise ValueError('讲者飞标两行没有独立留白')
    rect = (x0,first[1],x1,first[3])
    row = image.crop(rect)
    image.paste((0,0,0,0),rect)
    image.paste(row,(x0,first[1]+shift))
    return True


@contextmanager
def fixed_geometry(title, overlay):
    size, block, normalize = title.title_size_px, title.fit_block, title.normalize_left_title_bar
    overlay_normalize = getattr(overlay,'normalize_left_title_bar',None)

    @wraps(size)
    def fixed_size(template_size, height, kind, key, settings):
        if settings.get('headless_rc19_layout') and kind in ('target_course','chinese_course'):
            return type_size('zh' if kind=='chinese_course' else settings['locale'], key, height)
        return size(template_size, height, kind, key, settings)

    @wraps(block)
    def fixed_block(kind, fields, width, height, measure, layout=None):
        if not layout or not layout.get('headless_rc19_layout') or kind=='speaker':
            return block(kind,fields,width,height,measure,layout)
        rules = dict(layout['rc19_left'], allow_overflow_topic_size_fit=False)
        try:
            placements, rows, bar = block(kind,fields,width,height,measure,dict(layout,rc19_left=rules))
            # The original heading fitter tolerates a 1-2 px width error. If
            # rounding ate into the minimum gap, reserve those pixels again.
            venue, date = placements[0][4], placements[1][4]
            if date[0] - venue[2] < round(rules['metadata_min_gap_px'] * width / 1920):
                padded = dict(rules, metadata_min_gap_px=rules['metadata_min_gap_px'] + 2)
                placements, rows, bar = block(kind,fields,width,height,measure,dict(layout,rc19_left=padded))
        except ValueError as err:
            if 'exceeds approved bounds' in str(err) or 'without clipping' in str(err):
                raise ValueError(f'{kind} 固定字号下超宽，请提供审定短稿，保留原文字号') from err
            raise
        target = kind == 'target_course'
        lower_qa = (target and layout.get('content_category') == 'qa'
                    and layout['locale'] in ('id', 'mn', 'mg'))
        return align_rows(placements, rows, bar, height,
                          dict(rules, my_target=target and layout['locale']=='my',
                               lower_qa_metadata=lower_qa))

    def normalize_layer(image,geometry):
        changed = normalize(image,geometry)
        return align_speaker(image) or changed

    try:
        title.title_size_px, title.fit_block = fixed_size, fixed_block
        title.normalize_left_title_bar = normalize_layer
        if overlay_normalize:
            overlay.normalize_left_title_bar = normalize_layer
        yield
    finally:
        title.title_size_px, title.fit_block = size, block
        title.normalize_left_title_bar = normalize
        if overlay_normalize:
            overlay.normalize_left_title_bar = overlay_normalize
