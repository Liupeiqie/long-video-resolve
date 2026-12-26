"""Compare short speech windows inside A1 clips on fixed voiced frames."""
import numpy as np


WINDOWS_MS = (80, 160, 400)
MIN_SPEECH_ENERGY = 6e-5
MIN_NOTICEABLE_GAP_LU = 2.
MIN_GAP_GROWTH_LU = 1.25


def material_gap_growth(before, after):
    """Flag audible added contrast, with more tolerance for strong natural dynamics."""
    natural = np.abs(before)
    observed = np.abs(after)
    return ((observed >= MIN_NOTICEABLE_GAP_LU)
            & (observed - natural >= np.maximum(MIN_GAP_GROWTH_LU, .30 * natural)))


def speech_support(voiced, periodic, protected):
    """Keep the original speech and protection evidence compact in the report."""
    def ranges(mask):
        edges = np.flatnonzero(np.diff(np.r_[False, mask, False].astype(np.int8)))
        return edges.reshape(-1, 2).tolist()

    return {'voiced': ranges(voiced), 'periodic': ranges(voiced & periodic),
            'protected': ranges(protected)}


class InternalSpeechWindows:
    def __init__(self, before, support, cuts, rate):
        def restore(name):
            result = np.zeros(len(before), dtype=bool)
            for start, end in support[name]:
                result[start:end] = True
            return result

        self.voiced = restore('voiced')
        periodic = restore('periodic')
        protected = restore('protected')
        sum_voice = np.r_[0, np.cumsum(self.voiced)]
        sum_periodic = np.r_[0, np.cumsum(periodic)]
        sum_protected = np.r_[0, np.cumsum(protected)]
        self.baseline = self.prefix(before)
        self.windows = []
        cuts = np.array(sorted(cuts), dtype=int)
        for milliseconds in WINDOWS_MS:
            width = max(1, round(rate * milliseconds / 1000))
            center = np.arange(width, len(before) - width + 1)
            start, end = center - width, center + width
            left = sum_voice[center] - sum_voice[start]
            right = sum_voice[end] - sum_voice[center]
            minimum_periodic = max(1, round(.30 * width))
            valid = ((left >= .75 * width) & (right >= .75 * width)
                     & (sum_periodic[center] - sum_periodic[start] >= minimum_periodic)
                     & (sum_periodic[end] - sum_periodic[center] >= minimum_periodic)
                     & (sum_protected[start] == sum_protected[end])
                     & (np.searchsorted(cuts, start, side='right') ==
                        np.searchsorted(cuts, end, side='left')))
            center, left, right = center[valid], left[valid], right[valid]
            first = (self.baseline[center] - self.baseline[center-width]) / left
            second = (self.baseline[center+width] - self.baseline[center]) / right
            audible = np.minimum(first, second) >= MIN_SPEECH_ENERGY
            center, left, right = center[audible], left[audible], right[audible]
            base_gap = 10 * np.log10(second[audible] / first[audible])
            self.windows.append((milliseconds, width, center, left, right, base_gap))

    def prefix(self, energy):
        return np.r_[0., np.cumsum(np.where(self.voiced, energy, 0.))]

    def regressions(self, after, *, changed=()):
        """Register materially worse gaps using the original, supported speech windows."""
        result = []
        measured = self.prefix(after)
        for ms, width, center, left, right, baseline in self.windows:
            first = np.maximum(1e-16, measured[center] - measured[center-width]) / left
            second = np.maximum(1e-16, measured[center+width] - measured[center]) / right
            delta = 10 * np.log10(second / first)
            worse = np.abs(delta) - np.abs(baseline)
            eligible = material_gap_growth(baseline, delta)
            if changed:
                affected = np.zeros(len(center), dtype=bool)
                for start, end in changed:
                    affected |= (center+width > start) & (center-width < end)
                eligible &= affected
            matches = np.flatnonzero(eligible)
            # Adjacent positions usually measure the same rise or fall.
            for run in np.split(matches, np.flatnonzero(np.diff(center[matches]) > 1) + 1):
                if not len(run):
                    continue
                strongest = run[np.argmax(worse[run])]
                frame = int(center[strongest])
                result.append({'frame': frame, 'window_ms': ms, 'frames': [frame-width, frame+width],
                               'before_delta_lu': round(float(baseline[strongest]), 3),
                               'after_delta_lu': round(float(delta[strongest]), 3),
                               'worsening_lu': round(float(worse[strongest]), 3),
                               'blocking': ms >= 160})
        return sorted(result, key=lambda item: (item['frame'], item['window_ms']))
