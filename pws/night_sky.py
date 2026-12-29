"""
Tonight's sky for one location: how good the stargazing will be, when it is
truly dark, what the moon and planets are doing, the chance of aurora and the
next meteor shower.

Sun, moon and planet positions are computed here (Paul Schlyter's compact
orbital elements, good to a few arcminutes - far finer than "low in the west
after dusk" needs). Cloud cover comes from the forecast already fetched.
Atmospheric steadiness ("seeing") and transparency come from 7Timer!, aurora
odds from NOAA SWPC's OVATION model; both are free and keyless, and the page
simply shows "--" for them when they can't be reached.
"""
from __future__ import annotations

import math
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

import requests

from pws import lang
from pws.utils import fmt_time, month_day, to_local

SEEING_URL = "https://www.7timer.info/bin/api.pl"
AURORA_URL = "https://services.swpc.noaa.gov/json/ovation_aurora_latest.json"

_STEP = timedelta(minutes=5)
_RAD = math.pi / 180.0

#: Name, peak (month, day), typical meteors per hour under a dark sky.
METEOR_SHOWERS = (
    ("Quadrantids", 1, 3, 110), ("Lyrids", 4, 22, 18), ("Eta Aquariids", 5, 6, 50),
    ("Delta Aquariids", 7, 30, 25), ("Perseids", 8, 12, 100), ("Orionids", 10, 21, 20),
    ("Leonids", 11, 17, 10), ("Geminids", 12, 14, 150), ("Ursids", 12, 22, 10),
)

#: Orbital elements at the epoch and their change per day:
#: N, i, w (degrees), a (AU), e, M (degrees).
_PLANETS = {
    "Mercury": ((48.3313, 3.24587e-5), (7.0047, 5.0e-8), (29.1241, 1.01444e-5),
                0.387098, (0.205635, 5.59e-10), (168.6562, 4.0923344368)),
    "Venus": ((76.6799, 2.4659e-5), (3.3946, 2.75e-8), (54.8910, 1.38374e-5),
              0.723330, (0.006773, -1.302e-9), (48.0052, 1.6021302244)),
    "Mars": ((49.5574, 2.11081e-5), (1.8497, -1.78e-8), (286.5016, 2.92961e-5),
             1.523688, (0.093405, 2.516e-9), (18.6021, 0.5240207766)),
    "Jupiter": ((100.4542, 2.76854e-5), (1.3030, -1.557e-7), (273.8777, 1.64505e-5),
                5.20256, (0.048498, 4.469e-9), (19.8950, 0.0830853001)),
    "Saturn": ((113.6634, 2.3898e-5), (2.4886, -1.081e-7), (339.3939, 2.97661e-5),
               9.55475, (0.055546, -9.499e-9), (316.9670, 0.0334442282)),
}


# -- positions -------------------------------------------------------------------

def _days(at: datetime) -> float:
    return (at - datetime(1999, 12, 31, tzinfo=timezone.utc)).total_seconds() / 86400.0


def _orbit(N: float, i: float, w: float, a: float, e: float, M: float) -> tuple[float, float, float]:
    """Position in its orbit -> ecliptic x, y, z (same unit as ``a``)."""
    M = math.radians(M % 360.0)
    E = M + e * math.sin(M) * (1 + e * math.cos(M))
    for _ in range(8):
        E -= (E - e * math.sin(E) - M) / (1 - e * math.cos(E))
    xv, yv = a * (math.cos(E) - e), a * math.sqrt(1 - e * e) * math.sin(E)
    r, u = math.hypot(xv, yv), math.atan2(yv, xv) + w * _RAD
    N, i = N * _RAD, i * _RAD
    return (r * (math.cos(N) * math.cos(u) - math.sin(N) * math.sin(u) * math.cos(i)),
            r * (math.sin(N) * math.cos(u) + math.cos(N) * math.sin(u) * math.cos(i)),
            r * math.sin(u) * math.sin(i))


