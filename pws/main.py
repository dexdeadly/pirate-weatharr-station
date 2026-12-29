"""
Renderer entry point.

Pulls forecast data from Pirate Weather, normalizes it, builds the page layers,
and streams composited RGBA frames to ffmpeg.

Run standalone for testing:

    python -m pws.main --api-key KEY --zip 84101 --out file:out.ts
"""
# Adapted from WeatharrStation by OkinawaBoss:
#   https://github.com/OkinawaBoss/WeatharrStation
#   (originally weatherstream/main.py)
# See NOTICE.md for provenance and licensing status.
from __future__ import annotations

import os
import random
import sys
import tempfile
import threading
import time
import math
import xml.etree.ElementTree as ET

from PIL import Image
from pathlib import Path
from typing import Callable, Iterable, Optional, Sequence
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from pws import (cloud_map, icons_anim, lang, layout, logrotate, map_tiles, night_sky, noaa_radar, normalize,
                 regional, space_weather, status, surf, theme)
from pws.alert_watch import AlertInterrupter
from pws.music import CONDITION_FOLDERS, MusicFeeder, scan_tracks, start_music
from pws.nws_alerts import NWSAlertPoller
from dataclasses import dataclass

from pws.config import BASE_HEIGHT, BASE_WIDTH, Config, Location, parse_args
from pws.core.compositor import Compositor
from pws.core.datastore import DataStore
from pws.core.layer import Layer
from pws.core.scheduler import Scheduler
from pws.data.major_cities import major_cities_near
from pws.data.zipcodes import resolve_zip
from pws.layers.alert_bar import AlertBarLayer
from pws.layers.almanac import AlmanacLayer
from pws.layers.chrome import ChromeLayer
from pws.layers.clock import ClockLayer
from pws.layers.header_current import HeaderCurrentLayer
from pws.layers.current import CurrentLayer
from pws.layers.daily import DailyLayer
from pws.layers.forecast_text import ForecastTextLayer
from pws.layers.hourly_graph import HourlyGraphLayer
from pws.layers.maps import ForecastMapLayer, RegionalLayer
from pws.layers.radar import RadarLayer
from pws.layers.alert_page import AlertPageLayer, alert_report
from pws.layers.clouds import CloudLayer
from pws.layers.night_sky import NightSkyLayer
from pws.layers.space_images import SpaceImagesLayer
from pws.layers.space_weather import SpaceWeatherLayer
from pws.layers.surf import SurfLayer
from pws.layers.ticker import TickerLayer
from pws.output.stream_ffmpeg import FFMPEGStreamer
from pws.pirate import PirateWeatherClient, PirateWeatherError
from pws.utils import (compute_bounds, local_tzinfo, now_local, resolve_timezone,
                       set_active_timezone, set_clock_24h, set_thread_timezone)


# ---------------------------------------------------------------------------
# RSS (stdlib only)
# ---------------------------------------------------------------------------

class _RssTitleCache:
    """Fetches and caches headline titles from RSS/Atom feeds."""

    _UA = "PWS-RSS/1.0"

    def __init__(self, urls: list[str], refresh_sec: int = 300, max_items: int = 3):
        self.urls = urls or []
        self.refresh_sec = max(60, int(refresh_sec or 300))
        self.max_items = max(1, int(max_items or 3))
        self._last = 0.0
        self._titles: list[str] = []

    def _get(self, url: str) -> bytes | None:
        try:
            req = Request(url, headers={"User-Agent": self._UA})
            with urlopen(req, timeout=10) as resp:
                return resp.read()
        except (URLError, HTTPError, TimeoutError, ValueError, OSError):
            return None

    def _titles_from(self, payload: bytes) -> list[str]:
        out: list[str] = []
        try:
            root = ET.fromstring(payload)
        except ET.ParseError:
            return out
        for item in root.findall(".//item"):
            title = (item.findtext("title") or "").strip()
            if title:
                out.append(title)
                if len(out) >= self.max_items:
                    return out
        if not out:
            for entry in root.findall(".//{*}entry"):
                title = (entry.findtext("{*}title") or "").strip()
                if title:
                    out.append(title)
                    if len(out) >= self.max_items:
                        return out
        return out

    def titles(self) -> list[str]:
        if not self.urls:
            return []
        now = time.time()
        if now - self._last < self.refresh_sec:
            return list(self._titles)
        collected: list[str] = []
        for url in self.urls:
            payload = self._get(url)
            if payload:
                collected.extend(self._titles_from(payload))
        seen: set[str] = set()
        unique: list[str] = []
        for title in collected:
            key = title.lower()
            if key not in seen:
                seen.add(key)
                unique.append(title)
        self._titles = unique
        self._last = now
        return list(unique)


# ---------------------------------------------------------------------------
# Data pipeline
# ---------------------------------------------------------------------------

#: Map-city refresh when Open-Meteo is supplying them (free, no quota).
REGIONAL_OPEN_METEO_SEC = 1800


@dataclass
class LocationContext:
    """Everything one location on this channel needs: its own forecast client,
    timezone, NWS alert poller and background data store."""
    loc: Location
    client: PirateWeatherClient
    tz: object = None
    store: Optional[DataStore] = None
    poller: Optional[NWSAlertPoller] = None


