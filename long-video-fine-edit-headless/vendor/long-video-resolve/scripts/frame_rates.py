"""Authoritative CFR policy; media math always keeps the exact rational rate."""
from fractions import Fraction
import re


NTSC_RESOLVE_RATES = {
    Fraction(24000, 1001): '23.976',
    Fraction(30000, 1001): '29.97',
    Fraction(48000, 1001): '47.952',
    Fraction(60000, 1001): '59.94',
}
STANDARD_NTSC_RATES = frozenset(NTSC_RESOLVE_RATES)


def supported_cfr_rate(rate):
    rate = Fraction(rate)
    return rate > 0 and (rate.denominator == 1 or rate in STANDARD_NTSC_RATES)


def require_supported_cfr(rate):
    rate = Fraction(rate)
    if not supported_cfr_rate(rate):
        raise ValueError('仅支持正整数及标准 NTSC 恒定帧率（24000/1001、30000/1001、48000/1001、60000/1001），拒绝 VFR 和非标分数帧率')
    return rate


def resolve_timeline_rate_setting(rate):
    rate = require_supported_cfr(rate)
    return NTSC_RESOLVE_RATES.get(rate, str(rate))


def resolve_rate(value):
    """Resolve uses rounded display labels; never use these aliases for media math."""
    raw = re.sub(r'\s*(?:NDF|DF)\s*$', '', str(value or '').strip(), flags=re.I).strip()
    try:
        rate = Fraction(raw)
    except (ValueError, ZeroDivisionError):
        return None
    aliases = {Fraction(label): exact for exact, label in NTSC_RESOLVE_RATES.items()}
    aliases[Fraction('23.98')] = Fraction(24000, 1001)
    return aliases.get(rate, rate) if rate > 0 else None


def frame_sample_boundary(frame, rate, sample_rate):
    """Nearest sample (ties to even), matching FFmpeg atrim indices in both engines."""
    return round(Fraction(frame * sample_rate, Fraction(rate)))


def ntsc_mov_timescale_args(rate):
    """Keep MOV/MP4 NTSC PTS on 1/numerator ticks, exactly 1001 ticks per frame."""
    rate = Fraction(rate)
    return ['-video_track_timescale', str(rate.numerator)] if rate in STANDARD_NTSC_RATES else []


def lossless_cfr_suffix(rate):
    # Matroska's millisecond grid cannot store NTSC CFR exactly. FFV1 MOV is
    # private working media only, never a Resolve/HeyGen delivery format.
    return '.mov' if Fraction(rate) in STANDARD_NTSC_RATES else '.mkv'


def lossless_cfr_mux_args(rate):
    return ['-strict', '-2', *ntsc_mov_timescale_args(rate)] if Fraction(rate) in STANDARD_NTSC_RATES else []


def cfr_copy_grid_args(rate):
    """Remove concat-demuxer microsecond rounding from all-intra packet PTS."""
    rate = Fraction(rate)
    if rate not in STANDARD_NTSC_RATES:
        return []
    return ['-bsf:v', f'setts=pts=N*{rate.denominator}:dts=N*{rate.denominator}:duration={rate.denominator}:time_base=1/{rate.numerator}']
