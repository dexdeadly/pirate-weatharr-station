"""Shared pieces for pages laid out as a grid of data panels."""
from __future__ import annotations

from typing import Any, Callable, Dict, Optional, Sequence

from PIL import Image, ImageDraw

from pws import lang, theme
from pws.core.layer import Layer


class PanelPage(Layer):
    """
    A page drawn from one report dict. Repaints only when the report changes;
    shows ``empty_message`` until it has ``available`` set.
    """

    empty_message = "Data unavailable"

    def __init__(self, x: int, y: int, w: int, h: int,
                 get_report: Callable[[], Optional[Dict[str, Any]]],
                 min_interval: float = 20.0, scale: float = 1.0) -> None:
        super().__init__(x, y, w, h, min_interval=min_interval, scale=scale)
        self.get_report = get_report
        self._state: Any = None

    def tick(self, now: float):
        try:
            report = self.get_report() or {}
        except Exception:
            report = {}
        state = repr(sorted(report.items()))
        if state == self._state and self._last_hash is not None:
            return []
        self._state = state
        surface = self.surface
        surface.paste((0, 0, 0, 0), (0, 0, *surface.size))
        if report.get("available"):
            self.paint(surface, report)
        else:
            draw = self.panel(surface, (0, 0, *surface.size))
            self.text(draw, (self.s(32), self.s(28)), lang.tr(self.empty_message),
                      32, surface.width - self.s(64), weight="medium", fill=theme.TEXT_MUTED)
        return self._mark_all_dirty_if_changed()

    def paint(self, surface: Image.Image, report: dict) -> None:
        raise NotImplementedError

    # -- drawing helpers --------------------------------------------------

    def panel(self, surface, box, *, sunken: bool = False) -> ImageDraw.ImageDraw:
        theme.card(surface, box,
                   fill=theme.CARD_FILL_SUNKEN if sunken else theme.CARD_FILL,
                   gradient_to=None if sunken else theme.CARD_FILL_SUNKEN,
                   border=theme.CARD_BORDER, border_width=self.s(2, 1),
                   shadow=not sunken, shadow_spread=self.s(12, 2))
        return ImageDraw.Draw(surface, "RGBA")

    def text(self, draw, xy, text: str, size: int, room: int, *, weight: str = "bold",
             fill: Sequence[int] = theme.TEXT, align: str = "left") -> int:
        """
        Draw one line no wider than ``room`` pixels: smaller type first, then
        cut short with an ellipsis. ``xy`` is the top left, centre or right
        depending on ``align``. Returns the width drawn.
        """
        text = str(text)
        for step in (1.0, 0.88, 0.76, 0.66):
            fnt = theme.font(self.s(size * step, 8), weight)
            if theme.text_width(draw, text, fnt) <= room:
                break
        else:
            while len(text) > 1 and theme.text_width(draw, text + "…", fnt) > room:
                text = text[:-1].rstrip()
            text += "…"
        width = theme.text_width(draw, text, fnt)
        x = xy[0] - (width if align == "right" else width // 2 if align == "center" else 0)
        # Keep the baseline where full-size type would have put it.
        drop = theme.line_height(theme.font(self.s(size, 8), weight)) - theme.line_height(fnt)
        draw.text((int(x), int(xy[1] + drop * 0.8)), text, font=fnt, fill=tuple(fill))
        return width

    def heading(self, draw, xy, text: str, room: int, *, size: int = 20,
                fill: Sequence[int] = theme.TEXT_DIM) -> None:
        """Small letter-spaced capitals, stepped down to fit ``room``."""
        text, fnt, tracking = theme.fit_tracked(
            draw, text.upper(), room,
            [(theme.font(self.s(size * step, 8), "semibold"), self.s(track, 1))
             for step, track in ((1.0, 2), (0.9, 1), (0.8, 1), (0.7, 0))])
        theme.tracked_text(draw, xy, text, fnt, fill=fill, tracking=tracking)

    def tiles(self, surface, box, tiles: Sequence[tuple], cols: int = 2) -> None:
        """Grid of (name, value, detail, accent colour) tiles filling ``box``."""
        x0, y0, x1, y1 = box
        gap = self.s(16, 1)
        rows = -(-len(tiles) // cols)
        tw = ((x1 - x0) - gap * (cols - 1)) // cols
        th = ((y1 - y0) - gap * (rows - 1)) // rows
        for i, (name, value, detail, accent) in enumerate(tiles):
            tx, ty = x0 + (i % cols) * (tw + gap), y0 + (i // cols) * (th + gap)
            draw = self.panel(surface, (tx, ty, tx + tw, ty + th), sunken=True)
            pad = self.s(16)
            theme.accent_rule(draw, tx + pad, ty + pad, self.s(4), th - pad * 2, color=accent)
            left = tx + pad + self.s(16)
            room = tx + tw - pad - left
            label_h = theme.line_height(theme.font(self.s(18, 8), "semibold"))
            value_h = theme.line_height(theme.font(self.s(34, 12), "bold"))
            detail_h = theme.line_height(theme.font(self.s(20, 8), "medium")) if detail else 0
            top = ty + max(self.s(8), (th - label_h - value_h - detail_h) // 2)
            self.heading(draw, (left, top), name, room, size=18)
            self.text(draw, (left, top + label_h), value, 34, room)
            if detail:
                self.text(draw, (left, top + label_h + value_h), detail, 20, room,
                          weight="medium", fill=theme.TEXT_MUTED)