def _sun_ecliptic(d: float) -> tuple[float, float]:
    """Geocentric (x, y) of the sun in AU; it stays in the ecliptic plane."""
    x, y, _ = _orbit(0.0, 0.0, 282.9404 + 4.70935e-5 * d, 1.0,
                     0.016709 - 1.151e-9 * d, 356.0470 + 0.9856002585 * d)
    return x, y


def _moon_ecliptic(d: float) -> tuple[float, float, float]:
    """Geocentric moon position, in Earth radii."""
    N, w = 125.1228 - 0.0529538083 * d, 318.0634 + 0.1643573223 * d
    Mm = 115.3654 + 13.0649929509 * d
    x, y, z = _orbit(N, 5.1454, w, 60.2666, 0.0549, Mm)
    lon, lat = math.degrees(math.atan2(y, x)), math.degrees(math.atan2(z, math.hypot(x, y)))
    r = math.sqrt(x * x + y * y + z * z)
    Ms, ws = 356.0470 + 0.9856002585 * d, 282.9404 + 4.70935e-5 * d
    D = N + w + Mm - (Ms + ws)
    F = w + Mm
    sin = lambda v: math.sin(v * _RAD)
    cos = lambda v: math.cos(v * _RAD)
    # The sun's main pulls on the moon's orbit.
    lon += (-1.274 * sin(Mm - 2 * D) + 0.658 * sin(2 * D) - 0.186 * sin(Ms)
            - 0.059 * sin(2 * Mm - 2 * D) - 0.057 * sin(Mm - 2 * D + Ms)
            + 0.053 * sin(Mm + 2 * D) + 0.046 * sin(2 * D - Ms) + 0.041 * sin(Mm - Ms)
            - 0.035 * sin(D) - 0.031 * sin(Mm + Ms) - 0.015 * sin(2 * F - 2 * D)
            + 0.011 * sin(Mm - 4 * D))
    lat += (-0.173 * sin(F - 2 * D) - 0.055 * sin(Mm - F - 2 * D)
            - 0.046 * sin(Mm + F - 2 * D) + 0.033 * sin(F + 2 * D) + 0.017 * sin(2 * Mm + F))
    r += -0.58 * cos(Mm - 2 * D) - 0.46 * cos(2 * D)
    return (r * cos(lon) * cos(lat), r * sin(lon) * cos(lat), r * sin(lat))


def _ecliptic(body: str, d: float) -> tuple[float, float, float]:
    xs, ys = _sun_ecliptic(d)
    if body == "Sun":
        return xs, ys, 0.0
    if body == "Moon":
        return _moon_ecliptic(d)
    N, i, w, a, e, M = _PLANETS[body]
    x, y, z = _orbit(N[0] + N[1] * d, i[0] + i[1] * d, w[0] + w[1] * d, a,
                     e[0] + e[1] * d, M[0] + M[1] * d)
    return x + xs, y + ys, z


def alt_az(body: str, at: datetime, lat: float, lon: float) -> tuple[float, float]:
    """Altitude and azimuth in degrees (azimuth clockwise from north)."""
    d = _days(at)
    x, y, z = _ecliptic(body, d)
    tilt = (23.4393 - 3.563e-7 * d) * _RAD
    y, z = y * math.cos(tilt) - z * math.sin(tilt), y * math.sin(tilt) + z * math.cos(tilt)
    ra, dec = math.atan2(y, x), math.atan2(z, math.hypot(x, y))
    sun_lon = 356.0470 + 0.9856002585 * d + 282.9404 + 4.70935e-5 * d
    sidereal = (sun_lon + 180.0 + (d % 1.0) * 360.0 + lon) * _RAD
    ha, phi = sidereal - ra, lat * _RAD
    alt = math.asin(max(-1.0, min(1.0, math.sin(phi) * math.sin(dec)
                                  + math.cos(phi) * math.cos(dec) * math.cos(ha))))
    az = math.atan2(-math.cos(dec) * math.sin(ha),
                    math.sin(dec) * math.cos(phi) - math.cos(dec) * math.cos(ha) * math.sin(phi))
    altitude = math.degrees(alt)
    if body == "Moon":      # close enough that where you stand on Earth matters
        altitude -= math.degrees(math.asin(math.cos(alt) / math.sqrt(x * x + y * y + z * z)))
    return altitude, math.degrees(az) % 360.0


