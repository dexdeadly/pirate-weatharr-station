"""
Night sky page: tonight's stargazing verdict, sky quality, moon, planets,
hour-by-hour cloud and the next meteor shower. Data: pws/night_sky.py.
"""
from __future__ import annotations

from pws import icons_anim, lang, theme
from pws.layers.panels import PanelPage
from pws.utils import fmt_hour

_RATING_COLORS = {"EXCELLENT": theme.VIOLET, "GOOD": theme.ALERT_NONE,
                  "FAIR": theme.AMBER, "POOR": theme.ROSE}


class NightSkyLayer(PanelPage):
    name = "night_sky"
    empty_message = "Night sky data unavailable"

    def paint(self, surface, report: dict) -> None:
        w, h = surface.size
        gap = self.s(22, 1)
        top_h = int(h * 0.56)
        hero_w, planets_w = int(w * 0.29), int(w * 0.30)
        self._hero(surface, (0, 0, hero_w, top_h), report)
        aurora = report.get("aurora")
        self.tiles(surface, (hero_w + gap, 0, w - planets_w - gap, top_h), (
            (lang.tr("Seeing"), report["seeing"], "", theme.CYAN),
            (lang.tr("Transparency"), report["transparency"], "", theme.CYAN),
            (lang.tr("Moonrise"), report["moonrise"], "", theme.VIOLET),
            (lang.tr("Moonset"), report["moonset"], "", theme.VIOLET),
            (lang.tr("Dark Skies"), report["dark"], "", theme.PRECIP),
            (lang.tr("Aurora Chance"), "--" if aurora is None else f"{aurora}%", "", theme.LIME),
        ))
        self._planets(surface, (w - planets_w, 0, w, top_h), report.get("planets") or [])
        split = int(w * 0.66)
        self._hours(surface, (0, top_h + gap, split, h), report.get("hours") or [])
        self._shower(surface, (split + gap, top_h + gap, w, h), report.get("shower") or {})

    def _hero(self, surface, box, report: dict) -> None:
        x0, y0, x1, y1 = box
        draw = self.panel(surface, box)
        pad = self.s(28)
        room = (x1 - x0) - pad * 2
        self.heading(draw, (x0 + pad, y0 + pad), lang.tr("STARGAZING TONIGHT"), room)
        rating = str(report.get("rating") or "--")
        self.text(draw, (x0 + pad, y0 + pad + self.s(30)), lang.tr(rating), 72, room,
                  weight="black", fill=_RATING_COLORS.get(rating, theme.TEXT_MUTED))
        cloud = report.get("cloud")
        self.text(draw, (x0 + pad, y0 + pad + self.s(124)),
                  lang.tr("Cloud cover {p}", p="--" if cloud is None else f"{cloud}%"),
                  28, room, weight="medium", fill=theme.TEXT_MUTED)
        size = self.s(110, 8)
        my = y1 - pad - size
        surface.alpha_composite(icons_anim.moon_phase_image(report["moon_phase"], size),
                                (x0 + pad, my))
        left = x0 + pad + size + self.s(22)
        self.heading(draw, (left, my + self.s(18)), lang.tr("MOON"), x1 - pad - left)
        self.text(draw, (left, my + self.s(44)), lang.tr("{p}% lit", p=report["moon_lit"]),
                  36, x1 - pad - left)

    def _planets(self, surface, box, planets: list) -> None:
        x0, y0, x1, y1 = box
        draw = self.panel(surface, box)
        pad = self.s(28)
        room = (x1 - x0) - pad * 2
        self.heading(draw, (x0 + pad, y0 + pad), lang.tr("PLANETS TONIGHT"), room)
        top = y0 + pad + self.s(38)
        if not planets:
            self.text(draw, (x0 + pad, top), lang.tr("None visible"), 28, room,
                      weight="medium", fill=theme.TEXT_MUTED)
            return
        row_h = (y1 - pad - top) // 5
        for i, planet in enumerate(planets[:5]):
            cy = top + row_h * i + row_h // 2
            y = theme.top_for_center(theme.font(self.s(30, 9), "bold"), cy)
            self.text(draw, (x0 + pad, y), planet["name"], 30, int(room * 0.36))
            self.text(draw, (x1 - pad, y + self.s(5)), f"{planet['when']} · {planet['direction']}",
                      24, int(room * 0.6), weight="medium", fill=theme.TEXT_MUTED, align="right")

    def _hours(self, surface, box, hours: list) -> None:
        x0, y0, x1, y1 = box
        draw = self.panel(surface, box)
        pad = self.s(28)
        room = (x1 - x0) - pad * 2
        self.heading(draw, (x0 + pad, y0 + pad), lang.tr("CLEAR SKY BY HOUR"), room)
        if len(hours) > 16:         # polar night: every other hour
            hours = hours[::2]
        if not any(h["cloud"] is not None for h in hours):
            self.text(draw, (x0 + pad, y0 + pad + self.s(44)),
                      lang.tr("Hourly data unavailable") if hours else lang.tr("No darkness tonight"),
                      28, room, weight="medium", fill=theme.TEXT_MUTED)
            return
        name_h = theme.line_height(theme.font(self.s(20, 8), "medium"))
        value_h = theme.line_height(theme.font(self.s(20, 8), "bold"))
        base = y1 - pad - name_h - self.s(6)
        space = base - (y0 + pad + self.s(36)) - value_h - self.s(4)
        col = room / len(hours)
        for i, hour in enumerate(hours):
            bx0, bx1 = int(x0 + pad + col * i + col * 0.14), int(x0 + pad + col * (i + 1) - col * 0.14)
            cx = (bx0 + bx1) // 2
            self.text(draw, (cx, base + self.s(6)), fmt_hour(hour["at"]), 20, int(col),
                      weight="medium", fill=theme.TEXT_DIM, align="center")
            if hour["cloud"] is None:
                continue
            clear = 1 - max(0.0, min(1.0, hour["cloud"]))
            height = max(self.s(4, 2), int(space * clear))
            # Twilight hours are dimmed: clear, but not yet dark.
            color = theme.VIOLET if hour["dark"] else theme.with_alpha(theme.VIOLET, 110)
            draw.rectangle((bx0, base - height, bx1, base), fill=color)
            self.text(draw, (cx, base - height - value_h - self.s(2)), f"{clear * 100:.0f}%", 20,
                      int(col), fill=theme.TEXT_MUTED, align="center")

    def _shower(self, surface, box, shower: dict) -> None:
        x0, y0, x1, y1 = box
        draw = self.panel(surface, box)
        pad = self.s(28)
        room = (x1 - x0) - pad * 2
        self.heading(draw, (x0 + pad, y0 + pad), lang.tr("NEXT METEOR SHOWER"), room)
        if not shower:
            return
        y = y0 + pad + self.s(32)
        self.text(draw, (x0 + pad, y), shower["name"], 44, room)
        days = shower["days"]
        when = (lang.tr("Peaks tonight") if days == 0 else lang.tr("Peaks tomorrow") if days == 1
                else lang.tr("Peaks {date} · in {n} days", date=shower["date"], n=days))
        self.text(draw, (x0 + pad, y + self.s(60)), when, 26, room, weight="medium", fill=theme.ACCENT)
        self.text(draw, (x0 + pad, y + self.s(98)),
                  lang.tr("Up to {n} an hour in dark skies", n=shower["rate"]),
                  24, room, weight="medium", fill=theme.TEXT_MUTED)
