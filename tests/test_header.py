"""The four header columns sit on the same three rows, at every size."""
import pytest
from PIL import ImageChops

from pws import layout
from pws.layers.chrome import ChromeLayer
from pws.layers.clock import ClockLayer
from pws.layers.header_current import HeaderCurrentLayer

DATA = {"temp_display": "66°", "temp_unit": "F", "summary": "Rain", "feels_display": "65°F",
        "icon": "rain", "temp_f": 66}


def ink_rows(image, x0, x1, y0, y1):
    """First and last row between y0 and y1 holding anything bright."""
    box = image.convert("RGB").crop((x0, y0, x1, y1)).convert("L").point(lambda v: 255 * (v > 75)).getbbox()
    return y0 + box[1], y0 + box[3]


@pytest.mark.parametrize("height", [480, 720, 1080, 2160])
def test_columns_share_their_rows(height, monkeypatch):
    # No commas or descenders: those reach below the letters being compared.
    monkeypatch.setattr("pws.layers.clock.full_date", lambda dt: "MON DEC 28")
    scale, width = height / 1080, round(height * 16 / 9)

    def s(value, minimum=0):
        return max(minimum, int(round(value * scale)))

    chrome = ChromeLayer(width=width, height=height, location_name="HOUSTON TX",
                         page_title="Night Sky", scale=scale)
    chrome.tick(0)
    image = chrome.surface.convert("RGBA")
    columns = layout.header_columns(width, s)
    band = s(layout.HEADER_H) - s(4, 1)
    for cls, (x, w), extra in ((HeaderCurrentLayer, columns[2], {"get_data": lambda: DATA}),
                               (ClockLayer, columns[3], {})):
        layer = cls(x=x, y=0, w=w, h=band, scale=scale, **extra)
        layer.tick(0)
        image.alpha_composite(layer.surface, (x, 0))

    slack = max(1, s(2))
    text_x = columns[0][0] + s(layout.BAND_BOTTOM) - s(layout.BAND_TOP) + s(14)
    spans = [(text_x, columns[0][0] + columns[0][1])] + [(x, x + w) for x, w in columns[1:]]

    labels = [ink_rows(image, *span, 0, s(52)) for span in spans]
    details = [ink_rows(image, *spans[i], s(120), band) for i in (0, 2, 3)]
    for rows in (labels, details):
        for edge in zip(*rows):
            assert max(edge) - min(edge) <= slack, (height, rows)
    # Equal space above and below the block of text.
    assert abs(labels[0][0] - (s(layout.HEADER_H) - s(3) - details[0][1])) <= 2 * slack


def test_long_titles_split_evenly():
    def title_ink(title):
        layer = ChromeLayer(width=1920, height=1080, location_name="", page_title=title)
        layer.tick(0)
        blank = ChromeLayer(width=1920, height=1080, location_name="")
        blank.tick(0)
        return ImageChops.difference(layer.surface.convert("RGB"), blank.surface.convert("RGB")).getbbox()

    x, w = layout.header_columns(1920, lambda v, m=0: v)[1]
    left, top, right, bottom = title_ink("Space Weather / Ham Conditions")
    assert abs((left + right) / 2 - (x + w / 2)) <= 3
    assert right - left < w * 0.75 and bottom <= layout.BAND_BOTTOM
