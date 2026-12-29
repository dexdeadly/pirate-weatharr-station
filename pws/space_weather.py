"""
Space weather for amateur radio, from NOAA's Space Weather Prediction Center.

Same figures as https://www.spaceweather.gov/communities/radio-communications,
taken from SWPC's public data files: no key, no quota, and the same for every
location on Earth, so one client serves the whole channel. Each file is
fetched on its own; when one fails its last good values stay up until they are
too old to be useful, then show as "--".
"""
from __future__ import annotations

import re
import threading
import time
from datetime import datetime, timedelta, timezone
from io import BytesIO
from typing import Any, Optional

import requests
from PIL import Image

from pws import lang

BASE_URL = "https://services.swpc.noaa.gov/"
POLL_SEC = 300

#: name -> (path, seconds between fetches, seconds until the data is too old)
FEEDS = {
    "scales": ("products/noaa-scales.json", 300, 3 * 3600),
    "kp": ("products/noaa-planetary-k-index.json", 900, 9 * 3600),
    "wwv": ("text/wwv.txt", 900, 12 * 3600),
    "flux": ("products/summary/10cm-flux.json", 1800, 36 * 3600),
    "wind": ("products/summary/solar-wind-speed.json", 300, 2 * 3600),
    "mag": ("products/summary/solar-wind-mag-field.json", 300, 2 * 3600),
    "xray": ("json/goes/primary/xrays-6-hour.json", 300, 2 * 3600),
    "alerts": ("products/alerts.json", 300, 2 * 3600),
    # Pictures. Each carries its own time stamp.
    "aurora": ("images/animations/ovation/north/latest.jpg", 900, 3 * 3600),
    "sun": ("images/animations/suvi/primary/304/latest.png", 900, 6 * 3600),
    "absorption": ("images/animations/d-rap/global/latest.png", 600, 2 * 3600),
    "overview": ("images/swx-overview-large.gif", 600, 3 * 3600),
}
_PICTURES = (".jpg", ".png", ".gif")

GOOD, FAIR, POOR = "GOOD", "FAIR", "POOR"


