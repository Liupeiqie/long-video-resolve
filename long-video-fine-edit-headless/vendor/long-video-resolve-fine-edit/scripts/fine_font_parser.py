"""Pure-Python SFNT/TTC font metadata, fvar, cmap parser and Windows registry probe."""
from __future__ import annotations

import os
from pathlib import Path
import platform
import struct
import unicodedata


def _decode_name_record(raw: bytes, platform_id: int, encoding_id: int) -> str:
    if platform_id == 3 or platform_id == 0:
        return raw.decode('utf-16-be', errors='ignore')
    if platform_id == 1 and encoding_id == 0:
        return raw.decode('mac_roman', errors='ignore')
    return raw.decode('latin1', errors='ignore')


def _read_tables(data: bytes, offset: int) -> dict[str, tuple[int, int]]:
    if offset + 12 > len(data):
        return {}
    _sfnt, num_tables = struct.unpack('>4sH', data[offset:offset + 6])
    tables = {}
    pos = offset + 12
    for _ in range(num_tables):
        if pos + 16 > len(data):
            break
        tag_bytes, _checksum, tbl_off, tbl_len = struct.unpack('>4sIII', data[pos:pos + 16])
        tables[tag_bytes.decode('latin1')] = (tbl_off, tbl_len)
        pos += 16
    return tables


def _read_name_table(data: bytes, tbl_off: int, tbl_len: int) -> dict[int, str]:
    if tbl_len < 6 or tbl_off + 6 > len(data):
        return {}
    _fmt, count, str_off = struct.unpack('>HHH', data[tbl_off:tbl_off + 6])
    storage = tbl_off + str_off
    best: dict[int, tuple[int, str]] = {}
    pos = tbl_off + 6
    for _ in range(count):
        if pos + 12 > len(data):
            break
        pid, eid, lid, nid, length, r_off = struct.unpack('>HHHHHH', data[pos:pos + 12])
        pos += 12
        s_start = storage + r_off
        s_end = s_start + length
        if s_end > len(data) or length == 0:
            continue
        text = _decode_name_record(data[s_start:s_end], pid, eid).strip('\x00')
        if not text:
            continue
        if pid == 3 and eid in (1, 10) and lid == 0x0409:
            score = 40
        elif pid == 3 and eid in (1, 10):
            score = 30
        elif pid == 0:
            score = 25
        elif pid == 1 and eid == 0 and lid == 0:
            score = 20
        elif pid == 1:
            score = 10
        else:
            score = 5
        if nid not in best or score > best[nid][0]:
            best[nid] = (score, text)
    return {nid: pair[1] for nid, pair in best.items()}


