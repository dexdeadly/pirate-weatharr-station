"""
Satellite cloud loop for the cloud cover page.

Hourly infrared frames from NOAA's worldwide geostationary mosaic (GMGSI),
served by nowCOAST: no key, no quota. Cold cloud tops are drawn as white over
the OpenStreetMap base map; warm ground is left clear. Infrared works day and
night, but low cloud and fog are nearly as warm as the ground and may not
show, which the page says.
"""
from __future__ import annotations

import math
import re
import threading
import time
from datetime import datetime, timezone
from io import BytesIO
from typing import Optional

import requests
from PIL import Image, ImageDraw

from pws import map_tiles, theme
from pws.noaa_radar import bbox_for_bounds
from pws.utils import fmt_time, weekday_abbr

LAYER = "global_longwave_imagery_mosaic"
WMS_URL = f"https://nowcoast.noaa.gov/geoserver/satellite/{LAYER}/wms"
ATTRIBUTION = "NOAA / NESDIS · © OpenStreetMap"
#: The mosaic stops at 72.7 degrees north and south.
MAX_LATITUDE = 70.0
FRAMES = 8
_REFRESH_SEC = 1200
_RETRY_SEC = 600
#: Image brightness where cloud starts to show, and where it is solid white.
_CLEAR, _SOLID = 115, 215


def parse_times(capabilities: str) -> list[datetime]:
    """Frame times a WMS capabilities document offers, oldest first."""
    match = re.search(r'<Dimension name="time"[^>]*>([^<]*)<', capabilities or "")
    out = set()
    for text in (match.group(1).split(",") if match else ()):
        try:
            out.add(datetime.strptime(text.strip()[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc))
        except ValueError:
            continue
    return sorted(out)


def cloud_overlay(infrared: Image.Image) -> Image.Image:
    """Infrared brightness -> white cloud with matching opacity."""
    brightness, coverage = infrared.convert("LA").split()
    ramp = [max(0, min(235, round((v - _CLEAR) * 235 / (_SOLID - _CLEAR)))) for v in range(256)]
    alpha = Image.composite(brightness.point(ramp), Image.new("L", brightness.size, 0), coverage)
    overlay = Image.new("RGBA", brightness.size, (240, 245, 255, 0))
    overlay.putalpha(alpha)
    return overlay


class CloudMap:
    """
    Cloud frames around one place. ``poll()`` starts a background fetch when
    one is due and returns at once; ``new_frames()`` hands over each frame once.
    """

    def __init__(self, lat: float, lon: float, width: int, height: int, scale: float,
                 user_agent: str, tz) -> None:
        self.lat, self.lon = lat, lon
        self._size, self._scale, self._tz = (width, height), scale, tz
        self._headers = {"User-Agent": user_agent}
        self._lock = threading.Lock()
        self._queue: list[tuple[Image.Image, str]] = []
        self._base: Optional[Image.Image] = None
        self._bounds: Optional[tuple] = None
        self._latest: Optional[datetime] = None
        self._due = 0.0
        self._thread: Optional[threading.Thread] = None

    def poll(self) -> None:
        if time.time() < self._due or (self._thread and self._thread.is_alive()):
            return
        self._thread = threading.Thread(target=self.refresh, name="cloud-map", daemon=True)
        self._thread.start()

    def new_frames(self) -> list[tuple[Image.Image, str]]:
        with self._lock:
            frames, self._queue = self._queue, []
        return frames

    def refresh(self) -> None:
        try:
            self._fetch()
            self._due = time.time() + _REFRESH_SEC
        except Exception as exc:
            print(f"[clouds] fetch failed: {exc.__class__.__name__}", flush=True)
            self._due = time.time() + _RETRY_SEC

    def _get(self, params: dict) -> requests.Response:
        resp = requests.get(WMS_URL, params={"service": "WMS", "version": "1.3.0", **params},
                            headers=self._headers, timeout=20)
        resp.raise_for_status()
        return resp

    def _fetch(self) -> None:
        times = parse_times(self._get({"request": "GetCapabilities"}).text)
        if not times:
            raise ValueError("no frame times")
        if self._base is None:
            self._base, self._bounds = self._base_map()
        for at in times[-FRAMES:]:
            if self._latest is not None and at <= self._latest:
                continue
            resp = self._get({
                "request": "GetMap", "layers": LAYER, "styles": "", "crs": "EPSG:3857",
                "bbox": ",".join(f"{v:.0f}" for v in bbox_for_bounds(*self._bounds)),
                "width": self._size[0], "height": self._size[1],
                "format": "image/png", "transparent": "true",
                "time": at.strftime("%Y-%m-%dT%H:%M:%S.000Z")})
            # Errors come back as XML with HTTP 200, which fails to open here.
            frame = Image.alpha_composite(self._base, cloud_overlay(Image.open(BytesIO(resp.content))))
            self._mark_home(frame)
            local = at.astimezone(self._tz) if self._tz is not None else at
            with self._lock:
                self._queue = [*self._queue, (frame, f"{weekday_abbr(local)} {fmt_time(local)}")][-FRAMES:]
            self._latest = at

    def _base_map(self) -> tuple[Image.Image, tuple]:
        span_lat = 7.0
        span_lon = span_lat / max(0.2, math.cos(math.radians(self.lat)))
        view = map_tiles.compose_base_map(
            self.lat - span_lat / 2, self.lon - span_lon / 2,
            self.lat + span_lat / 2, self.lon + span_lon / 2,
            *self._size, self._headers["User-Agent"])
        if view is None:
            raise ValueError("no base map")
        base = view.image.convert("RGBA")
        # Darken the map so cloud stands out against it.
        return Image.alpha_composite(base, Image.new("RGBA", base.size, (10, 15, 32, 190))), view.bounds

    def _mark_home(self, frame: Image.Image) -> None:
        x0, y0, x1, y1 = bbox_for_bounds(*self._bounds)
        hx, hy, _, _ = bbox_for_bounds(self.lat, self.lon, self.lat, self.lon)
        x = (hx - x0) / (x1 - x0) * frame.width
        y = (y1 - hy) / (y1 - y0) * frame.height
        draw = ImageDraw.Draw(frame)
        for radius, color in ((13, (8, 12, 24, 255)), (10, theme.ACCENT), (4, (8, 12, 24, 255))):
            r = max(1, radius * self._scale)
            draw.ellipse((x - r, y - r, x + r, y + r), fill=tuple(color))