def moon_phase(at: datetime) -> tuple[float, float]:
    """(phase 0-1 with 0 = new and 0.5 = full, lit fraction 0-1)."""
    d = _days(at)
    xs, ys = _sun_ecliptic(d)
    xm, ym, _ = _moon_ecliptic(d)
    angle = (math.degrees(math.atan2(ym, xm) - math.atan2(ys, xs))) % 360.0
    return angle / 360.0, (1 - math.cos(angle * _RAD)) / 2.0


# -- the night -------------------------------------------------------------------

def _crossings(times: list[datetime], alts: list[float], level: float) -> list[tuple[datetime, bool]]:
    """Moments the altitude passes ``level``: (when, rising?)."""
    out = []
    for i in range(1, len(alts)):
        a, b = alts[i - 1] - level, alts[i] - level
        if (a < 0) != (b < 0):
            out.append((times[i - 1] + (times[i] - times[i - 1]) * (a / (a - b)), b > a))
    return out


def night_window(now: datetime, lat: float, lon: float) -> dict:
    """
    The night in progress, or the coming one: noon to noon by the sun, moving
    on to the next once the sun is up. ``dusk``/``dawn`` bound full darkness
    (sun 18 degrees down) and are None when it never gets that dark.
    """
    noon = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(hours=12 - lon / 15.0)
    while noon > now:
        noon -= timedelta(days=1)
    while noon <= now - timedelta(days=1):
        noon += timedelta(days=1)
    for _ in range(2):
        times = [noon + _STEP * i for i in range(289)]
        sun = [alt_az("Sun", t, lat, lon)[0] for t in times]
        rises = [t for t, up in _crossings(times, sun, -0.833) if up]
        if rises and now >= rises[-1]:
            noon += timedelta(days=1)
            continue
        break
    sets = [t for t, up in _crossings(times, sun, -0.833) if not up]
    dark = _crossings(times, sun, -18.0)
    return {
        "times": times, "sun": sun,
        "sunset": sets[0] if sets else None, "sunrise": rises[-1] if rises else None,
        "dusk": next((t for t, up in dark if not up), None),
        "dawn": next((t for t, up in dark if up), None),
        "always_dark": max(sun) < -18.0,
    }


_COMPASS = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")
_COMPASS_ES = ("N", "NE", "E", "SE", "S", "SO", "O", "NO")


def _direction(azimuth: float) -> str:
    names = _COMPASS_ES if lang.current() == "es" else _COMPASS
    return names[int(azimuth / 45.0 + 0.5) % 8]


def visible_planets(night: dict, lat: float, lon: float) -> list[dict]:
    """Naked-eye planets at least 10 degrees up while the sky is dark enough."""
    slots = [t for t, alt in zip(night["times"][::3], night["sun"][::3]) if alt <= -6.0]
    if not slots:
        return []
    out = []
    for name in _PLANETS:
        seen = [(t, *alt_az(name, t, lat, lon)) for t in slots]
        seen = [s for s in seen if s[1] >= 10.0]
        if not seen:
            continue
        early = seen[0][0] <= slots[0] + timedelta(minutes=45)
        late = seen[-1][0] >= slots[-1] - timedelta(minutes=45)
        when = ("All night" if early and late else "Evening" if early
                else "Before dawn" if late else "Overnight")
        # Point at where to look first: low in the evening sky it is about to
        # set, before dawn it is at its best just before the sky brightens.
        best = seen[0] if early and not late else max(seen, key=lambda s: s[1])
        out.append({"name": lang.tr(name), "when": lang.tr(when),
                    "direction": _direction(best[2]), "altitude": int(round(best[1]))})
    return out


