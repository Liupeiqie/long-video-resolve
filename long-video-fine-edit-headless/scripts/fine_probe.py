"""Content-addressed preflight probes shared by the languages of a course."""
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from pathlib import Path
import json
import shutil
import subprocess
import time

from fine_runtime import obs, require, resolve_media_binary, wait_for_lock
from scene_detection import identity

# Match the existing validation fields and decode only the video streams for the frame count.
METADATA = ('-show_streams',)
PACKETS = ('-select_streams', 'v', '-count_packets', '-show_entries', 'stream=index,nb_read_packets')
FRAMES = ('-select_streams', 'v', '-count_frames', '-show_entries', 'stream=index,nb_read_frames')
VERIFICATION_SCHEMA = 2


def cached_ref(runtime, path, cache_root):
    """Return `runtime.ref(path)` using a lock-protected (size, mtime_ns, inode) SHA256 cache."""
    resolved = obs.io_path(path)
    ident = identity(resolved)
    cache_root = obs.io_path(cache_root)
    cache_root.mkdir(parents=True, exist_ok=True)
    index_path = cache_root / 'sha-index.json'
    key = str(resolved)
    with wait_for_lock(index_path.with_suffix('.lock')):
        store = obs.load(index_path, {})
        if not isinstance(store, dict):
            store = {}
        entry = store.get(key)
        if (isinstance(entry, dict) and entry.get('identity') == ident
                and isinstance(entry.get('sha256'), str) and len(entry['sha256']) == 64):
            return {'path': str(resolved), 'sha256': entry['sha256'], 'identity': ident}
    ref = runtime.ref(resolved)
    with wait_for_lock(index_path.with_suffix('.lock')):
        store = obs.load(index_path, {})
        if not isinstance(store, dict):
            store = {}
        store[key] = {'identity': ref['identity'], 'sha256': ref['sha256']}
        obs.atomic(index_path, store)
    return ref


def probe_tool():
    executable, version = resolve_media_binary('ffprobe', with_version=True)
    executable = Path(executable).resolve(strict=True)
    return str(executable), obs.digest([identity(executable), version])


def valid_streams(streams, *, return_video, audio_required):
    if not isinstance(streams, list):
        return False
    indexes = set()
    video_count = 0
    audio_count = 0
    for stream in streams:
        if (not isinstance(stream, dict) or type(stream.get('index')) is not int
                or stream['index'] in indexes or not isinstance(stream.get('codec_type'), str)):
            return False
        indexes.add(stream['index'])
        if stream['codec_type'] == 'audio':
            audio_count += 1
        if stream['codec_type'] == 'video':
            video_count += 1
            count = stream.get('nb_read_frames')
            if not isinstance(count, str) or not count.isascii() or not count.isdecimal() or not count.strip('0'):
                return False
            rate_fields = ('avg_frame_rate', 'r_frame_rate') if return_video else ('avg_frame_rate',)
            try:
                rates = (stream.get(key) for key in rate_fields)
                if any(not isinstance(rate, str) or Fraction(rate) <= 0 for rate in rates):
                    return False
            except (ValueError, ZeroDivisionError):
                return False
    return video_count == 1 and (not audio_required or audio_count == 1)