def _make_datastore(cfg: Config, loc: Location, client: PirateWeatherClient, units,
                    render_w: int, render_h: int, scale: float, tz=None,
                    board: Optional[status.StatusBoard] = None,
                    aurora: Optional[night_sky.AuroraClient] = None) -> DataStore:
    """
    Background refresh thread.

    One Pirate Weather call feeds every page for the primary location. Regional
    city lookups are billed separately and run on a much slower cadence, guarded
    by the client's monthly-quota check.
    """
    lat, lon = client.lat, client.lon
    surf_client = (
        surf.SurfClient(loc.surf_lat, loc.surf_lon, units=cfg.units,
                        user_agent=cfg.user_agent)
        if loc.has_surf and "surf" in cfg.pages else None
    )
    surf_name = loc.surf_name or (
        f"{loc.surf_lat:.3f}, {loc.surf_lon:.3f}" if surf_client else ""
    )
    seeing = (night_sky.SeeingClient(lat, lon, cfg.user_agent)
              if "night_sky" in cfg.pages else None)
    clouds = (cloud_map.CloudMap(lat, lon, *_map_size(render_w, render_h, scale), scale,
                                 cfg.user_agent, tz)
              if "night_sky" in cfg.pages and abs(lat) <= cloud_map.MAX_LATITUDE else None)
    # RainViewer frames are cached per location (a channel can show several).
    rainviewer = map_tiles.RadarFrameManager()
    rss = _RssTitleCache(cfg.rss_urls, cfg.rss_refresh_sec, cfg.rss_max_items)
    radar_state: dict[str, float] = {"last_ts": 0.0}
    regional_state: dict[str, object] = {"at": 0.0, "current": [], "forecast": []}

    def _compose_map(points: list[dict]):
        if not points:
            return None, None
        coords = [
            (p.get("lat"), p.get("lon")) for p in points
            if p.get("lat") is not None and p.get("lon") is not None
        ]
        bounds = compute_bounds(coords, lat, lon, pad_degrees=0.35,
                                min_span=2.0, max_span=None)
        width = max(200, render_w - int(round(192 * scale)))
        height = max(200, render_h - int(round(472 * scale)))
        try:
            view = map_tiles.compose_base_map(
                bounds[0], bounds[1], bounds[2], bounds[3],
                width, height, cfg.user_agent,
            )
        except Exception:
            view = None
        if view is not None:
            return view.image.copy(), view.bounds
        return None, bounds

    def _refresh_regional(now: float) -> None:
        """
        Map-city weather for the two map pages.

        Open-Meteo answers for every city in one free request, so it's tried
        first and refreshed every REGIONAL_OPEN_METEO_SEC. Only if that fails
        do the cities fall back to Pirate Weather - one quota call each, on
        the slower cfg.regional_interval_sec cadence and budget check.
        """
        if cfg.regional_cities <= 0 or not ({"regional", "forecast_map"} & set(cfg.pages)):
            return
        last = float(regional_state.get("at") or 0.0)
        source = regional_state.get("source")
        interval = REGIONAL_OPEN_METEO_SEC if source == "open-meteo" else cfg.regional_interval_sec
        if last and now - last < interval:
            return

        # Spread-out cities around the station, never the station's own area
        # (see pws/data/major_cities.py for how they're chosen).
        targets = major_cities_near(
            lat, lon, max_results=cfg.regional_cities, home_name=loc.name
        )
        # Forecast Highs shows today's high until 6 pm, then tomorrow's -
        # the same switch the Current Conditions high/low makes.
        forecast_day = 1 if now_local().hour >= normalize.EVENING_HOUR else 0
        fetched = regional.fetch(targets, units, cfg.user_agent, forecast_day=forecast_day)
        if fetched is not None and (fetched[0] or fetched[1]):
            regional_state["current"], regional_state["forecast"] = fetched
            regional_state["at"] = now
            regional_state["source"] = "open-meteo"
            return

        if not client.budget_ok_for_secondary():
            return
        current_points: list[dict] = []
        forecast_points: list[dict] = []
        for target in targets:
            payload = client.point_forecast(target["lat"], target["lon"])
            if not payload:
                continue
            point = normalize.build_city_point(
                target["name"], target["lat"], target["lon"], payload, units
            )
            if point:
                current_points.append(point)
            fpoint = normalize.build_city_forecast_point(
                target["name"], target["lat"], target["lon"], payload, units
            )
            if fpoint:
                forecast_points.append(fpoint)

        if current_points or forecast_points:
            regional_state["current"] = current_points
            regional_state["forecast"] = forecast_points
            regional_state["at"] = now
            regional_state["source"] = "pirate"

    radar_state.update({"source": None, "frames": [], "at": 0.0, "served": 0,
                        "base": None, "base_key": None})

    def _radar_base_map(bounds, width: int, height: int):
        """
        OpenStreetMap backdrop for the radar page, fetched once and cached.

        NOAA's image service returns bare transparent reflectivity with no
        geography under it, so without this the echoes float on an empty
        background. Returns (image, actual_bounds) - the composer snaps to tile
        edges, so its bounds are what the overlay must be requested for.
        """
        key = (tuple(round(v, 4) for v in bounds), width, height)
        if radar_state.get("base_key") == key and radar_state.get("base") is not None:
            return radar_state["base"], radar_state["base_bounds"]
        try:
            view = map_tiles.compose_base_map(
                bounds[0], bounds[1], bounds[2], bounds[3],
                width, height, cfg.user_agent,
            )
        except Exception as exc:
            print(f"[radar] base map fetch failed: {exc!r}", flush=True)
            return None, bounds
        if view is None:
            return None, bounds
        base = view.image.convert("RGBA")
        # Dim and cool the map so reflectivity colours stay dominant.
        base = Image.alpha_composite(base, Image.new("RGBA", base.size, (10, 15, 32, 140)))
        radar_state["base"] = base
        radar_state["base_key"] = key
        radar_state["base_bounds"] = view.bounds
        return base, view.bounds

    def _radar_bounds() -> tuple[float, float, float, float]:
        """Lat/lon box around the home location for the radar view."""
        span_lat = 3.0
        span_lon = span_lat / max(0.2, math.cos(math.radians(lat)))
        return (lat - span_lat / 2, lon - span_lon / 2,
                lat + span_lat / 2, lon + span_lon / 2)

    def _refresh_radar(now: float, width: int, height: int) -> None:
        """
        Refresh the radar loop from the configured source.

        NOAA covers the United States only, so when it yields nothing the
        fetcher falls back to RainViewer rather than leaving the page blank.
        """
        if cfg.radar_source == "off" or "radar" not in cfg.pages:
            return
        if radar_state["at"] and now - radar_state["at"] < 300:
            return

        b = _radar_bounds()
        got: list[dict] = []
        source = None

        if cfg.radar_source in ("noaa", "auto"):
            # Fetch the backdrop first: its tile-snapped bounds are what the
            # radar overlay must be requested for, or the two will not line up.
            base, aligned = _radar_base_map(b, width, height)
            try:
                got = noaa_radar.fetch_frames(
                    aligned[0], aligned[1], aligned[2], aligned[3],
                    width, height, cfg.user_agent,
                    frames=6, step_minutes=10, tz=local_tzinfo(),
                )
                if got and base is not None:
                    for f in got:
                        overlay = f["image"]
                        if overlay.size != base.size:
                            overlay = overlay.resize(base.size, Image.LANCZOS)
                        f["image"] = Image.alpha_composite(base, overlay)
            except Exception as exc:
                print(f"[radar] NOAA fetch failed: {exc!r}", flush=True)
                got = []
            if got:
                source = noaa_radar.ATTRIBUTION
                if not any(f.get("coverage", 0) > 0.0005 for f in got):
                    # Frames returned but entirely empty: almost certainly
                    # outside NOAA's footprint.
                    if cfg.radar_source == "auto":
                        print("[radar] NOAA returned no echoes; trying RainViewer",
                              flush=True)
                        got = []
                        source = None

        if not got and cfg.radar_source in ("rainviewer", "auto", "noaa"):
            try:
                rainviewer.ensure_fetch(
                    center_lat=lat, center_lon=lon,
                    width=width, height=height, user_agent=cfg.user_agent,
                    span_degrees=3.0, max_frames=6,
                )
                cached = rainviewer.get_frames() or []
                got = [
                    {"image": f["image"], "label": f.get("label") or "",
                     "timestamp": f.get("timestamp") or 0, "coverage": 1.0}
                    for f in cached if f.get("image") is not None
                ]
            except Exception as exc:
                print(f"[radar] RainViewer fetch failed: {exc!r}", flush=True)
                got = []
            if got:
                source = "RainViewer"

        if got:
            if source != radar_state.get("source"):
                print(f"[radar] source: {source}", flush=True)
            radar_state["frames"] = got
            radar_state["source"] = source
            radar_state["at"] = now
            radar_state["served"] = 0

    def _radar_getter() -> list:
        """Hand each newly fetched frame to the layer exactly once."""
        frames = radar_state.get("frames") or []
        served = int(radar_state.get("served") or 0)
        if served >= len(frames):
            return []
        radar_state["served"] = len(frames)
        return [(f["image"].copy(), f.get("label") or "") for f in frames[served:]]

    def fetch_all() -> dict:
        # Normalisation formats times in this location's timezone, whichever
        # location happens to be on screen.
        set_thread_timezone(tz)
        data = _fetch_all()
        # How old the forecast on screen is: the client keeps serving its last
        # good payload when a refresh fails, so use its last success, not now.
        data["updated_at"] = client.last_success_at
        if board is not None:
            board.update(loc.name, {
                "updated_at": client.last_success_at,
                "error": data.get("error") or client.last_error,
                "quota_remaining": client.quota_remaining,
                "quota_limit": client.quota_limit,
                "calls_made": client.calls_made,
                "pid": os.getpid(),
            })
        return data

    def _fetch_all() -> dict:
        data: dict[str, object] = {}
        now = time.time()
        # The ticker is assembled live from these plus the current alerts
        # (see _build_layers), so alerts never wait for a forecast refresh.
        data["headlines"] = rss.titles()

        # Independent, keyless sources: fetch before Pirate Weather so a
        # forecast outage doesn't also blank the surf page.
        if surf_client is not None:
            try:
                data["surf_report"] = surf.build_report(surf_client, surf_name)
            except Exception as exc:
                print(f"[surf] report failed: {exc!r}", flush=True)

        try:
            payload = client.forecast()
            data["error"] = None
        except PirateWeatherError as exc:
            # Only the forecast-derived pages go blank; the maps (Open-Meteo),
            # radar, surf and alerts (NWS) come from elsewhere and carry on.
            data["error"] = str(exc)
            payload = None

        if payload is not None:
            alerts = normalize.build_alerts(payload)
            data["alerts"] = alerts
            data["current"] = normalize.build_current(payload, units, loc.name)
            data["daily_days"] = normalize.build_daily_days(payload, units)
            data["forecast_periods"] = normalize.build_forecast_periods(payload, units)
            data["hourly_points"] = normalize.build_hourly_points(payload, units, limit=12)
            data["almanac_rows"] = normalize.build_almanac(payload, units)

        if seeing is not None:
            # Mostly computed here, so it works with any of its sources down.
            try:
                data["night_sky"] = night_sky.build_report(
                    lat, lon, payload, seeing.rows(),
                    aurora.chance(lat, lon) if aurora is not None else None)
            except Exception as exc:
                print(f"[sky] report failed: {exc!r}", flush=True)

        if clouds is not None:
            clouds.poll()
            data["cloud_new_frames"] = clouds.new_frames

        _refresh_regional(now)
        regional_points = list(regional_state.get("current") or [])
        forecast_points = list(regional_state.get("forecast") or [])

        data["regional_points"] = regional_points
        data["forecast_points"] = forecast_points

        regional_image, regional_bounds = _compose_map(regional_points)
        forecast_image, forecast_bounds = _compose_map(forecast_points)
        data["regional_map_image"] = regional_image
        data["regional_map_bounds"] = regional_bounds
        data["forecast_map_image"] = forecast_image
        data["forecast_map_bounds"] = forecast_bounds

        radar_w = max(200, render_w - int(round(160 * scale)))
        radar_h = max(200, render_h - int(round(432 * scale)))
        _refresh_radar(now, radar_w, radar_h)
        data["radar_new_frames"] = _radar_getter
        data["radar_source"] = radar_state.get("source") or ""
        data["quota"] = client.quota_summary()
        return data

    store = DataStore(fetcher=fetch_all, interval_sec=max(30, cfg.data_interval_sec // 4))
    store.start()
    return store


# ---------------------------------------------------------------------------
# Page cycling
# ---------------------------------------------------------------------------

class PageCycler:
    """
    Steps through the page sequence on a fixed cadence.

    Each entry is one page for one location. A channel that shows several
    locations runs a full set of pages for the first, then the next, and so
    on: page layers are shared between locations and read from the active one,
    so when the location changes the cycler switches it (``on_location``) and
    invalidates what's on screen so it redraws with the new data at once.
    """

    def __init__(self, pages: list[dict], interval_sec: float, *,
                 on_location: Optional[Callable[[int], None]] = None,
                 persistent: Sequence[Layer] = (), alert_layers: Sequence[Layer] = (),
                 set_alert: Optional[Callable[[dict], None]] = None):
        self.pages = pages
        self._alert_layers, self._set_alert = list(alert_layers), set_alert
        self._lock = threading.RLock()
        self._held = False          # an alert page is up
        self._deadline = 0.0        # monotonic time of the next page change
        self.interval = max(1.0, float(interval_sec or 1.0))
        self.on_location = on_location
        self.persistent = list(persistent)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._index = 0
        self._loc: Optional[int] = None
        seen: dict[int, Layer] = {}
        for page in [*pages, {"layers": self._alert_layers}]:
            for layer in page.get("layers", []):
                seen.setdefault(id(layer), layer)
        self._all = list(seen.values())

    def activate(self, index: int) -> None:
        if not self.pages:
            return
        with self._lock:
            self._index = index % len(self.pages)
            self._deadline = time.monotonic() + self.interval
            self._show(self.pages[self._index])

    def show_alert(self, location: int, alert: dict) -> None:
        """Put the alert page up, and keep it until ``release()``."""
        with self._lock:
            self._held = True
            if self._set_alert:
                self._set_alert(alert)
            self._show({"layers": self._alert_layers, "loc": location})

    def release(self) -> None:
        """Back to the page the alert interrupted, for its full time."""
        with self._lock:
            self._held = False
            self.activate(self._index)

    def _show(self, entry: dict) -> None:
        loc = int(entry.get("loc", 0))
        loc_changed = loc != self._loc
        if loc_changed:
            self._loc = loc
            if self.on_location:
                self.on_location(loc)
            for layer in self.persistent:
                layer.invalidate()
        # Only flip visibility here. The scheduler notices the change and
        # ticks newly shown layers on its next frame; ticking them from this
        # thread raced the render thread drawing the same surfaces. Layers are
        # shared between entries, so decide per layer, not per page.
        shown = {id(layer) for layer in entry.get("layers", [])}
        for layer in self._all:
            layer.set_visible(id(layer) in shown)
        if loc_changed:
            for layer in entry.get("layers", []):
                layer.invalidate()

    def start(self) -> None:
        if not self.pages or (self._thread and self._thread.is_alive()):
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="page-cycler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1.0)
            self._thread = None

    def _loop(self) -> None:
        while not self._stop.wait(min(1.0, max(0.02, self._deadline - time.monotonic()))):
            with self._lock:
                if not self._held and time.monotonic() >= self._deadline:
                    self.activate(self._index + 1)


# ---------------------------------------------------------------------------
# Layer / page construction
# ---------------------------------------------------------------------------

def _ticker_parts(alerts: list[dict], headlines: list[str],
                  space: Sequence[str] = ()) -> tuple[str, str]:
    """Return (text, category-label) for the ticker. ``space`` is any space
    weather alerts: after the weather alerts, ahead of the news."""
    alert_text = normalize.alerts_ticker_text(alerts)
    if space:
        if not alerts:
            return ("  •  ".join([*space, *headlines]), lang.tr("SPACE WEATHER"))
        headlines = [*space, *headlines]
    if alerts and headlines:
        return (f"{alert_text}  •  " + "  •  ".join(headlines), lang.tr("ALERTS"))
    if alerts:
        return (alert_text, lang.tr("ALERTS"))
    if headlines:
        return ("  •  ".join(headlines), lang.tr("NEWS"))
    return (alert_text, lang.tr("WEATHER"))


#: Map pages that follow the page they belong to.
_MAP_PAGES = {"space_weather": ("space_images", "space_charts"), "night_sky": ("cloud_map",)}


def _map_size(render_w: int, render_h: int, scale: float) -> tuple[int, int]:
    """Pixels to request for a full-page map: about the content area."""
    return (max(200, render_w - int(round(96 * scale))),
            max(200, render_h - int(round(372 * scale))))


def _build_layers(cfg: Config, contexts: Sequence[LocationContext], render_w: int,
                  render_h: int, scale: float,
                  space: Optional[space_weather.SpaceWeatherClient] = None,
                  ) -> tuple[list[Layer], PageCycler]:
    layers: list[Layer] = []
    pages: list[dict] = []
    active = {"i": 0}

    def ctx() -> LocationContext:
        return contexts[active["i"]]

    def s(value: float, minimum: int = 0) -> int:
        return max(minimum, int(round(value * scale)))

    def read(key: str, default=None):
        # Everything on screen reads from the location currently being shown.
        return ctx().store.get(key, default)

    def nws_live() -> Optional[list[dict]]:
        poller = ctx().poller
        return poller.alerts() if poller is not None else None

    def live_alerts() -> list[dict]:
        """NWS alerts while that poller is fresh (US, ~1 min old at most),
        otherwise the ones inside the last Pirate Weather forecast."""
        fresh = nws_live()
        return fresh if fresh is not None else (read("alerts", []) or [])

    def ticker_parts() -> tuple[str, str]:
        alerts = live_alerts()
        error = read("error")
        if error and not alerts:
            return (lang.tr("Pirate Weather unavailable — {error}", error=error),
                    lang.tr("STATUS"))
        return _ticker_parts(alerts, list(read("headlines", []) or []),
                             space_weather.alert_texts(space.alerts()) if space else ())

    def content_bounds(top: int, bottom_extra: int = 24) -> tuple[int, int, int, int]:
        x = s(48)
        y = s(top)
        w = max(s(320, 1), render_w - s(96))
        ticker_h = s(64, 1)
        h = max(s(160, 1), render_h - (y + ticker_h + s(22) + s(bottom_extra)))
        return (x, y, w, h)

    # --- persistent header columns 3 & 4 + ticker -----------------------
    columns = layout.header_columns(render_w, s)
    band_top = 0
    band_h = s(layout.HEADER_H) - s(4, 1)      # clear of the rule along the bottom

    col_temp_x, col_temp_w = columns[2]
    header_current = HeaderCurrentLayer(
        x=col_temp_x, y=band_top, w=col_temp_w, h=band_h,
        get_data=lambda: read("current", {}) or {},
        min_interval=5.0, scale=scale,
    )
    header_current.z = 200
    layers.append(header_current)

    col_time_x, col_time_w = columns[3]
    clock = ClockLayer(
        x=col_time_x, y=band_top, w=col_time_w, h=band_h,
        min_interval=1.0, scale=scale,
    )
    clock.z = 200
    layers.append(clock)

    ticker_h = s(64, 1)
    ticker = TickerLayer(
        x=s(48), y=render_h - ticker_h - s(22),
        w=render_w - s(96), h=ticker_h,
        # One scroll step per output frame; faster just renders frames that
        # are never sent.
        min_interval=1.0 / max(1, cfg.output_fps),
        px_per_sec=max(1, int(round(cfg.ticker_speed_px_per_sec * scale))),
        get_text=lambda: ticker_parts()[0],
        get_label=lambda: ticker_parts()[1],
        get_accent=lambda: theme.ALERT if live_alerts() else theme.ACCENT,
        scale=scale,
    )
    ticker.z = 200
    layers.append(ticker)

    # Colour-coded alert status in the gap between the header band and the
    # page cards (which start at y=262), on every page.
    alert_bar = AlertBarLayer(
        x=s(48), y=layout.alert_bar_y(s), w=render_w - s(96), h=s(layout.ALERT_BAR_H, 1),
        get_alerts=live_alerts,
        # With the NWS answering, alert status is known even if the forecast
        # call is failing, so only report the error when we're blind.
        get_error=lambda: None if nws_live() is not None else read("error"),
        get_updated=lambda: read("updated_at"),
        # Two missed refreshes (refresh interval already scales with the
        # number of stations), never less than 15 minutes.
        stale_after_sec=max(2 * cfg.data_interval_sec, 900),
        scale=scale,
    )
    alert_bar.z = 200
    layers.append(alert_bar)

    # Pages register here and are built afterwards in cfg.pages order, so the
    # Page Order setting can reorder or drop any of them.
    registered: dict[str, tuple] = {}

    def add_page(name: str, title: str,
                 builder: Callable[[tuple[int, int, int, int]], list[Layer]],
                 *, top: int) -> None:
        registered[name] = (title, builder, top)

    def build_page(name: str, title: str,
                   builder: Callable[[tuple[int, int, int, int]], list[Layer]],
                   top: int, context: LocationContext) -> list[Layer]:
        bounds = content_bounds(top)
        chrome = ChromeLayer(
            width=render_w, height=render_h,
            location_name=context.loc.name,
            get_location=lambda: ctx().loc.name,
            page_title=title,
            scale=scale,
        )
        chrome.z = 0
        page_layers: list[Layer] = [chrome]
        for layer in builder(bounds, context):
            layer.z = max(getattr(layer, "z", 50), 50)
            page_layers.append(layer)
        for layer in page_layers:
            layer.set_visible(False)
        layers.extend(page_layers)
        return page_layers

    add_page("current", lang.tr("Current Conditions"), lambda b, c: [
        CurrentLayer(x=b[0], y=b[1], w=b[2], h=b[3],
                     get_data=lambda: read("current", {}) or {},
                     min_interval=5.0, scale=scale)
    ], top=layout.CONTENT_TOP)

    add_page("hourly", lang.tr("12-Hour Trend"), lambda b, c: [
        HourlyGraphLayer(x=b[0], y=b[1], w=b[2], h=b[3],
                         get_points=lambda: read("hourly_points", []) or [],
                         min_interval=15.0, scale=scale)
    ], top=layout.CONTENT_TOP)

    add_page("daily", lang.tr("7-Day Forecast"), lambda b, c: [
        DailyLayer(x=b[0], y=b[1], w=b[2], h=b[3],
                   get_days=lambda: read("daily_days", []) or [],
                   min_interval=30.0, scale=scale)
    ], top=layout.CONTENT_TOP)

    if cfg.radar_source != "off":
        add_page("radar", lang.tr("Live Radar"), lambda b, c: [
            # Ticking every 0.25s with frame_hold=3 used to redo the full
            # composite (frame paste, mask, legend, badge, text) on every
            # tick even though the on-screen frame only advanced on every
            # 3rd one. Matching the interval to the hold cuts that 3x
            # redundant redraw while keeping the same on-screen cadence.
            RadarLayer(x=b[0], y=b[1], w=b[2], h=b[3], min_interval=0.75,
                       # Radar keeps animation frames inside the layer, so
                       # each location gets its own instead of sharing one.
                       get_new_frames=lambda c=c: (
                           lambda fn: fn() if callable(fn) else []
                       )(c.store.get("radar_new_frames")),
                       get_source=lambda c=c: str(c.store.get("radar_source", "") or ""),
                       frame_hold=1, scale=scale)
        ], top=layout.CONTENT_TOP)

    add_page("regional", lang.tr("Regional Conditions"), lambda b, c: [
        RegionalLayer(x=b[0], y=b[1], w=b[2], h=b[3],
                      get_points=lambda: read("regional_points", []) or [],
                      get_map=lambda: read("regional_map_image"),
                      get_bounds=lambda: read("regional_map_bounds"),
                      min_interval=20.0, scale=scale)
    ], top=layout.CONTENT_TOP)

    add_page("forecast_map", lang.tr("Forecast Highs"), lambda b, c: [
        ForecastMapLayer(x=b[0], y=b[1], w=b[2], h=b[3],
                         get_points=lambda: read("forecast_points", []) or [],
                         get_map=lambda: read("forecast_map_image"),
                         get_bounds=lambda: read("forecast_map_bounds"),
                         min_interval=20.0, scale=scale)
    ], top=layout.CONTENT_TOP)

    add_page("forecast_text", lang.tr("Extended Forecast"), lambda b, c: [
        ForecastTextLayer(x=b[0], y=b[1], w=b[2], h=b[3],
                          get_periods=lambda: read("forecast_periods", []) or [],
                          min_interval=30.0, scale=scale)
    ], top=layout.CONTENT_TOP)

    if any(c.loc.has_surf for c in contexts):
        add_page("surf", lang.tr("Surf Report"), lambda b, c: [
            SurfLayer(x=b[0], y=b[1], w=b[2], h=b[3],
                      get_report=lambda: read("surf_report", {}) or {},
                      min_interval=20.0, scale=scale)
        ], top=layout.CONTENT_TOP)

    add_page("almanac", lang.tr("Almanac"), lambda b, c: [
        AlmanacLayer(x=b[0], y=b[1], w=b[2], h=b[3],
                     get_rows=lambda: read("almanac_rows", []) or [],
                     min_interval=20.0, scale=scale)
    ], top=layout.CONTENT_TOP)

    # These repaint only when their data changes, so check often: at start-up
    # it arrives while the first page is already on screen.
    if space is not None:
        add_page("space_weather", lang.tr("Space Weather / Ham Conditions"), lambda b, c: [
            SpaceWeatherLayer(x=b[0], y=b[1], w=b[2], h=b[3], get_report=space.report,
                              min_interval=2.0, scale=scale)
        ], top=layout.CONTENT_TOP)
        add_page("space_images", lang.tr("Aurora and Sun"), lambda b, c: [
            SpaceImagesLayer(x=b[0], y=b[1], w=b[2], h=b[3], get_report=lambda: space.pictures(
                                 ("aurora", "AURORA FORECAST"),
                                 ("sun", "SOLAR ULTRAVIOLET IMAGER")),
                             min_interval=2.0, scale=scale)
        ], top=layout.CONTENT_TOP)
        add_page("space_charts", lang.tr("HF Absorption and Overview"), lambda b, c: [
            SpaceImagesLayer(x=b[0], y=b[1], w=b[2], h=b[3], get_report=lambda: space.pictures(
                                 ("absorption", "HF ABSORPTION PREDICTION (D-RAP)"),
                                 ("overview", "SPACE WEATHER OVERVIEW")),
                             min_interval=2.0, scale=scale, split=0.65)
        ], top=layout.CONTENT_TOP)

    add_page("night_sky", lang.tr("Night Sky"), lambda b, c: [
        NightSkyLayer(x=b[0], y=b[1], w=b[2], h=b[3],
                      get_report=lambda: read("night_sky", {}) or {},
                      min_interval=2.0, scale=scale)
    ], top=layout.CONTENT_TOP)

    add_page("cloud_map", lang.tr("Cloud Cover"), lambda b, c: [
        CloudLayer(x=b[0], y=b[1], w=b[2], h=b[3], min_interval=0.75,
                   get_new_frames=lambda c=c: (
                       lambda fn: fn() if callable(fn) else []
                   )(c.store.get("cloud_new_frames")),
                   frame_hold=1, scale=scale)
    ], top=layout.CONTENT_TOP)

    # One set of page layers shared by every location (they read from the
    # active one), except the animated maps, which are built per location.
    built: dict = {}

    def page_layers(name: str, i: int) -> list[Layer]:
        key = (name, i) if name in ("radar", "cloud_map") else name
        if key not in built:
            built[key] = build_page(name, *registered[name], contexts[i])
        return built[key]

    for i, context in enumerate(contexts):
        for name in [page for listed in cfg.pages for page in (listed, *_MAP_PAGES.get(listed, ()))]:
            if name not in registered:
                continue
            if name.startswith("space_") and i > 0:
                continue        # the same everywhere: once per rotation is enough
            if name == "cloud_map" and abs(context.loc.lat) > cloud_map.MAX_LATITUDE:
                continue
            if name == "surf" and not context.loc.has_surf:
                continue
            pages.append({"name": name, "layers": page_layers(name, i), "loc": i})
    if not pages and registered:
        # Every chosen page was unavailable (e.g. only "surf" with no surf
        # spot): fall back to the first one that exists rather than a blank.
        first = next(iter(registered))
        pages.append({"name": first, "layers": page_layers(first, 0), "loc": 0})

    def on_location(i: int) -> None:
        active["i"] = i
        set_active_timezone(contexts[i].tz)

    # Outside the rotation: shown only when a new alert breaks in.
    on_air: dict = {"alert": None}
    alert_layers = build_page("alert", lang.tr("Weather Alert"), lambda b, c: [
        AlertPageLayer(x=b[0], y=b[1], w=b[2], h=b[3], get_report=lambda: alert_report(on_air["alert"]),
                       min_interval=0.25, scale=scale)
    ], layout.CONTENT_TOP, contexts[0])

    cycler = PageCycler(pages, cfg.page_duration_sec, on_location=on_location,
                        persistent=[header_current, clock, ticker, alert_bar],
                        alert_layers=alert_layers,
                        set_alert=lambda alert: on_air.update(alert=alert))
    if pages:
        cycler.activate(0)
    return layers, cycler


# ---------------------------------------------------------------------------
# Shutdown watcher
# ---------------------------------------------------------------------------

def _build_disable_checker() -> Optional[Callable[[], bool]]:
    """Stop the renderer if the Dispatcharr plugin is disabled from the UI."""
    plugin_key = os.environ.get("PWS_PLUGIN_KEY")
    if not plugin_key:
        return None
    interval = float(os.environ.get("PWS_DISABLE_CHECK_INTERVAL", "5"))
    state = {"last": 0.0, "ready": False}

    def should_stop() -> bool:
        now = time.time()
        if now - state["last"] < interval:
            return False
        state["last"] = now
        try:
            import django
            if not state["ready"]:
                os.environ.setdefault("DJANGO_SETTINGS_MODULE", "dispatcharr.settings")
                django.setup()
                state["ready"] = True
            from apps.plugins.models import PluginConfig
            config = PluginConfig.objects.filter(key=plugin_key).first()
            if not config or not config.enabled:
                return True
            return False
        except Exception:
            return False

    return should_stop


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def _find_music_tracks(cfg: Config) -> list[Path]:
    """
    Locate the background-music tracks (the generic ones; any condition
    folder will do for WeatherAware Music).

    Returns an empty list when music is disabled or no audio files are present,
    in which case the stream carries a silent audio track. Every outcome is
    logged so a silent channel can be diagnosed from the station's log alone.
    """
    if cfg.music_volume <= 0.0:
        print("[music] disabled (volume is 0)", flush=True)
        return []
    if not cfg.music_dir:
        print("[music] no music directory could be located", flush=True)
        return []

    directory = Path(cfg.music_dir).expanduser()
    if not directory.is_dir():
        print(f"[music] directory not found: {directory}", flush=True)
        return []

    tracks = scan_tracks(directory)
    if cfg.weather_music:
        folders = sorted(set(CONDITION_FOLDERS.values()))
        matched = {name: scan_tracks(directory / name) for name in folders}
        print("[music] WeatherAware Music on: " + ", ".join(
            f"{name} {len(found) or 'uses generic'}" for name, found in matched.items()), flush=True)
        tracks = tracks or [t for found in matched.values() for t in found]
    if not tracks:
        print(
            f"[music] no audio files in {directory} - the channel will be "
            f"silent. Drop .mp3/.m4a/.aac/.flac/.ogg/.wav files there and "
            f"restart to enable background music.",
            flush=True,
        )
        return []

    print(
        f"[music] {len(tracks)} track(s) in {directory} at "
        f"{int(cfg.music_volume * 100)}% volume - playing all of them in "
        f"shuffled order, repeating the whole list",
        flush=True,
    )
    return tracks


def _build_music_input(cfg: Config, get_icon: Optional[Callable[[], Optional[str]]] = None,
                       ) -> tuple[Optional[MusicFeeder], str | None]:
    """
    Returns ``(feeder, music_playlist)``.

    Normally a feeder thread decodes every track in the folder, one after
    another in shuffled order, into a pipe that ffmpeg reads as one endless
    audio stream (see pws/music.py). The whole list repeats, reshuffled, each
    time it finishes. It also plays the weather alert sound, so it runs
    without music too unless alerts may not interrupt. Only on platforms
    without named pipes does this fall back to a concat playlist of the folder.
    """
    tracks = _find_music_tracks(cfg)
    if not tracks and cfg.alert_interrupt == "off":
        return None, None
    feeder = start_music(Path(cfg.music_dir or ".").expanduser(),
                         get_icon=get_icon if cfg.weather_music else None,
                         volume=cfg.music_volume if cfg.music_dir else 0.0)
    if feeder:
        return feeder, None
    return None, _write_concat_playlist(tracks) if tracks else None


def _write_concat_playlist(tracks: list[Path]) -> str | None:
    tracks = list(tracks)
    random.shuffle(tracks)

    # One playlist per station process: sibling stations share a plugin key, and
    # a fixed name can also collide with a leftover from a previous run under a
    # different user - either way that's a stuck file neither this process nor
    # the next can overwrite, since /tmp's sticky bit blocks cross-user
    # overwrite *and* delete. A pid-suffixed name sidesteps that entirely.
    key = os.environ.get("PWS_PLUGIN_KEY", "pws")
    station = os.environ.get("PWS_STATION_INDEX", "1")
    playlist = Path(tempfile.gettempdir()) / f"{key}_station{station}_{os.getpid()}_music.txt"
    try:
        with playlist.open("w", encoding="utf-8") as fh:
            for track in tracks:
                fh.write("file '%s'\n" % track.as_posix().replace("'", "'\\''"))
    except OSError as exc:
        print(f"[music] could not write playlist to {playlist}: {exc} "
              f"- the channel will be silent.", flush=True)
        return None
    return str(playlist)


def main(argv: Optional[list[str]] = None) -> int:
    cfg = parse_args(argv)
    lang.set_language(cfg.language)
    logrotate.start(os.environ.get("PWS_LOG_PATH"))

    if not cfg.api_key:
        print("[pws] FATAL: no API key. Pass --api-key or set "
              "PIRATE_WEATHER_API_KEY.", flush=True)
        return 2

    # Resolve each location (ZIP -> coordinates and a display name).
    locations: list[Location] = []
    for loc in cfg.locations:
        if (loc.lat is None or loc.lon is None) and loc.zip:
            lookup = resolve_zip(loc.zip)
            if lookup:
                loc.lat = loc.lat if loc.lat is not None else lookup.get("lat")
                loc.lon = loc.lon if loc.lon is not None else lookup.get("lon")
                if not loc.name or loc.name == "PWS":
                    city = (lookup.get("city") or "").strip()
                    state = (lookup.get("state") or "").strip()
                    loc.name = f"{city}, {state}".strip(", ") or loc.name
        if loc.lat is None or loc.lon is None:
            print(f"[pws] WARNING: could not resolve location {loc.name or loc.zip!r}; "
                  f"skipping it", flush=True)
            continue
        loc.name = loc.name or f"{loc.lat:.3f}, {loc.lon:.3f}"
        locations.append(loc)
    if not locations:
        print("[pws] FATAL: could not resolve a location. Provide a "
              "valid --zip or explicit --lat/--lon.", flush=True)
        return 2

    units = normalize.units_for(cfg.units)
    set_clock_24h(cfg.clock_24h)

    contexts: list[LocationContext] = []
    for loc in locations:
        try:
            client = PirateWeatherClient(
                api_key=cfg.api_key, lat=loc.lat, lon=loc.lon, units=cfg.units,
                cache_ttl=cfg.data_interval_sec,
                secondary_ttl=cfg.regional_interval_sec,
                user_agent=cfg.user_agent,
            )
        except PirateWeatherError as exc:
            print(f"[pws] FATAL: {exc}", flush=True)
            return 2
        # Timezone: prefer the explicit setting, else let the API tell us.
        tz_name = cfg.timezone
        if not tz_name:
            try:
                tz_name = client.timezone_name()
            except PirateWeatherError as exc:
                print(f"[pws] WARNING: initial fetch failed for {loc.name}: {exc}", flush=True)
                tz_name = None
        tz = resolve_timezone(tz_name, loc.lat, loc.lon)
        contexts.append(LocationContext(loc=loc, client=client, tz=tz))
        print(f"[pws] location={loc.name} ({loc.lat:.3f},{loc.lon:.3f}) "
              f"tz={tz or 'system'} units={cfg.units}", flush=True)
    set_active_timezone(contexts[0].tz)
    if len(contexts) > 1:
        print(f"[pws] channel shows {len(contexts)} locations in turn: "
              + " · ".join(c.loc.name for c in contexts), flush=True)

    output_w = int(cfg.width) if cfg.width > 0 else BASE_WIDTH
    output_h = int(cfg.height) if cfg.height > 0 else BASE_HEIGHT
    scale = min(output_w / BASE_WIDTH, output_h / BASE_HEIGHT)

    def current_icon() -> Optional[str]:
        """Condition WeatherAware Music follows: the channel's first location."""
        lead = contexts[0]
        if lead.store is not None:
            icon = (lead.store.get("current") or {}).get("icon")
            if icon:
                return icon
        return first_icon

    # The start-up forecast is already cached, so music can match the weather
    # from its first note instead of switching once the data store fills.
    first_icon = None
    if cfg.weather_music:
        try:
            first_icon = normalize.build_current(contexts[0].client.forecast(), units, "")["icon"]
        except Exception:
            pass
    feeder, music_playlist = _build_music_input(cfg, current_icon)
    streamer = FFMPEGStreamer(
        width=output_w, height=output_h, fps=cfg.output_fps,
        out_url=cfg.out_url, out_width=output_w, out_height=output_h,
        music_fifo=str(feeder.fifo_path) if feeder else None, music_playlist=music_playlist,
        # The feeder sets its own volume, so alerts aren't turned down too.
        music_volume=1.0 if feeder else cfg.music_volume,
        video_encoder="auto", encoder_preset="veryfast",
        vb_kbps=cfg.video_kbps, ab_kbps=128,
        gop_seconds=1.0, srt_latency_ms=120, udp_pkt_size=1316,
        pat_period=0.5, pcr_period_ms=40, print_cmd=True,
    )
    streamer.start()

    # Build the icon animation loops before the first frame so playback never
    # stalls mid-stream.
    icons_anim.prewarm(
        icons_anim.SUPPORTED,
        [int(round(v * scale)) for v in (62, 84, 96, 190)],
    )

    station = os.environ.get("PWS_STATION_INDEX")
    board = status.StatusBoard(
        status.status_path(Path(__file__).resolve().parents[1], station) if station else None)
    space = None
    if "space_weather" in cfg.pages:
        space = space_weather.SpaceWeatherClient(
            cfg.user_agent, southern=contexts[0].loc.lat < 0)
        space.start()
    aurora = night_sky.AuroraClient(cfg.user_agent) if "night_sky" in cfg.pages else None
    for context in contexts:
        context.poller = NWSAlertPoller(context.loc.lat, context.loc.lon, cfg.user_agent)
        context.poller.start()
        context.store = _make_datastore(cfg, context.loc, context.client, units,
                                        output_w, output_h, scale, tz=context.tz, board=board,
                                        aurora=aurora)
    layers, cycler = _build_layers(cfg, contexts, output_w, output_h, scale, space)
    compositor = Compositor(w=output_w, h=output_h)
    scheduler = Scheduler(layers=layers, cfr_hz=cfg.output_fps)
    cycler.start()

    def alert_source(context: LocationContext) -> tuple[str, Optional[list[dict]]]:
        fresh = context.poller.alerts()
        return ("nws", fresh) if fresh is not None else ("forecast", context.store.get("alerts"))

    interrupter = AlertInterrupter(
        [lambda c=c: alert_source(c) for c in contexts],
        show=cycler.show_alert, release=cycler.release,
        sound=feeder.interrupt if feeder else None,
        seconds=cfg.alert_seconds, mode=cfg.alert_interrupt)
    interrupter.start()

    def on_present(frame: bytes) -> None:
        try:
            streamer.send(frame)
        except Exception as exc:
            print(f"[stream] write failed: {exc!r}", flush=True)

    try:
        scheduler.run_forever(compositor=compositor, on_present=on_present,
                              should_stop=_build_disable_checker())
    except KeyboardInterrupt:
        pass
    finally:
        shutdowns = [interrupter.stop, cycler.stop, streamer.stop]
        if space is not None:
            shutdowns.append(space.stop)
        for context in contexts:
            shutdowns += [context.store.stop, context.poller.stop]
        for shutdown in shutdowns:
            try:
                shutdown()
            except Exception:
                pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
