"""Header column 3: the current temperature, always on screen."""
from __future__ import annotations

from typing import Any, Callable, Dict

from PIL import ImageDraw

from pws import lang, layout, theme
from pws.core.layer import Layer
from pws.layers.anim_icons import AnimatedIconsMixin


class HeaderCurrentLayer(AnimatedIconsMixin, Layer):
    """
    Persistent "currently" readout in the header band.

    This used to be a small pill tucked under the clock, which floated over the
    alert banner and was hard to read at a glance. It now occupies its own
    header column, aligned to the same label/body baselines as the other three.
    """

    name = "header_current"

    def __init__(
        self,
        *,
        x: int,
        y: int,
        w: int,
        h: int,
        get_data: Callable[[], Dict[str, Any]],
        min_interval: float = 5.0,
        scale: float = 1.0,
    ) -> None:
        super().__init__(x, y, w, h, min_interval=min_interval, scale=scale)
        self.get_data = get_data
        self._init_icons()
        self.min_interval = self._icon_interval()

    def tick(self, now: float):
        try:
            data = self.get_data() or {}
        except Exception:
            data = {}

        temp = str(data.get("temp_display") or "--°")
        unit = str(data.get("temp_unit") or "F")
        summary = str(data.get("summary") or "")
        feels = str(data.get("feels_display") or "")
        icon_key = str(data.get("icon") or "clear-day")
        temp_f = data.get("temp_f")

        state = (temp, unit, summary, feels, icon_key)

        def draw_static() -> None:
            self._paint(temp, unit, summary, feels, icon_key, temp_f)

        return self._render_with_icons(now, state, draw_static)

    def _paint(self, temp: str, unit: str, summary: str, feels: str,
               icon_key: str, temp_f) -> None:
        surface = self.surface
        surface.paste((0, 0, 0, 0), (0, 0, *surface.size))
        draw = ImageDraw.Draw(surface, "RGBA")

        w = self.surface.width
        cx = w // 2

        # Column label, on the shared baseline.
        label_font = theme.font(self.s(layout.LABEL_SIZE, 8), "semibold")
        theme.tracked_center(draw, cx, theme.top_for_caps(label_font, self.s(layout.ROW_LABEL) - self.bounds[1]),
                             lang.tr("CURRENTLY"), label_font, fill=theme.TEXT_DIM,
                             tracking=self.s(3, 1))

        middle = self.s(layout.ROW_MAIN) - self.bounds[1]
        color = theme.temp_color(temp_f)

        # Measure the icon + temperature + unit row, then centre it as a group.
        icon_size = self.s(62, 1)
        temp_font = theme.font(self.s(layout.MAIN_SIZE, 17), "black")
        unit_font = theme.font(self.s(26, 10), "bold")
        temp_w = theme.text_width(draw, temp, temp_font)
        unit_w = theme.text_width(draw, unit, unit_font)

        row_w = temp_w + self.s(4) + unit_w + icon_size + self.s(12)

        x = max(0, cx - row_w // 2)
        self._register_icon(x, middle - icon_size // 2, icon_size, icon_key)
        x += icon_size + self.s(12)

        top = theme.top_for_caps(temp_font, middle)
        draw.text((x, top), temp, font=temp_font, fill=color)
        # The unit hangs from the top of the digits.
        unit_y = top + temp_font.getbbox("H")[1] - unit_font.getbbox("H")[1]
        draw.text((x + temp_w + self.s(4), unit_y), unit,
                  font=unit_font, fill=theme.with_alpha(color, 210))

        # Condition + feels-like on one muted line beneath, also centred.
        detail = summary
        if feels and feels not in ("--°F", "--°C"):
            feels_label = lang.tr("Feels")
            detail = f"{summary} · {feels_label} {feels}" if summary else f"{feels_label} {feels}"
        if detail:
            text, font, tracking = theme.fit_tracked(
                draw, detail.upper(), w,
                [(theme.font(self.s(size, 8), "medium"), self.s(1, 1)) for size in layout.DETAIL_SIZES])
            theme.tracked_center(
                draw, cx, theme.top_for_caps(font, self.s(layout.ROW_DETAIL) - self.bounds[1]),
                text, font, fill=theme.TEXT_MUTED, tracking=tracking)
