# coding: utf-8
"""SDK result checks and intent-based user marker protection. No SDK writes."""
import json

COLORS = frozenset(('Blue','Cyan','Green','Yellow','Red','Pink','Purple','Fuchsia',
                    'Rose','Lavender','Sky','Mint','Lemon','Sand','Cocoa','Cream'))
USER_PREFIX = 'long-video-resolve:user-anchor:'
REGION = 'long-video-resolve:no-subtitle:'


def sdk_list(value, label):
    if not isinstance(value, list) or any(x is None for x in value):
        raise ValueError('sdk_read_failed:'+label+'; expected list, got '+type(value).__name__)
    return value


def track_indices(timeline, kind):
    n = timeline.GetTrackCount(kind)
    if type(n) is not int or n < 0:
        raise ValueError('sdk_read_failed:track_count:'+kind)
    return range(1, n+1)


def sdk_markers(timeline):
    result = timeline.GetMarkers()
    if not isinstance(result, dict) or any(not isinstance(v, dict) for v in result.values()):
        raise ValueError('sdk_read_failed:markers')
    return result


def check_color(color):
    if color not in COLORS:
        raise ValueError('unsupported_resolve_color:'+str(color)+'; use native Cream/Sand with explicit intent, not White/Orange')


def user_marker(marker):
    # Historical White is read-only compatibility, not a color sent to Resolve.
    if marker.get('color') == 'White':
        return True
    custom = marker.get('customData', '')
    if isinstance(custom, str) and custom.startswith((USER_PREFIX, REGION)):
        return True
    try:
        metadata = json.loads(custom)
    except (TypeError, ValueError):
        metadata = None
    return isinstance(metadata, dict) and (metadata.get('purpose') == 'user_requested'
                                          or metadata.get('user_protected') is True)


def marker_intent(plan, frame):
    entry = plan.get('marker_intents', {}).get(str(frame))
    if entry is None:
        return None
    if (not isinstance(entry, dict) or entry.get('purpose') not in ('user_requested','feedback','other')
            or not isinstance(entry.get('evidence_ref'), str) or not entry['evidence_ref'].strip()):
        raise ValueError('invalid_marker_intent:'+str(frame))
    return entry['purpose']


def protected_marker_ids(markers, plan):
    explicit = set(map(str, plan.get('preserve_marker_ids', [])))
    return explicit | {str(f) for f, m in markers.items()
                       if user_marker(m) or marker_intent(plan, f) == 'user_requested'}


def check_marker_delete(frame, marker, plan):
    """Called only when a marker intersects the intended deletion."""
    protected = protected_marker_ids({str(frame):marker}, plan)
    if str(frame) in protected:
        raise ValueError('protected_marker_deleted_without_resolved_exception:'+str(frame))
    if marker.get('color') == 'Cream' and marker_intent(plan, frame) is None:
        raise ValueError('cream_marker_intent_unresolved:'+str(frame))
