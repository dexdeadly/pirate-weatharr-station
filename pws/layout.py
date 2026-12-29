"""
Shared header geometry.

The header is a four-column band. Chrome paints columns 1 and 2 plus the
dividers; the current-conditions and clock layers each own one of the remaining
columns. Everything derives from this one function so the columns can never
drift out of alignment with each other.

    | 1 identity | 2 page title | 3 currently | 4 local time |
"""
from __future__ import annotations

from typing import Callable

#: Header band height in design units (1920x1080 reference).
HEADER_H = 176

#: Top of the page content cards, and the alert bar that sits in the gap
#: between the header and them.
CONTENT_TOP = 262
ALERT_BAR_H = 56


def alert_bar_y(s: Callable[..., int]) -> int:
    """
    Top of the alert bar, centred in the header-to-content gap.

    Worked out in output pixels (after scaling) so both gaps stay equal - to
    within one pixel of rounding - at every resolution, and stay equal if any
    of the three measurements changes.
    """
    header = s(HEADER_H)
    gap = s(CONTENT_TOP) - header - s(ALERT_BAR_H, 1)
    return header + max(0, gap) // 2

#: The three rows every header column sits on. Each is the y of the middle of
#: its capitals and digits (see theme.top_for_caps), so type of any size lines
#: up. The rows are evenly spaced and centred in the band.
ROW_LABEL = 37    # small caps column label
ROW_MAIN = 85     # title, temperature, time
ROW_DETAIL = 135  # location, conditions, date
#: Top of the label row's letters to the bottom of the detail row's: the
#: logo and the dividers span exactly this.
BAND_TOP = 30
BAND_BOTTOM = 143

#: Same type for the same row in every column.
LABEL_SIZE = 18
MAIN_SIZE = 62
DETAIL_SIZES = (22, 20, 18, 16, 14)   # largest that fits

_PAD_LEFT = 48
_PAD_RIGHT = 48
_GAP = 36

#: Relative widths: identity, page title, currently, local time.
#: Equal quarters, so the band reads as an even four-up grid. Content is
#: centred in columns 2 to 4; column 1 starts flush with the left edge of the
#: content cards below.
_WEIGHTS = (0.25, 0.25, 0.25, 0.25)


def header_columns(width: int, s: Callable[..., int]) -> list[tuple[int, int]]:
    """
    Return ``[(x, width), ...]`` for the four header columns.

    ``s`` is the caller's scale helper (``Layer.s``) so the same layout holds at
    480p through 4K.
    """
    left = s(_PAD_LEFT)
    right = max(left + 4, width - s(_PAD_RIGHT))
    gap = s(_GAP)
    available = max(4, (right - left) - gap * 3)

    widths = [max(1, int(available * w)) for w in _WEIGHTS]
    # Give any rounding remainder to the last column so it ends flush right.
    widths[-1] = max(1, available - sum(widths[:-1]))

    columns: list[tuple[int, int]] = []
    x = left
    for w in widths:
        columns.append((x, w))
        x += w + gap
    return columns


def divider_positions(width: int, s: Callable[..., int]) -> list[int]:
    """X coordinates of the hairlines sitting in each inter-column gap."""
    columns = header_columns(width, s)
    gap = s(_GAP)
    return [x + w + gap // 2 for x, w in columns[:-1]]
