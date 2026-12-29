"""Animated satellite cloud page. Data: pws/cloud_map.py."""
from __future__ import annotations

from collections import deque

from pws import cloud_map, lang, theme
from pws.layers.radar import RadarLayer


class CloudLayer(RadarLayer):
    name = "cloud_map"
    waiting_text = "Acquiring satellite imagery…"
    badge_label = "SATELLITE"

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, get_source=lambda: cloud_map.ATTRIBUTION, **kwargs)
        self.frames = deque(maxlen=cloud_map.FRAMES)
        self.labels = deque(maxlen=cloud_map.FRAMES)

    def _draw_legend(self, draw) -> None:
        """What the picture can't show, bottom left."""
        text = lang.tr("Infrared: whiter is higher, colder cloud. Low cloud and fog may not show.")
        font = theme.font(self.s(20, 8), "medium")
        pad = self.s(12, 2)
        x, y1 = self.s(24), self.surface.height - self.s(24)
        y0 = y1 - theme.line_height(font) - pad * 2
        draw.rectangle((x, y0, x + theme.text_width(draw, text, font) + pad * 2, y1),
                       fill=(8, 12, 24, 200))
        draw.text((x + pad, y0 + pad), text, font=font, fill=theme.TEXT_MUTED)
