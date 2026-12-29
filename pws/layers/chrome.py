"""Background chrome: gradient field, four-column header, footer tray."""
# Adapted from WeatharrStation by OkinawaBoss:
#   https://github.com/OkinawaBoss/WeatharrStation
#   (originally weatherstream/layers/chrome.py)
# See NOTICE.md for provenance and licensing status.
from __future__ import annotations

from PIL import ImageDraw

from pws import lang, layout, theme
from pws.core.layer import Layer


class ChromeLayer(Layer):
    """
    The static frame every page sits inside.

    Paints the background field and header columns 1 (station identity) and 2
    (page title), plus the dividers separating all four columns. Columns 3 and 4
    are owned by the current-conditions and clock layers, which update far more
    often than this one does. The alert strip under the header is its own layer
    (alert_bar.py) so an alert changing never repaints this full-screen surface.
    """

    name = "chrome"
    z = 0

    def __init__(
        self,
        *,
        width: int,
        height: int,
        location_name: str,
        page_title: str = "",
        title: str = "PWS",
        wordmark: str = "Pirate Weather Station",
        provider: str = "Pirate Weather",
        min_interval: float = 5.0,
        scale: float = 1.0,
        get_location=None,
    ) -> None:
        super().__init__(0, 0, width, height, min_interval=min_interval, scale=scale)
        self.location = location_name or ""
        # Channels that take turns between locations pass a callable so the
        # header names whichever location is on screen.
        self.get_location = get_location
        self.page_title = page_title or ""
        self.title = title
        self.wordmark = wordmark
        self.provider = provider
        self._state: tuple | None = None
        self._painted = False

    def tick(self, now: float):
        if callable(self.get_location):
            try:
                self.location = str(self.get_location() or "")
            except Exception:
                pass
        state = (self.page_title, self.location)
        if self._painted and state == self._state:
            return []
        self._state = state
        self._painted = True

        surface = self.surface
        theme.paint_background(surface)
        draw = ImageDraw.Draw(surface, "RGBA")
        w = surface.width
        header_h = self.s(layout.HEADER_H, 1)

        # --- header band --------------------------------------------------
        band = theme.vertical_gradient((w, header_h), theme.HEADER_TOP,
                                       theme.HEADER_BOTTOM)
        surface.paste(band, (0, 0))
        draw.rectangle((0, header_h - self.s(3, 1), w, header_h),
                       fill=theme.with_alpha(theme.ACCENT, 150))

        columns = layout.header_columns(w, self.s)
        self._draw_identity(surface, draw, *columns[0])
        self._draw_page_title(draw, *columns[1])

        for x in layout.divider_positions(w, self.s):
            draw.line((x, self.s(layout.BAND_TOP), x, self.s(layout.BAND_BOTTOM)),
                      fill=theme.with_alpha(theme.TEXT_DIM, 70), width=self.s(2, 1))

        # --- footer ticker tray ---------------------------------------------
        tray_h = self.s(64, 1)
        tray_y = surface.height - tray_h - self.s(22)
        theme.card(
            surface, (self.s(48), tray_y, w - self.s(48), tray_y + tray_h),
            radius=self.s(18, 1), fill=theme.CARD_FILL_SUNKEN,
            border=theme.CARD_BORDER, border_width=self.s(2, 1),
            shadow_spread=self.s(8, 1),
        )
        return self._mark_all_dirty_if_changed()

    # -- column 1: station identity ---------------------------------------

    def _draw_identity(self, surface, draw, x: int, w: int) -> None:
        """
        Logo mark beside three lines on the shared header rows: the full
        name, PWS, and the location.

        The logo carries the Pirate Weather branding, so provider attribution
        is the mark itself.
        """
        cursor_x = x
        top, bottom = self.s(layout.BAND_TOP), self.s(layout.BAND_BOTTOM)
        mark = theme.logo(max(1, bottom - top))
        if mark is not None:
            surface.alpha_composite(mark, dest=(cursor_x, top))
            # Hairline keyline so the artwork reads as a deliberate tile
            # against the header gradient.
            draw.rectangle(
                (cursor_x, top, cursor_x + mark.width - 1, top + mark.height - 1),
                outline=theme.with_alpha(theme.CARD_BORDER_STRONG, 120),
                width=self.s(2, 1),
            )
            cursor_x += mark.width + self.s(18)
        else:
            # No logo bundled: fall back to the original accent bar.
            theme.accent_rule(draw, cursor_x, top, self.s(8), bottom - top)
            cursor_x += self.s(24)
        room = (x + w) - cursor_x

        def row(text: str, center: int, styles, fill) -> None:
            if text:
                text, fnt, tracking = theme.fit_tracked(draw, text.upper(), room, styles)
                theme.tracked_text(draw, (cursor_x, theme.top_for_caps(fnt, self.s(center))),
                                   text, fnt, fill=fill, tracking=tracking)

        styles = [(theme.font(self.s(size, 8), "semibold"), self.s(track, 1))
                  for size, track in ((layout.LABEL_SIZE, 2), (17, 1), (15, 1), (13, 0))]
        wordmark = lang.tr(self.wordmark)
        if theme.tracked_width(draw, wordmark.upper(), *styles[-1]) > room:
            wordmark = self.wordmark        # the plain name beats a translation cut short
        row(wordmark, layout.ROW_LABEL, styles, theme.TEXT_DIM)
        title_font = theme.font(self.s(layout.MAIN_SIZE, 17), "black")
        # Big letters carry blank space on their left; take it back so the
        # three lines share one left edge.
        draw.text((cursor_x - title_font.getbbox(self.title)[0],
                   theme.top_for_caps(title_font, self.s(layout.ROW_MAIN))),
                  self.title, font=title_font, fill=theme.TEXT)
        row(self.location, layout.ROW_DETAIL,
            [(theme.font(self.s(size, 8), "medium"), self.s(2, 1)) for size in layout.DETAIL_SIZES],
            theme.TEXT_MUTED)

    # -- column 2: page title ---------------------------------------------

    def _draw_page_title(self, draw, x: int, w: int) -> None:
        cx = x + w // 2
        label_font = theme.font(self.s(layout.LABEL_SIZE, 8), "semibold")
        theme.tracked_center(draw, cx, theme.top_for_caps(label_font, self.s(layout.ROW_LABEL)),
                             lang.tr("NOW SHOWING"),
                             label_font, fill=theme.TEXT_DIM, tracking=self.s(3, 1))
        if not self.page_title:
            return

        text = self.page_title.upper()
        # Step the size down before resorting to wrapping.
        for size in (36, 32, 28):
            font = theme.font(self.s(size, 12), "bold")
            tracking = self.s(3, 1)
            if theme.tracked_width(draw, text, font, tracking) <= w:
                theme.tracked_center(draw, cx, theme.top_for_caps(font, self.s(layout.ROW_MAIN)),
                                     text, font,
                                     fill=theme.TEXT, tracking=tracking)
                return

        # Two lines: the first on the main row like any other title, split
        # where the halves are closest in width.
        tracking = self.s(2, 1)
        words = text.split()
        halves = [(" ".join(words[:i]), " ".join(words[i:])) for i in range(1, len(words))
                  if words[i] != "/"] or [(text,)]
        lines = min(halves, key=lambda pair: max(
            theme.tracked_width(draw, line, font, tracking) for line in pair))
        y = self.s(layout.ROW_MAIN)
        for line in lines:
            line, fnt, track = theme.fit_tracked(
                draw, line, w, [(theme.font(self.s(size, 11), "bold"), tracking) for size in (28, 25, 22, 19)])
            theme.tracked_center(draw, cx, theme.top_for_caps(fnt, y), line, fnt,
                                 fill=theme.TEXT, tracking=track)
            y += self.s(38)