def exact_probe(runtime, ref, tool, cache_root, roles=(), *, audio_required=False, expected_frames=None):
    executable, signature = tool
    path = Path(ref['path'])
    basis = {'sha256': ref['sha256'], 'tool_signature': signature,
             'options': [list(METADATA), list(FRAMES)], 'schema': VERIFICATION_SCHEMA}
    receipt_id = obs.digest(basis)
    cache = cache_root / (receipt_id + '.json')
    started = time.monotonic()
    return_video = any(role.startswith('return-') for role in roles)
    audio_required = audio_required or return_video
    require(identity(path) == ref['identity'], 'Media changed before preflight probe')
    with wait_for_lock(cache.with_suffix('.lock')):
        wait = time.monotonic() - started
        stored = obs.load(cache, {})
        hit = (isinstance(stored, dict) and stored.get('basis') == basis
               and stored.get('streams_digest') == obs.digest(stored.get('streams'))
               and valid_streams(stored.get('streams'), return_video=return_video, audio_required=audio_required))
        if hit:
            streams = stored['streams']
        else:
            def query(options, label):
                output = runtime.command([executable, '-v', 'error', *options, '-of', 'json', path],
                                         capture=True, strict_stderr=True,
                                         telemetry={'media': path.name, 'probe': label,
                                                    'sha256': ref['sha256'], 'roles': list(roles)})
                return json.loads(output)['streams']
            streams = query(METADATA, 'metadata')
            counts = None
            # Fast demux-only packet count when container nb_frames is CFR and matches exact demuxed packet count
            # (and matches expected_frames when supplied by handoff).
            v_streams = [s for s in streams if s.get('codec_type') == 'video']
            if (len(v_streams) == 1
                    and str(v_streams[0].get('nb_frames', '')).isdecimal()
                    and int(v_streams[0]['nb_frames']) > 0
                    and v_streams[0].get('avg_frame_rate') == v_streams[0].get('r_frame_rate')
                    and (expected_frames is None or int(v_streams[0]['nb_frames']) == expected_frames)):
                container_frames = int(v_streams[0]['nb_frames'])
                pkt_rows = query(PACKETS, 'video-packets')
                pkt_counts = {s['index']: int(s['nb_read_packets'])
                              for s in pkt_rows if str(s.get('nb_read_packets', '')).isdecimal()}
                if pkt_counts.get(v_streams[0]['index']) == container_frames:
                    counts = pkt_counts
            if counts is None:
                counts = {s['index']: int(s['nb_read_frames']) for s in query(FRAMES, 'video-frames')}
            require(counts and all(n > 0 for n in counts.values()), 'Could not decode a positive video frame count')
            require(set(counts) == {s['index'] for s in streams if s['codec_type'] == 'video'},
                    'Metadata and frame count video streams differ')
            for stream in streams:
                if stream['index'] in counts:
                    stream['nb_read_frames'] = str(counts[stream['index']])
            require(valid_streams(streams, return_video=return_video, audio_required=audio_required),
                    f'Media probe missing required stream, frame count or frame rate: {path}')
        require(identity(path) == ref['identity'], 'Media changed during preflight probe')
        if not hit:
            obs.atomic(cache, {'basis': basis, 'streams': streams, 'streams_digest': obs.digest(streams)})
    video = next(row for row in streams if row['codec_type'] == 'video')
    return {'streams': streams}, {
        'receipt_id': receipt_id, 'cache_hit': hit, 'decoded_frames': int(video['nb_read_frames']),
        'observed_rate': video['avg_frame_rate'], 'lock_wait_seconds': wait,
        'seconds': time.monotonic() - started,
    }


def probe_inputs(runtime, inputs, tool, cache_root, workers, *, audio_roles=(), expected_frames_by_role=None):
    # One probe per content digest in the invocation, including differently named copies.
    groups = {}
    for role, ref in inputs:
        groups.setdefault(ref['sha256'], []).append((role, ref))
    expected_map = expected_frames_by_role or {}
    cache_root = obs.io_path(cache_root)
    cache_root.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = {}
        for digest, group in groups.items():
            roles = tuple(role for role, _ in group)
            exp_vals = {expected_map[r] for r in roles if r in expected_map and expected_map[r] is not None}
            exp = next(iter(exp_vals)) if len(exp_vals) == 1 else None
            jobs[digest] = pool.submit(exact_probe, runtime, group[0][1], tool, cache_root,
                                       roles,
                                       audio_required=any(role in audio_roles for role, _ in group),
                                       expected_frames=exp)
        result = {}
        for digest, job in jobs.items():
            data, metrics = job.result()
            group = groups[digest]
            for role, ref in group:
                require(identity(Path(ref['path'])) == ref['identity'], 'Media changed during preflight')
                result[role] = data
            runtime.attempt.setdefault('media_probes', []).append({
                **metrics, 'sha256': digest, 'roles': [role for role, _ in group],
                'files': [Path(ref['path']).name for _, ref in group],
            })
    return result
