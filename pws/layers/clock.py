"""Header column 4: local time and date."""
# Adapted from WeatharrStation by OkinawaBoss:
#   https://github.com/OkinawaBoss/WeatharrStation
#   (originally weatherstream/layers/clock.py)
# See NOTICE.md for provenance and licensing status.
from __future__ import annotations

from PIL import ImageDraw

from pws import lang, layout, theme
from pws.core.layer import Layer
from pws.utils import clock_24h, full_date, now_local


class ClockLayer(Layer):
    """
    Time and date, centred in the last header column.

    Repaints only when a rendered string changes, so it costs one redraw per
    second rather than one per output frame. The current temperature used to
    live here as a pill; it now has its own column (see HeaderCurrentLayer).
    """

    name = "clock"

    def __init__(
        self,
        *,
        x: int,
        y: int,
        w: int,
        h: int,
        min_interval: float = 1.0,
        scale: float = 1.0,
    ) -> None:
        super().__init__(x, y, w, h, min_interval=min_interval, scale=scale)
        self._state: tuple | None = None

    def tick(self, now: float):
        dt = now_local()
        if clock_24h():
            time_str, ampm = dt.strftime("%H:%M"), ""
        else:
            time_str, ampm = dt.strftime("%I:%M").lstrip("0"), dt.strftime("%p")
        secs_str = dt.strftime("%S")
        date_str = full_date(dt).replace(" 0", " ")

        state = (time_str, secs_str, ampm, date_str)
        if state == self._state:
            return []
        self._state = state

        surface = self.surface
        surface.paste((0, 0, 0, 0), (0, 0, *surface.size))
        draw = ImageDraw.Draw(surface, "RGBA")
        right = surface.width

        w = surface.width
        cx = w // 2

        # Column label, on the shared baseline.
        label_font = theme.font(self.s(layout.LABEL_SIZE, 8), "semibold")
        theme.tracked_center(draw, cx, theme.top_for_caps(label_font, self.s(layout.ROW_LABEL) - self.bounds[1]),
                             lang.tr("LOCAL TIME"), label_font, fill=theme.TEXT_DIM,
                             tracking=self.s(3, 1))

        middle = self.s(layout.ROW_MAIN) - self.bounds[1]
        time_font = theme.font(self.s(layout.MAIN_SIZE, 17), "bold")
        small_font = theme.font(self.s(23, 9), "semibold")

        # Seconds and meridiem stack to the right of the big hours:minutes;
        # measure the pair, then centre the whole group in the column.
        stack_w = max(theme.text_width(draw, secs_str, small_font),
                      theme.text_width(draw, ampm, small_font))
        time_w = theme.text_width(draw, time_str, time_font)
        row_w = time_w + self.s(10) + stack_w
        x0 = max(0, cx - row_w // 2)

        top = theme.top_for_caps(time_font, middle)
        draw.text((x0, top), time_str, font=time_font, fill=theme.TEXT)
        # AM/PM hangs from the top of the digits; seconds stand on their base.
        _, big_top, _, big_base = time_font.getbbox("H")
        _, small_top, _, small_base = small_font.getbbox("H")
        sx = x0 + time_w + self.s(10)
        if ampm:
            draw.text((sx, top + big_top - small_top), ampm, font=small_font, fill=theme.ACCENT)
        draw.text((sx, top + big_base - small_base), secs_str, font=small_font,
                  fill=theme.TEXT_DIM)

        text, font, tracking = theme.fit_tracked(
            draw, date_str.upper(), w,
            [(theme.font(self.s(size, 8), "medium"), self.s(1, 1)) for size in layout.DETAIL_SIZES])
        theme.tracked_center(
            draw, cx, theme.top_for_caps(font, self.s(layout.ROW_DETAIL) - self.bounds[1]),
            text, font, fill=theme.TEXT_MUTED, tracking=tracking)

        return self._mark_all_dirty_if_changed()
