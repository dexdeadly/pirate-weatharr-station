"""NOAA space weather pictures, side by side. Data: pws/space_weather.py."""
from __future__ import annotations

from PIL import Image

from pws import lang, theme
from pws.layers.panels import PanelPage


class SpaceImagesLayer(PanelPage):
    """
    ``get_report`` supplies ``images``: a list of (heading, picture or None).
    ``split`` is the share of the width given to the first.
    """

    name = "space_images"
    empty_message = "Space weather data unavailable"

    def __init__(self, *args, split: float = 0.5, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.split = split

    def paint(self, surface, report: dict) -> None:
        w, h = surface.size
        gap = self.s(22, 1)
        x = 0
        shares = (self.split, 1 - self.split)
        for (title, picture), share in zip(report["images"], shares):
            right = min(w, x + int((w - gap) * share))
            self._picture(surface, (x, 0, right, h), title, picture)
            x = right + gap

    def _picture(self, surface, box, title: str, picture) -> None:
        x0, y0, x1, y1 = box
        draw = self.panel(surface, box, sunken=True)
        pad = self.s(20)
        room = (x1 - x0) - pad * 2
        self.heading(draw, (x0 + pad, y0 + pad), lang.tr(title), room)
        top = y0 + pad + self.s(36)
        if picture is None:
            self.text(draw, (x0 + pad, top), lang.tr("Image unavailable"), 28, room,
                      weight="medium", fill=theme.TEXT_MUTED)
            return
        tall = y1 - pad - top
        ratio = min(room / picture.width, tall / picture.height)
        size = (max(1, int(picture.width * ratio)), max(1, int(picture.height * ratio)))
        surface.paste(picture.resize(size, Image.LANCZOS),
                      (x0 + pad + (room - size[0]) // 2, top + (tall - size[1]) // 2))
