"""Select a window and sample the source on a bounded constant-rate grid."""

from bisect import bisect_right
from dataclasses import dataclass
from fractions import Fraction
from itertools import accumulate
from math import ceil

MAX_DURATION_MS = 3000
MAX_FPS = 30


@dataclass(frozen=True)
class Window:
    start_ms: int
    end_ms: int

    @property
    def duration_ms(self) -> int:
        return self.end_ms - self.start_ms


def select_window(duration_ms: int) -> Window:
    return Window(0, min(duration_ms, MAX_DURATION_MS))


@dataclass(frozen=True)
class Grid:
    count: int
    rate: Fraction
    indices: tuple[int, ...]


def grids(durations: list[int], window: Window) -> list[Grid]:
    ends = list(accumulate(durations))
    span = window.duration_ms
    max_count = max(1, span * MAX_FPS // 1000)
    cuts = [end - window.start_ms for end in ends if window.start_ms < end < window.end_ms]
    visible_delays = durations[bisect_right(ends, window.start_ms):bisect_right(ends, window.end_ms - 1) + 1]
    step = max(1000 / MAX_FPS, min(visible_delays))

    # Evaluate quantization of the actual boundaries. A sub-millisecond tie
    # favors the grid with fewer frames and avoids inserting needless holds.
    def displacement(count: int) -> float:
        interval = span / count
        return sum(abs(cut - round(cut / interval) * interval) for cut in cuts) / max(1, len(cuts))

    nominal = min(max_count, max(1, round(span / step)))
    # Stay close to the useful source cadence first. Faster grids are helpful
    # for variable delays if the improvement in boundary placement is real.
    if sum(delay * MAX_FPS < 1000 for delay in visible_delays) * 2 >= len(visible_delays):
        count = max_count
    elif len(set(visible_delays)) == 1:
        count = nominal
    else:
        counts = range(max(1, ceil(nominal * 0.8)), max_count + 1)
        errors = {candidate: displacement(candidate) for candidate in counts}
        best = min(errors.values())
        count = next(candidate for candidate in counts if errors[candidate] <= best + 1.0)

    # The lower grid is available only as a measured compression alternative.
    alternative = min(count - 1, round(count * 0.75))
    choices = [count]
    if alternative >= 2 and count - alternative >= 2:
        choices.append(alternative)
    result = []
    for count in choices:
        # WebM stores packet times in milliseconds. Rounding the last PTS
        # and frame duration independently can add 1 ms at fractional rates.
        max_length_count = MAX_FPS * MAX_DURATION_MS // 1000
        mux_span = span - 1 if span == MAX_DURATION_MS and span % count and count != max_length_count else span
        rate = min(Fraction(MAX_FPS), Fraction(count * 1000, mux_span))
        indices = tuple(bisect_right(ends, window.start_ms + (2 * i + 1) * span / (2 * count))
                        for i in range(count))
        result.append(Grid(count, rate, indices))
    return result