def _read_fvar(data: bytes, tables: dict[str, tuple[int, int]], names: dict[int, str], family: str, base_ps: str) -> list[dict]:
    if 'fvar' not in tables:
        return []
    off, length = tables['fvar']
    if length < 16 or off + 16 > len(data):
        return []
    _ver_maj, _ver_min, axes_offset, _res, axis_count, axis_size, inst_count, inst_size = struct.unpack(
        '>HHHHHHHH', data[off:off + 16]
    )
    if axis_count <= 0 or inst_count <= 0 or off + axes_offset + axis_count * axis_size > len(data):
        return []
    axis_defs = []
    for i in range(axis_count):
        a_off = off + axes_offset + i * axis_size
        tag_bytes, _min_v, def_v, _max_v = struct.unpack('>4siii', data[a_off:a_off + 16])
        axis_defs.append((str(int.from_bytes(tag_bytes, 'big')), def_v / 65536.0))
    inst_start = off + axes_offset + axis_count * axis_size
    has_ps = inst_size >= 4 + 4 * axis_count + 2
    out = []
    ps_prefix = names.get(25) or (base_ps.split('-', 1)[0] if base_ps else family.replace(' ', ''))
    for idx in range(inst_count):
        i_off = inst_start + idx * inst_size
        if i_off + 4 + 4 * axis_count > len(data):
            break
        sub_id, _flags = struct.unpack('>HH', data[i_off:i_off + 4])
        coords_raw = struct.unpack(f'>{axis_count}i', data[i_off + 4:i_off + 4 + 4 * axis_count])
        subfamily = names.get(sub_id, '').strip()
        if not subfamily:
            continue
        variations = {}
        for (tag_key, def_val), raw_coord in zip(axis_defs, coords_raw):
            val = raw_coord / 65536.0
            if abs(val - def_val) < 1e-6:
                continue
            variations[tag_key] = int(round(val)) if abs(val - round(val)) < 1e-6 else round(val, 6)
        inst_ps = ''
        if has_ps:
            ps_id = struct.unpack('>H', data[i_off + 4 + 4 * axis_count:i_off + 6 + 4 * axis_count])[0]
            if ps_id != 0xFFFF and ps_id in names:
                inst_ps = names[ps_id]
        if not inst_ps:
            if base_ps and '-' in base_ps and subfamily != 'Regular':
                inst_ps = f"{ps_prefix}-{subfamily.replace(' ', '')}"
            elif base_ps and '_' not in base_ps and subfamily == 'Regular' and '-' in base_ps:
                inst_ps = f"{base_ps}_{subfamily}"
            else:
                inst_ps = f"{ps_prefix}-{subfamily.replace(' ', '')}"
        out.append({
            'family': family,
            'style': subfamily,
            'appkit_style': subfamily,
            'postscript': inst_ps,
            'variation_values': variations,
        })
    return out


def parse_font_file(path: str | Path) -> list[dict]:
    """Parse SFNT or TTC font file into face records compatible with manifest.json."""
    target = Path(path)
    data = target.read_bytes()
    if len(data) < 12:
        return []
    if data[:4] == b'ttcf':
        num_fonts = struct.unpack('>I', data[8:12])[0]
        offsets = list(struct.unpack(f'>{num_fonts}I', data[12:12 + 4 * num_fonts]))
    else:
        offsets = [0]
    faces = []
    for face_idx, off in enumerate(offsets):
        tables = _read_tables(data, off)
        if 'name' not in tables:
            continue
        names = _read_name_table(data, *tables['name'])
        family = (names.get(16) or names.get(1) or '').strip()
        style = (names.get(17) or names.get(2) or '').strip()
        ps = (names.get(6) or '').strip()
        if not (family and style and ps):
            continue
        fvar_faces = _read_fvar(data, tables, names, family, ps)
        if fvar_faces:
            for item in fvar_faces:
                item['path'] = str(target)
                item['face_index'] = face_idx
                faces.append(item)
        else:
            faces.append({
                'family': family,
                'style': style,
                'appkit_style': style,
                'postscript': ps,
                'variation_values': {},
                'path': str(target),
                'face_index': face_idx,
            })
    return faces