def next_meteor_shower(today: date) -> dict:
    options = []
    for name, month, day, rate in METEOR_SHOWERS:
        peak = date(today.year, month, day)
        if peak < today:
            peak = date(today.year + 1, month, day)
        options.append((peak, name, rate))
    peak, name, rate = min(options)
    return {"name": lang.tr(name), "date": month_day(datetime(peak.year, peak.month, peak.day)),
            "days": (peak - today).days, "rate": rate}


# -- outside data ------------------------------------------------------------------

class SeeingClient:
    """7Timer! astronomical seeing and transparency for one place."""

    def __init__(self, lat: float, lon: float, user_agent: str) -> None:
        # The model grid is coarser than this; no need to send an exact spot.
        self._params = {"lat": f"{lat:.1f}", "lon": f"{lon:.1f}", "product": "astro", "output": "json"}
        self._headers = {"User-Agent": user_agent}
        self._rows: list[dict] = []
        self._good_at = self._retry_at = 0.0

    def rows(self) -> list[dict]:
        now = time.time()
        if now >= self._retry_at:
            try:
                resp = requests.get(SEEING_URL, params=self._params, headers=self._headers, timeout=15)
                resp.raise_for_status()
                self._rows = parse_seeing(resp.json())
                self._good_at, self._retry_at = now, now + 3 * 3600
            except (requests.RequestException, ValueError) as exc:
                print(f"[sky] seeing fetch failed: {exc.__class__.__name__}", flush=True)
                self._retry_at = now + 1800
        return self._rows if now - self._good_at < 24 * 3600 else []


def parse_seeing(payload: Any) -> list[dict]:
    """[{at, cloud 0-1, seeing 1-8, transparency 1-8}], 1 being best."""
    payload = payload if isinstance(payload, dict) else {}
    start = datetime.strptime(str(payload.get("init")), "%Y%m%d%H").replace(tzinfo=timezone.utc)
    out = []
    for row in payload.get("dataseries") or []:
        try:
            cloud, seeing, clarity = (int(row[k]) for k in ("cloudcover", "seeing", "transparency"))
            at = start + timedelta(hours=int(row["timepoint"]))
        except (KeyError, TypeError, ValueError):
            continue
        out.append({"at": at,       # -9999 marks missing values
                    "cloud": (cloud - 1) / 8.0 if 1 <= cloud <= 9 else None,
                    "seeing": seeing if 1 <= seeing <= 8 else None,
                    "transparency": clarity if 1 <= clarity <= 8 else None})
    return out


class AuroraClient:
    """OVATION aurora odds. One ~1 MB worldwide grid shared by every location."""

    def __init__(self, user_agent: str) -> None:
        self._headers = {"User-Agent": user_agent}
        self._lock = threading.Lock()
        self._grid: dict[tuple[int, int], int] = {}
        self._good_at = self._retry_at = 0.0

    def chance(self, lat: float, lon: float) -> Optional[int]:
        """Percent chance of aurora overhead within the hour or so."""
        with self._lock:
            now = time.time()
            if now >= self._retry_at:
                self._retry_at = now + 1800
                try:
                    resp = requests.get(AURORA_URL, headers=self._headers, timeout=20)
                    resp.raise_for_status()
                    self._grid = {(int(x), int(y)): int(v)
                                  for x, y, v in resp.json()["coordinates"]}
                    self._good_at = now
                except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
                    print(f"[sky] aurora fetch failed: {exc.__class__.__name__}", flush=True)
            if now - self._good_at > 2 * 3600:
                return None
            return self._grid.get((int(round(lon)) % 360, int(round(lat))))


# -- the page ------------------------------------------------------------------------

def _grade(value: Optional[float]) -> str:
    """7Timer's 1 (best) to 8 scale in words."""
    if value is None:
        return "--"
    return lang.tr("Excellent" if value <= 2 else "Good" if value <= 4
                   else "Fair" if value <= 6 else "Poor")


