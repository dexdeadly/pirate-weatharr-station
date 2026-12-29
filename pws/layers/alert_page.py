"""Full page for a weather alert that has just been issued."""
from __future__ import annotations

import re

from pws import lang, normalize, theme
from pws.layers.panels import PanelPage

#: Lines that repeat what the page already shows in large type.
_REPEATS = re.compile(r"^(the )?national weather service\b.*\bhas (issued|extended) (a|an|the)$|^\*? ?until \d", re.I)


def paragraphs(text: str) -> list[str]:
    """NWS bulletins are wrapped at 66 columns; undo that, keep paragraphs."""
    out = []
    for block in re.split(r"\n\s*\n|\n(?=\* )", str(text or "")):
        block = " ".join(block.split())
        if block and not _REPEATS.match(block):
            # "* WHAT...Minor flooding" -> "WHAT: Minor flooding"
            out.append(re.sub(r"^([A-Z][A-Z ]+)\.\.\.", r"\1: ", block.removeprefix("* ")))
    return out


class AlertPageLayer(PanelPage):
    name = "alert_page"

    def paint(self, surface, report: dict) -> None:
        alert = report["alert"]
        w, h = surface.size
        color = theme.alert_level_color(alert.get("level"))
        pad, band = self.s(36), self.s(132)
        draw = self.panel(surface, (0, 0, w, h))
        draw.rectangle((0, 0, w - 1, h - 1), outline=color, width=self.s(6, 2))
        draw.rectangle((0, 0, w - 1, band), fill=color)

        until = str(alert.get("expires") or "")
        right = w - pad
        if until and until != "--":
            text = lang.tr("until {when}", when=until).upper()
            fnt = theme.font(self.s(34, 10), "bold")
            draw.text((right - theme.text_width(draw, text, fnt), theme.top_for_caps(fnt, band / 2)),
                      text, font=fnt, fill=theme.TEXT_ON_ACCENT)
            right -= theme.text_width(draw, text, fnt) + self.s(36)
        event = str(alert.get("title") or "").split(" issued ")[0].strip().upper()
        event, fnt, _ = theme.fit_tracked(
            draw, event, right - pad,
            [(theme.font(self.s(size, 14), "black"), 0) for size in (78, 66, 56, 46, 38)])
        draw.text((pad, theme.top_for_caps(fnt, band / 2)), event, font=fnt, fill=theme.TEXT_ON_ACCENT)

        y = band + self.s(26)
        regions = str(alert.get("regions") or "")
        if regions:
            self.text(draw, (pad, y), regions, 36, w - pad * 2)
            y += self.s(64)

        # The area can be dozens of counties: last, where it can be cut short
        # without losing the hazard and its impacts.
        what = sorted(paragraphs(alert.get("description")), key=lambda p: p.startswith("WHERE: "))
        advice = paragraphs(alert.get("instruction"))
        bottom = h - self.s(28)
        if what and advice:
            split = int(w * 0.6)
            self._column(draw, (pad, y, split - pad // 2, bottom), lang.tr("DETAILS"), what, theme.TEXT_DIM)
            draw.line((split, y, split, bottom), fill=theme.CARD_BORDER, width=self.s(2, 1))
            self._column(draw, (split + pad // 2, y, w - pad, bottom), lang.tr("WHAT TO DO"), advice, color)
        elif what or advice:
            self._column(draw, (pad, y, w - pad, bottom),
                         lang.tr("DETAILS") if what else lang.tr("WHAT TO DO"), what or advice,
                         theme.TEXT_DIM)

    def _column(self, draw, box, title: str, blocks: list[str], color) -> None:
        """Paragraphs in the largest type that fits, cut short if none does."""
        x0, y0, x1, y1 = box
        self.heading(draw, (x0, y0), title, x1 - x0, size=22, fill=color)
        y0 += self.s(42)
        for size in (36, 32, 28, 25, 22):
            fnt = theme.font(self.s(size, 9), "medium")
            line_h, gap = int(theme.line_height(fnt) * 1.08), self.s(size * 0.45)
            lines = [theme.wrap(draw, block, fnt, x1 - x0, max_lines=99) for block in blocks]
            if sum(map(len, lines)) * line_h + gap * (len(lines) - 1) <= y1 - y0:
                break
        y = y0
        for block in lines:
            for i, line in enumerate(block):
                if y + line_h * 2 > y1 and (i + 1 < len(block) or block is not lines[-1]):
                    draw.text((x0, y), line.rstrip(".") + "…", font=fnt, fill=theme.TEXT)
                    return
                draw.text((x0, y), line, font=fnt, fill=theme.TEXT)
                y += line_h
            y += gap


def alert_report(alert: dict | None) -> dict:
    return {"available": bool(alert), "alert": alert or {"level": normalize.ALERT_LEVEL_NONE}}