def read_cmap_codepoints(path: str | Path, face_index: int = 0) -> set[int]:
    """Read supported Unicode codepoints from a TTF/OTF/TTC cmap table (Format 4 & 12)."""
    data = Path(path).read_bytes()
    if data[:4] == b'ttcf':
        num_fonts = struct.unpack('>I', data[8:12])[0]
        offsets = struct.unpack(f'>{num_fonts}I', data[12:12 + 4 * num_fonts])
        off = offsets[face_index]
    else:
        off = 0
    tables = _read_tables(data, off)
    if 'cmap' not in tables:
        return set()
    cmap_off, _ = tables['cmap']
    _ver, num_sub = struct.unpack('>HH', data[cmap_off:cmap_off + 4])
    subtables = []
    pos = cmap_off + 4
    for _ in range(num_sub):
        if pos + 8 > len(data):
            break
        pid, eid, sub_rel = struct.unpack('>HHI', data[pos:pos + 8])
        pos += 8
        sub_off = cmap_off + sub_rel
        if sub_off + 2 > len(data):
            continue
        fmt = struct.unpack('>H', data[sub_off:sub_off + 2])[0]
        subtables.append((fmt, pid, eid, sub_off))

    cps: set[int] = set()
    for fmt, pid, eid, sub_off in sorted(subtables, key=lambda x: (x[0] != 12, x[1] != 3, x[2] not in (10, 1))):
        if fmt == 12 and pid in (0, 3):
            num_groups = struct.unpack('>I', data[sub_off + 12:sub_off + 16])[0]
            gpos = sub_off + 16
            for _ in range(num_groups):
                start_c, end_c, start_gid = struct.unpack('>III', data[gpos:gpos + 12])
                gpos += 12
                if start_gid != 0 or end_c >= start_c:
                    cps.update(range(start_c, end_c + 1))
            if cps:
                return cps
        elif fmt == 4 and pid in (0, 3):
            seg_x2 = struct.unpack('>H', data[sub_off + 6:sub_off + 8])[0]
            seg_count = seg_x2 // 2
            end_pos = sub_off + 14
            start_pos = end_pos + 2 * seg_count + 2
            delta_pos = start_pos + 2 * seg_count
            range_pos = delta_pos + 2 * seg_count
            ends = struct.unpack(f'>{seg_count}H', data[end_pos:end_pos + 2 * seg_count])
            starts = struct.unpack(f'>{seg_count}H', data[start_pos:start_pos + 2 * seg_count])
            deltas = struct.unpack(f'>{seg_count}h', data[delta_pos:delta_pos + 2 * seg_count])
            ranges = struct.unpack(f'>{seg_count}H', data[range_pos:range_pos + 2 * seg_count])
            for i in range(seg_count):
                s, e, d, ro = starts[i], ends[i], deltas[i], ranges[i]
                if s == 0xFFFF and e == 0xFFFF:
                    break
                for cp in range(s, e + 1):
                    if ro == 0:
                        gid = (cp + d) & 0xFFFF
                    else:
                        glyph_addr = range_pos + 2 * i + ro + 2 * (cp - s)
                        if glyph_addr + 2 > len(data):
                            gid = 0
                        else:
                            gid = struct.unpack('>H', data[glyph_addr:glyph_addr + 2])[0]
                            if gid != 0:
                                gid = (gid + d) & 0xFFFF
                    if gid != 0:
                        cps.add(cp)
            if cps:
                return cps
    return cps


def check_text_glyphs(font_path: str | Path, text: str, face_index: int = 0, *, family: str = '', role: str = '') -> dict:
    """Check Unicode codepoint coverage using the font file cmap table."""
    supported = read_cmap_codepoints(font_path, face_index)
    chars = set(text)
    missing = []
    for ch in chars:
        cp = ord(ch)
        cat = unicodedata.category(ch)
        if ch.isspace() or cat in ('Cf', 'Cc') or 0xFE00 <= cp <= 0xFE0F:
            continue
        if cp not in supported:
            missing.append(ch)
    return {
        'role': role,
        'font': family,
        'resolved_family': family,
        'characters': len(chars),
        'missing': sorted(missing),
    }


def windows_font_files() -> list[Path]:
    """Discover installed Windows font files in System, Per-User, and Font registry hives."""
    paths: list[Path] = []
    seen: set[str] = set()
    sys_fonts = Path(os.environ.get('WINDIR', r'C:\Windows')) / 'Fonts'
    user_fonts = Path(os.environ.get('LOCALAPPDATA') or (Path.home() / 'AppData/Local')) / 'Microsoft/Windows/Fonts'
    for folder in (sys_fonts, user_fonts):
        if folder.is_dir():
            for p in sorted(folder.iterdir()):
                if p.is_file() and p.suffix.lower() in ('.ttf', '.otf', '.ttc', '.otc'):
                    norm = str(p.resolve()).lower()
                    if norm not in seen:
                        seen.add(norm)
                        paths.append(p)
    try:
        import winreg
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                with winreg.OpenKey(hive, r'SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts') as key:
                    idx = 0
                    while True:
                        try:
                            _val_name, raw_val, _val_type = winreg.EnumValue(key, idx)
                            idx += 1
                        except OSError:
                            break
                        if not isinstance(raw_val, str) or not raw_val:
                            continue
                        candidate = Path(raw_val)
                        if not candidate.is_absolute():
                            candidate = sys_fonts / raw_val
                        if candidate.is_file() and candidate.suffix.lower() in ('.ttf', '.otf', '.ttc', '.otc'):
                            norm = str(candidate.resolve()).lower()
                            if norm not in seen:
                                seen.add(norm)
                                paths.append(candidate)
            except OSError:
                continue
    except ImportError:
        pass
    return paths