def rate(cloud: Optional[float], moonlight: float, seeing: Optional[float],
         transparency: Optional[float], has_dark: bool) -> str:
    """Overall verdict. Clouds dominate; moonlight and murky air take the edge off."""
    if cloud is None:
        return "--"
    score = 100 * (1 - cloud) - 25 * moonlight
    score -= sum(10 for v in (seeing, transparency) if v is not None and v > 5)
    if not has_dark:
        score = min(score, 50)
    return ("EXCELLENT" if score >= 80 else "GOOD" if score >= 60
            else "FAIR" if score >= 35 else "POOR")


def build_report(lat: float, lon: float, payload: Optional[dict] = None,
                 seeing_rows: Optional[list[dict]] = None, aurora: Optional[int] = None,
                 now: Optional[datetime] = None) -> dict:
    """Everything the page shows, in the calling thread's timezone and language."""
    now = now or datetime.now(timezone.utc)
    night = night_window(now, lat, lon)
    times, sun = night["times"], night["sun"]
    seeing_rows = seeing_rows or []
    has_dark = night["dusk"] is not None or night["always_dark"]

    # The part of the night worth observing in: full darkness, or failing that
    # whatever twilight there is.
    limit = -18.0 if has_dark else -6.0
    usable = [t for t, alt in zip(times, sun) if alt <= limit]
    ahead = [t for t in usable if t >= now] or usable

    hourly = {}
    for row in ((payload or {}).get("hourly") or {}).get("data") or []:
        try:
            hourly[int(row["time"]) // 3600] = float(row["cloudCover"])
        except (KeyError, TypeError, ValueError):
            continue

    def nearest(at: datetime, key: str) -> Optional[float]:
        rows = [r for r in seeing_rows if r[key] is not None]
        row = min(rows, key=lambda r: abs(r["at"] - at), default=None)
        return row[key] if row and abs(row["at"] - at) <= timedelta(hours=3) else None

    def cloud_at(at: datetime) -> Optional[float]:
        value = hourly.get(int(at.timestamp()) // 3600)
        return nearest(at, "cloud") if value is None else value

    def mean(values: list) -> Optional[float]:
        values = [v for v in values if v is not None]
        return sum(values) / len(values) if values else None

    sample = ahead[::12]
    cloud = mean([cloud_at(t) for t in sample])
    seeing = mean([nearest(t, "seeing") for t in sample])
    transparency = mean([nearest(t, "transparency") for t in sample])

    moon = [alt_az("Moon", t, lat, lon)[0] for t in times]
    phase, lit = moon_phase(ahead[len(ahead) // 2] if ahead else now)
    up = [m > 0 for t, m in zip(times, moon) if ahead and ahead[0] <= t <= ahead[-1]]
    moonlight = lit * (sum(up) / len(up)) if up else 0.0
    # Upper limb on the horizon, allowing for refraction.
    moves = _crossings(times, moon, -0.833)

    def clock(at: Optional[datetime]) -> str:
        return fmt_time(to_local(at)) if at else "--"

    hours = []
    for t, alt in zip(times, sun):
        local = to_local(t)
        if alt < -0.833 and local.minute < 5:
            hours.append({"at": local, "cloud": cloud_at(t), "dark": alt <= -18.0})

    if night["always_dark"]:
        dark = lang.tr("Dark all day")
    elif has_dark:
        dark = f"{clock(night['dusk'])} – {clock(night['dawn'])}"
    elif usable:
        dark = lang.tr("Twilight all night")
    else:
        dark = lang.tr("No darkness tonight")

    return {
        "available": True,
        "rating": rate(cloud, moonlight, seeing, transparency, has_dark) if usable else "POOR",
        "cloud": None if cloud is None else int(round(cloud * 100)),
        "dark": dark,
        "seeing": _grade(seeing), "transparency": _grade(transparency),
        "moon_phase": phase, "moon_lit": int(round(lit * 100)),
        "moonrise": clock(next((t for t, rising in moves if rising), None)),
        "moonset": clock(next((t for t, rising in moves if not rising), None)),
        "aurora": aurora,
        "planets": visible_planets(night, lat, lon),
        "hours": hours,
        "shower": next_meteor_shower(to_local(now).date()),
    }
