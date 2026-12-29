"""
Space weather page for amateur radio operators.

Top row: solar flux with the A and K indices, a grid of live readings, and
NOAA's radio blackout / radiation / geomagnetic storm scales. Bottom row: two
days of K index, and estimated HF band conditions. Data: pws/space_weather.py.
"""
from __future__ import annotations

from PIL import ImageDraw

from pws import lang, theme
from pws.layers.panels import PanelPage
from pws.utils import fmt_time, to_local, weekday_abbr

_BAND_COLORS = {"GOOD": theme.ALERT_NONE, "FAIR": theme.AMBER, "POOR": theme.ROSE}


def _level_color(level):
    """Colour for a NOAA R/S/G level."""
    if level is None:
        return theme.TEXT_DIM
    return theme.ALERT_NONE if level == 0 else theme.AMBER if level <= 2 else theme.ROSE


def _kp_color(kp: float):
    return theme.ALERT_NONE if kp < 4 else theme.AMBER if kp < 5 else theme.ROSE


def _show(value, digits: int = 0) -> str:
    return "--" if value is None else f"{value:.{digits}f}"


class SpaceWeatherLayer(PanelPage):
    name = "space_weather"
    empty_message = "Space weather data unavailable"

    def paint(self, surface, report: dict) -> None:
        w, h = surface.size
        gap = self.s(22, 1)
        top_h = int(h * 0.52)
        hero_w, scales_w = int(w * 0.27), int(w * 0.33)
        self._hero(surface, (0, 0, hero_w, top_h), report)
        self._readings(surface, (hero_w + gap, 0, w - scales_w - gap, top_h), report)
        self._scales(surface, (w - scales_w, 0, w, top_h), report.get("scales") or {})
        split = int(w * 0.56)
        self._history(surface, (0, top_h + gap, split, h), report.get("history") or [])
        self._bands(surface, (split + gap, top_h + gap, w, h), report.get("bands") or [])

    def _hero(self, surface, box, report: dict) -> None:
        x0, y0, x1, y1 = box
        draw = self.panel(surface, box)
        pad = self.s(28)
        room = (x1 - x0) - pad * 2
        self.heading(draw, (x0 + pad, y0 + pad), lang.tr("SOLAR FLUX"), room)
        used = self.text(draw, (x0 + pad, y0 + pad + self.s(24)), _show(report.get("sfi")),
                         104, room - self.s(70), weight="black")
        self.text(draw, (x0 + pad + used + self.s(12), y0 + pad + self.s(86)), "SFU",
                  30, self.s(70), fill=theme.TEXT_MUTED)
        half = room // 2
        kp = report.get("kp")
        label_y = y1 - pad - self.s(98)
        draw.line((x0 + pad, label_y - self.s(16), x1 - pad, label_y - self.s(16)),
                  fill=theme.CARD_BORDER, width=self.s(2, 1))
        for i, (name, value, color) in enumerate((
            (lang.tr("A INDEX"), _show(report.get("a")), theme.TEXT),
            (lang.tr("K INDEX"), _show(kp, 1), theme.TEXT if kp is None else _kp_color(kp)),
        )):
            x = x0 + pad + i * half
            self.heading(draw, (x, label_y), name, half - self.s(12))
            self.text(draw, (x, label_y + self.s(26)), value, 56, half - self.s(12), fill=color)

    def _readings(self, surface, box, report: dict) -> None:
        bz = report.get("bz")
        # Southward (negative) Bz lets the solar wind disturb Earth's field.
        polarity = "" if bz is None else lang.tr("Southward") if bz < 0 else lang.tr("Northward")
        wind = report.get("wind")
        self.tiles(surface, box, (
            (lang.tr("X-ray Flux"), str(report.get("xray") or "--"), lang.tr("Flare class"), theme.AMBER),
            (lang.tr("Solar Wind"), "--" if wind is None else f"{wind:.0f} km/s", "", theme.CYAN),
            (lang.tr("IMF Bz"), "--" if bz is None else f"{bz:+.0f} nT", polarity, theme.VIOLET),
            (lang.tr("Geomagnetic Field"), lang.tr(str(report.get("field") or "--")), "", theme.LIME),
        ))

    def _scales(self, surface, box, scales: dict) -> None:
        x0, y0, x1, y1 = box
        draw = self.panel(surface, box)
        pad = self.s(28)
        self.heading(draw, (x0 + pad, y0 + pad), lang.tr("NOAA SCALES"), (x1 - x0) - pad * 2)

        def odds(value):
            return "" if value is None else lang.tr("Next 24 h: {p}% chance", p=value)

        storm = scales.get("G_next")
        rows = (
            ("R", lang.tr("Radio Blackouts"), odds(scales.get("R_chance"))),
            ("S", lang.tr("Radiation Storms"), odds(scales.get("S_chance"))),
            ("G", lang.tr("Geomagnetic Storms"),
             "" if storm is None else lang.tr("Next 24 h: {level}",
                                              level=f"G{storm}" if storm else lang.tr("none expected"))),
        )
        top = y0 + pad + self.s(38)
        row_h = (y1 - pad - top) // len(rows)
        chip = min(self.s(70, 1), row_h - self.s(10))
        for i, (letter, name, outlook) in enumerate(rows):
            level = scales.get(letter)
            cy = top + row_h * i + row_h // 2
            box_y = cy - chip // 2
            draw.rectangle((x0 + pad, box_y, x0 + pad + chip, box_y + chip), fill=_level_color(level))
            chip_font = theme.font(int(chip * 0.46), "black")
            theme.text_center(draw, x0 + pad + chip // 2, theme.top_for_center(chip_font, cy),
                              letter + ("-" if level is None else str(level)), chip_font,
                              fill=theme.TEXT_ON_ACCENT)
            left = x0 + pad + chip + self.s(18)
            room = x1 - pad - left
            self.text(draw, (left, cy - self.s(32)), name, 26, room)
            self.text(draw, (left, cy + self.s(2)), outlook, 20, room,
                      weight="medium", fill=theme.TEXT_MUTED)

    def _history(self, surface, box, history: list) -> None:
        x0, y0, x1, y1 = box
        draw = self.panel(surface, box)
        pad = self.s(28)
        self.heading(draw, (x0 + pad, y0 + pad), lang.tr("PLANETARY K INDEX · LAST 48 HOURS"),
                     (x1 - x0) - pad * 2)
        if not history:
            self.text(draw, (x0 + pad, y0 + pad + self.s(44)), "--", 32, self.s(100),
                      fill=theme.TEXT_MUTED)
            return
        name_h = theme.line_height(theme.font(self.s(18, 8), "medium"))
        value_h = theme.line_height(theme.font(self.s(20, 8), "bold"))
        base = y1 - pad - name_h - self.s(8)
        space = base - (y0 + pad + self.s(36)) - value_h - self.s(4)
        col = ((x1 - x0) - pad * 2) / len(history)
        # Storm threshold (Kp 5) for reference.
        line_y = base - int(space * 5 / 9)
        draw.line((x0 + pad, line_y, x1 - pad, line_y),
                  fill=theme.with_alpha(theme.ROSE, 90), width=self.s(2, 1))
        for i, row in enumerate(history):
            kp = float(row["kp"])
            bx0, bx1 = int(x0 + pad + col * i + col * 0.16), int(x0 + pad + col * (i + 1) - col * 0.16)
            height = max(self.s(4, 2), int(space * min(kp, 9.0) / 9))
            draw.rectangle((bx0, base - height, bx1, base), fill=_kp_color(kp))
            cx = (bx0 + bx1) // 2
            self.text(draw, (cx, base - height - value_h - self.s(2)), f"{kp:.0f}", 20,
                      int(col), align="center", fill=theme.TEXT_MUTED)
            if i % 4 == 0:
                at = to_local(row["at"])
                self.text(draw, (bx0, base + self.s(8)), f"{weekday_abbr(at)} {fmt_time(at)}".upper(),
                          18, int(col * 3.8), weight="medium", fill=theme.TEXT_DIM)

    def _bands(self, surface, box, bands: list) -> None:
        x0, y0, x1, y1 = box
        draw: ImageDraw.ImageDraw = self.panel(surface, box)
        pad = self.s(28)
        room = (x1 - x0) - pad * 2
        self.heading(draw, (x0 + pad, y0 + pad), lang.tr("HF BANDS · ESTIMATE"), int(room * 0.5))
        day_x, night_x = x0 + pad + int(room * 0.65), x0 + pad + int(room * 0.89)
        for cx, name in ((day_x, lang.tr("Day")), (night_x, lang.tr("Night"))):
            self.text(draw, (cx, y0 + pad), name.upper(), 20, int(room * 0.22), align="center",
                      weight="semibold", fill=theme.TEXT_DIM)
        top = y0 + pad + self.s(36)
        if not bands:
            self.text(draw, (x0 + pad, top), "--", 32, room, fill=theme.TEXT_MUTED)
            return
        row_h = (y1 - pad - top) // len(bands)
        for i, row in enumerate(bands):
            cy = top + row_h * i + row_h // 2
            if i % 2 == 0:
                draw.rectangle((x0 + pad - self.s(10), cy - row_h // 2, x1 - pad + self.s(10),
                                cy + row_h // 2), fill=theme.with_alpha(theme.TEXT, 8))
            y = theme.top_for_center(theme.font(self.s(28, 9), "bold"), cy)
            self.text(draw, (x0 + pad, y), row["band"], 28, int(room * 0.48))
            for cx, rating in ((day_x, row["day"]), (night_x, row["night"])):
                self.text(draw, (cx, y), lang.tr(rating), 28, int(room * 0.22), align="center",
                          fill=_BAND_COLORS[rating])