def windows_probe(faces: list[dict], files=(), *, font_paths: list[Path] | None = None) -> dict:
    """Pure-Python equivalent of fine_fonts_probe.swift for Windows."""
    installed_paths = windows_font_files() if font_paths is None else [Path(p) for p in font_paths]
    by_family: dict[str, list[dict]] = {}
    for p in installed_paths:
        try:
            parsed = parse_font_file(p)
        except OSError:
            continue
        for item in parsed:
            by_family.setdefault(item['family'], []).append(item)

    requirements = []
    for face in faces:
        requirements.append({
            'family': face['family'],
            'style': face['style'],
            'members': by_family.get(face['family'], []),
        })

    file_rows = []
    for candidate_path in files:
        parsed_cand = parse_font_file(candidate_path)
        file_faces = []
        for item in parsed_cand:
            matches = [m for m in by_family.get(item['family'], []) if m.get('appkit_style') == item['style']]
            ps_exact = next((m for m in by_family.get(item['family'], []) if m.get('postscript') == item['postscript']), None)
            if ps_exact and all(m.get('postscript') != ps_exact['postscript'] for m in matches):
                matches.append(ps_exact)
            file_faces.append({
                'family': item['family'],
                'style': item['style'],
                'postscript': item['postscript'],
                'installed': matches,
            })
        file_rows.append({'path': str(candidate_path), 'faces': file_faces})

    return {'schema': 'resolve-fine-font-probe-v1', 'requirements': requirements, 'files': file_rows}


def windows_register_user_font(font_path: str | Path, display_name: str) -> None:
    """Register a user-installed font in HKCU and notify active GDI font cache."""
    if platform.system() != 'Windows':
        return
    import ctypes
    import winreg
    target = str(Path(font_path).resolve())
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r'SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts') as key:
        winreg.SetValueEx(key, display_name, 0, winreg.REG_SZ, target)
    ctypes.windll.gdi32.AddFontResourceW(target)
    # HWND_BROADCAST = 0xFFFF, WM_FONTCHANGE = 0x001D, SMTO_ABORTIFHUNG = 0x0002
    ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001D, 0, 0, 0x0002, 1000, None)


def windows_resolve_app_version() -> str | None:
    """Best-effort Resolve version lookup on Windows without plistlib."""
    if platform.system() != 'Windows':
        return None
    try:
        import winreg
        uninstall_paths = (
            r'SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall',
            r'SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall',
        )
        for root_hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for base in uninstall_paths:
                try:
                    with winreg.OpenKey(root_hive, base) as parent:
                        i = 0
                        while True:
                            try:
                                sub_name = winreg.EnumKey(parent, i)
                                i += 1
                            except OSError:
                                break
                            try:
                                with winreg.OpenKey(parent, sub_name) as sub:
                                    name, _ = winreg.QueryValueEx(sub, 'DisplayName')
                                    if isinstance(name, str) and 'DaVinci Resolve' in name:
                                        ver, _ = winreg.QueryValueEx(sub, 'DisplayVersion')
                                        if ver:
                                            return str(ver)
                            except OSError:
                                continue
                except OSError:
                    continue
    except ImportError:
        pass
    return None