def _num(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def _utc(text: Any, fmt: str = "%Y-%m-%dT%H:%M:%S") -> Optional[datetime]:
    try:
        return datetime.strptime(str(text).strip().rstrip("Z"), fmt).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _picture(data: bytes) -> Image.Image:
    """Decode, with any transparency over black."""
    image = Image.open(BytesIO(data)).convert("RGBA")
    return Image.alpha_composite(Image.new("RGBA", image.size, (0, 0, 0, 255)), image).convert("RGB")


# -- parsing ---------------------------------------------------------------

def xray_class(flux: Optional[float]) -> str:
    """GOES 0.1-0.8 nm flux (W/m2) -> flare class, e.g. 5.8e-7 -> 'B5.8'."""
    if flux is None or flux <= 0:
        return "--"
    for letter, floor in (("X", 1e-4), ("M", 1e-5), ("C", 1e-6), ("B", 1e-7)):
        if flux >= floor:
            break
    else:
        letter, floor = "A", 1e-8
    return f"{letter}{int(flux / floor * 10 + 1e-6) / 10:.1f}"


def parse_wwv(text: str) -> dict:
    out: dict[str, Optional[float]] = {}
    for key, pattern in (("sfi", r"Solar flux (\d+)"),
                         ("a", r"planetary A-index (\d+)"),
                         ("k", r"K-index at .*? was ([\d.]+)")):
        match = re.search(pattern, text or "", re.S)
        out[key] = _num(match.group(1).rstrip(".")) if match else None
    return out


def parse_scales(payload: Any) -> dict:
    """Current R/S/G levels plus what is forecast for the next 24 hours."""
    payload = payload if isinstance(payload, dict) else {}

    def level(day: str, scale: str) -> Optional[int]:
        value = _num(((payload.get(day) or {}).get(scale) or {}).get("Scale"))
        return None if value is None else int(value)

    def chance(scale: str, field: str) -> Optional[int]:
        value = _num(((payload.get("1") or {}).get(scale) or {}).get(field))
        return None if value is None else int(value)

    return {"R": level("0", "R"), "S": level("0", "S"), "G": level("0", "G"),
            "R_chance": chance("R", "MinorProb"), "S_chance": chance("S", "Prob"),
            "G_next": level("1", "G")}


def parse_kp(rows: Any) -> list[dict]:
    out = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        at, kp = _utc(row.get("time_tag")), _num(row.get("Kp"))
        if at is not None and kp is not None:
            out.append({"at": at, "kp": kp})
    return sorted(out, key=lambda r: r["at"])


def latest_xray(rows: Any) -> Optional[float]:
    for row in reversed(rows if isinstance(rows, list) else []):
        if isinstance(row, dict) and row.get("energy") == "0.1-0.8nm":
            flux = _num(row.get("flux"))
            if flux:
                return flux
    return None


def parse_alerts(rows: Any, now: Optional[datetime] = None) -> list[dict]:
    """
    Alerts in force that matter to HF operators: geomagnetic storm watches,
    warnings and alerts (G1 and up) and radio blackouts. The feed holds weeks
    of history, so expiry has to be worked out from each message. Each new
    message replaces earlier ones with the same code, cancellations included.
    """
    now = now or datetime.now(timezone.utc)
    newest: dict[str, tuple[datetime, str]] = {}
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        message = str(row.get("message") or "")
        issued = _utc(str(row.get("issue_datetime") or "").split(".")[0], "%Y-%m-%d %H:%M:%S")
        code = re.search(r"Message Code:\s*(\w+)", message)
        if not issued or not code or issued > now + timedelta(hours=1):
            continue
        # A new watch supersedes every earlier one, whatever its level.
        family = "WATA" if code.group(1).startswith("WATA") else code.group(1)
        if family not in newest or issued > newest[family][0]:
            newest[family] = (issued, message)

    best: dict[str, dict] = {}
    for family, (issued, message) in newest.items():
        if re.search(r"^\s*CANCEL", message, re.M):
            continue
        kind, level, until = None, 0, issued
        if family.startswith(("WARK", "ALTK")):
            k = re.search(r"K-index of (\d)", message)
            level = int(k.group(1)) - 4 if k else 0      # K5 = G1 ... K9 = G5
            kind = "warning" if family.startswith("WARK") else "alert"
            until = issued + timedelta(hours=3)          # one K period
            if kind == "warning":
                end = re.search(r"(?:Valid To|Now Valid Until):\s*(\d{4} \w{3} \d{1,2} \d{4})", message)
                until = (_utc(end.group(1), "%Y %b %d %H%M") if end else None) or until
        elif family == "WATA":
            kind, until = "watch", issued
            for month, day, grade in re.findall(r"(\w{3}) (\d{1,2}):\s+G(\d)", message):
                date = _utc(f"{issued.year} {month} {day}", "%Y %b %d")
                if date is None:
                    continue
                if date < issued - timedelta(days=180):  # December -> January
                    date = date.replace(year=issued.year + 1)
                if date + timedelta(days=1) > now:
                    level = max(level, int(grade))
                    until = max(until, date + timedelta(days=1))
        elif family == "ALTXMF":
            kind, level, until = "blackout", 2, issued + timedelta(hours=2)
        if kind and level >= 1 and until > now:
            if kind not in best or level > best[kind]["level"]:
                best[kind] = {"kind": kind, "level": level, "until": until}
    return [best[k] for k in ("blackout", "alert", "warning", "watch") if k in best]


_ALERT_TEXT = {
    "blackout": "HF radio blackout in progress (R{n} or stronger)",
    "alert": "Geomagnetic storm in progress (G{n})",
    "warning": "Geomagnetic storm warning (G{n})",
    "watch": "Geomagnetic storm watch (G{n})",
}


def alert_texts(alerts: list[dict]) -> list[str]:
    return [lang.tr(_ALERT_TEXT[a["kind"]], n=a["level"]) for a in alerts]


# -- derived values ----------------------------------------------------------

def field_state(kp: Optional[float]) -> str:
    """SWPC's wording for a K index."""
    if kp is None:
        return "--"
    if kp >= 5:
        return "Storm"
    if kp >= 4:
        return "Active"
    return "Unsettled" if kp >= 3 else "Quiet"


#: Lowest solar flux for (good, fair) on each band group; None = never.
_BANDS = (
    ("80-40 m", (None, 0), (0, 0)),
    ("30-20 m", (90, 0), (120, 80)),
    ("17-15 m", (120, 90), (None, 150)),
    ("12-10 m", (150, 110), (None, 200)),
)


def band_conditions(sfi: Optional[float], kp: Optional[float],
                    blackout: Optional[int]) -> list[dict]:
    """
    Rule-of-thumb HF conditions. SWPC publishes no per-band rating, so this is
    our estimate: higher solar flux opens the higher bands, geomagnetic
    activity degrades all of them, and a radio blackout degrades daylight
    paths. The page labels it as an estimate.
    """
    if sfi is None or kp is None:
        return []
    storm = 2 if kp >= 6 else 1 if kp >= 4 else 0
    flare = 2 if (blackout or 0) >= 3 else 1 if (blackout or 0) >= 1 else 0

    def rate(limits, penalty: int) -> str:
        good, fair = limits
        score = 2 if good is not None and sfi >= good else 1 if sfi >= fair else 0
        return (POOR, FAIR, GOOD)[max(0, score - penalty)]

    return [{"band": name, "day": rate(day, max(storm, flare)), "night": rate(night, storm)}
            for name, day, night in _BANDS]


# -- client --------------------------------------------------------------------

class SpaceWeatherClient:
    """Polls SWPC in the background; ``report()`` never blocks on the network."""

    def __init__(self, user_agent: str, *, southern: bool = False) -> None:
        self._feeds = dict(FEEDS)
        if southern:
            path, every, max_age = FEEDS["aurora"]
            self._feeds["aurora"] = (path.replace("/north/", "/south/"), every, max_age)
        self._session = requests.Session()
        self._session.headers.update({"User-Agent": user_agent})
        self._lock = threading.Lock()
        self._data: dict[str, tuple[float, Any]] = {}
        self._tried: dict[str, float] = {}
        self._failing: set[str] = set()
        self._alerts: list[dict] = []
        self._alerts_at = 0.0
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop, name="space-weather", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.poll_once()
            self._stop.wait(POLL_SEC)

    def poll_once(self) -> None:
        for name, (path, every, _max_age) in self._feeds.items():
            now = time.time()
            # Half a poll of slack, so a feed due "every 300 s" isn't skipped
            # for having been fetched 299 s ago.
            if self._stop.is_set() or now - self._tried.get(name, 0) < every - POLL_SEC / 2:
                continue
            self._tried[name] = now
            try:
                resp = self._session.get(BASE_URL + path, timeout=20)
                resp.raise_for_status()
                data = (resp.text if path.endswith(".txt")
                        else _picture(resp.content) if path.endswith(_PICTURES) else resp.json())
            except (requests.RequestException, ValueError, OSError,
                    Image.DecompressionBombError) as exc:
                self._tried[name] = 0       # try again on the next poll
                if name not in self._failing:
                    self._failing.add(name)
                    print(f"[space] {name} fetch failed: {exc.__class__.__name__}", flush=True)
                continue
            self._failing.discard(name)
            with self._lock:
                self._data[name] = (time.time(), data)

    def _get(self, name: str) -> Any:
        with self._lock:
            at, data = self._data.get(name, (0.0, None))
        return data if time.time() - at <= FEEDS[name][2] else None

    def pictures(self, *wanted: tuple[str, str]) -> dict:
        """Report for SpaceImagesLayer from (feed name, heading) pairs."""
        with self._lock:
            fetched = [self._data.get(name, (0.0, None))[0] for name, _ in wanted]
        images = [(heading, self._get(name)) for name, heading in wanted]
        return {"available": any(image is not None for _, image in images),
                "images": images, "updated_at": fetched}

    def alerts(self) -> list[dict]:
        # The ticker asks on every frame; re-reading the feed twice a minute
        # is enough to notice an expiry.
        now = time.time()
        if now - self._alerts_at >= 30:
            self._alerts_at, self._alerts = now, parse_alerts(self._get("alerts"))
        return self._alerts

    def report(self) -> dict:
        """Everything the page shows, or ``{"available": False}``."""
        def first(name: str) -> dict:
            rows = self._get(name)
            row = rows[0] if isinstance(rows, list) and rows else rows
            return row if isinstance(row, dict) else {}

        wwv = parse_wwv(self._get("wwv") or "")
        scales = parse_scales(self._get("scales"))
        history = parse_kp(self._get("kp"))[-16:]
        sfi = _num(first("flux").get("flux"))
        sfi = wwv["sfi"] if sfi is None else sfi
        kp = history[-1]["kp"] if history else wwv["k"]
        with self._lock:
            updated = max((at for at, _ in self._data.values()), default=0.0)
        report = {
            "sfi": sfi, "a": wwv["a"], "kp": kp, "history": history,
            "xray": xray_class(latest_xray(self._get("xray"))),
            "wind": _num(first("wind").get("proton_speed")),
            "bz": _num(first("mag").get("bz_gsm")),
            "field": field_state(kp),
            "scales": scales,
            "bands": band_conditions(sfi, kp, scales["R"]),
            "updated_at": updated,
        }
        report["available"] = bool(history) or any(
            report[k] is not None for k in ("sfi", "a", "kp", "wind", "bz")) or scales["R"] is not None
        return report
