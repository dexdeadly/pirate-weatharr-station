"""
PWS - Pirate Weather Station

Dispatcharr plugin that runs a local TV-style weather channel driven by the
Pirate Weather API and publishes it as a channel.

Settings are deliberately minimal. Everything the API can tell us, we ask the
API rather than the user: the timezone, city name and elevation all come back in
the same forecast call, so there are no fields for them.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlparse

from django.db import transaction
from django.utils import timezone

from apps.channels.models import Channel, ChannelGroup, ChannelStream, Logo, Stream
from apps.plugins.models import PluginConfig
from core.models import StreamProfile

try:
    # Package-relative, not `from pws...`: Dispatcharr loads plugin.py as a
    # submodule of a private namespace package rooted at this plugin's own
    # install directory (apps/plugins/loader.py's _dispatcharr_plugin_<key>
    # mechanism), which is reliable regardless of what that directory is
    # named. The separately-aliased top-level "pws" name is not - it only
    # gets registered when the install folder happens to be literally named
    # "pws", and even then points one level too high for this repo's layout
    # (plugin.py and pws/ are siblings, so "pws" the alias resolves to this
    # directory itself, not into the pws/ package inside it).
    from .pws.data.zipcodes import resolve_zip
except Exception:  # pragma: no cover - assets missing
    resolve_zip = None

try:
    from .pws.data.world_cities import nearest_city
except Exception:  # pragma: no cover - assets missing
    nearest_city = None

try:
    from .pws import status as station_status
except Exception:  # pragma: no cover - assets missing
    station_status = None

try:  # pragma: no cover - Unix only
    import fcntl
except Exception:  # pragma: no cover - Windows
    fcntl = None


def _native_lock():
    """A real OS lock even when gevent has monkey-patched ``threading``.

    The leader service runs on a native thread; a gevent lock shared with
    greenlets in the same process is not safe there.
    """
    try:
        import gevent.monkey
        if gevent.monkey.is_module_patched("threading"):
            return gevent.monkey.get_original("threading", "Lock")()
    except Exception:
        pass
    return threading.Lock()


_START_LOCK = _native_lock()

#: Longest any caller waits for the start lock before giving up. The lock is
#: always polled (never a blocking flock), so a waiting gevent worker keeps
#: serving requests instead of freezing every request it holds.
_START_LOCK_TIMEOUT_SEC = 60

#: Limit when Dispatcharr itself is waiting on us: it holds its own reload
#: lock while calling stop(), and leader services must end within 5 seconds.
_HOST_LOCK_TIMEOUT_SEC = 3


def _gevent_patched() -> bool:
    """True inside Dispatcharr's uWSGI workers (gevent, monkey-patched)."""
    try:
        import gevent.monkey
        return gevent.monkey.is_module_patched("threading")
    except Exception:
        return False


def _host_has_leader_election() -> bool:
    """Dispatcharr 0.34+ runs one persistent service per plugin cluster-wide."""
    try:
        import apps.plugins.service_runner  # noqa: F401
        return True
    except Exception:
        return False


#: How often a process waiting for the cross-process start lock retries.
_START_LOCK_POLL_SEC = 0.2

#: Seconds after the plugin loads before auto-start checks the stations: long
#: enough for Dispatcharr's DB and workers to be up after a container start.
_AUTOSTART_DELAY_SEC = 20

#: How often the auto-start owner re-checks that wanted stations are running.
_AUTOSTART_RECHECK_SEC = 60

#: One auto-start check per process (every uWSGI worker, daphne and Celery
#: loads the plugin; the start lock and PID/token checks make the extra ones
#: no-ops).
_AUTOSTART_SCHEDULED = False

_log = logging.getLogger("plugins.pws")

#: How many independent stations (each its own channel) the plugin offers.
_STATION_COUNT = 3

#: Station N listens on _BASE_PORT + (N - 1).
_BASE_PORT = 5960

#: Settings keys owned by the running process rather than the user.
_RUNTIME_FIELDS = (
    "pid",
    "running",
    "run_token",
    "pid_started_at",
    "last_started_at",
    "last_stopped_at",
    "stream_id",
    "channel_id",
    "resolved_channel_number",
    "location_label",
    "output_url",
    "encoding",
    "launch_spec",
)

#: Plugin-wide runtime keys (not per station).
#: ``desired_running`` records that the user wants PWS on: set by Start and
#: Restart, cleared by Stop, Reset and disabling/deleting the plugin. It is
#: what auto-start restores after a Dispatcharr restart or plugin reload.
_GLOBAL_RUNTIME_FIELDS = ("desired_running", "migrated_from")

#: Plugin keys earlier releases installed under. Up to v1.4.x the release zip's
#: top folder was ``pws``, so Dispatcharr keyed the install ``pws``; the plugin
#: registry lists PWS as ``pirate-weatharr-station`` and only lets an update
#: overwrite the install whose key matches that slug (``pirate_weatharr_station``),
#: so every registry update failed with "Plugin 'pws' already exists". Releases
#: now ship under the matching folder, and a new install adopts the old one's
#: settings and channels once (see Plugin._migrate_legacy_install).
_LEGACY_PLUGIN_KEYS = ("pws",)

#: Per-station runtime keys that describe a live process; never copied from a
#: legacy install (its processes are stopped during migration).
_PROCESS_RUNTIME_FIELDS = ("pid", "run_token", "pid_started_at", "running")

def _station_field_id(idx: int, field: str) -> str:
    """
    Settings key for a per-station field.

    Station 1 keeps the unsuffixed keys the single-station build used, so an
    existing install keeps its configuration when upgrading.
    """
    if field == "enabled":
        return f"station_{idx}_enabled"
    return field if idx == 1 else f"station_{idx}_{field}"


def _station_runtime_key(idx: int, field: str) -> str:
    """Settings key for per-station runtime state (pid, ids, and so on)."""
    return field if idx == 1 else f"station_{idx}_{field}"


_RESOLUTIONS = [
    {"value": "3840x2160", "label": "4K (3840x2160)"},
    {"value": "1920x1080", "label": "1080p (1920x1080)"},
    {"value": "1280x720", "label": "720p (1280x720)"},
    {"value": "854x480", "label": "480p (854x480)"},
]

_RADAR_SOURCES = [
    {"value": "noaa", "label": "NOAA / NWS (US only)"},
    {"value": "rainviewer", "label": "RainViewer (worldwide)"},
    {"value": "auto", "label": "Auto (NOAA, fall back to RainViewer)"},
    {"value": "off", "label": "Off (hide the radar page)"},
]

_CLOCK_FORMATS = [
    {"value": "auto", "label": "Auto (12-hour for Imperial, 24-hour otherwise)"},
    {"value": "12", "label": "12-hour (2:05 PM)"},
    {"value": "24", "label": "24-hour (14:05)"},
]

_LANGUAGES = [
    {"value": "en", "label": "English"},
    {"value": "es", "label": "Español"},
]

_UNITS = [
    {"value": "us", "label": "Imperial (°F, mph, mi)"},
    {"value": "ca", "label": "Metric (°C, km/h, km)"},
    {"value": "si", "label": "SI (°C, m/s, km)"},
    {"value": "uk", "label": "UK (°C, mph, mi)"},
]



_SHARED_FIELDS: list[dict[str, Any]] = [
    {
        "id": "setup_info",
        "label": "Setup",
        "type": "info",
        "description": (
            "Create a free API key at pirateweather.net, subscribe to the "
            "Forecast API, then enter the key and at least one ZIP code below. "
            "Activation of a new key can take up to 20 minutes. Each enabled "
            "station becomes its own channel."
        ),
    },
    {
        "id": "api_key",
        "label": "Pirate Weather API Key",
        "type": "string",
        "default": "",
        "help_text": "Required. Shared by every station and kept out of the command line.",
    },
    {
        "id": "units",
        "label": "Units",
        "type": "select",
        "default": "us",
        "options": _UNITS,
        "help_text": "Unit system used for all on-screen values.",
    },
    {
        "id": "clock_format",
        "label": "Clock Format",
        "type": "select",
        "default": "auto",
        "options": _CLOCK_FORMATS,
        "help_text": "12- or 24-hour times on screen: clock, sun times, tides, alerts, radar.",
    },
    {
        "id": "language",
        "label": "Language",
        "type": "select",
        "default": "en",
        "options": _LANGUAGES,
        "help_text": "Language for all on-screen text on the channel.",
    },
    {
        "id": "resolution",
        "label": "Resolution",
        "type": "select",
        "default": "1920x1080",
        "options": _RESOLUTIONS,
        "help_text": "Output resolution for every station.",
    },
    {
        "id": "video_kbps",
        "label": "Video Bitrate (kbps)",
        "type": "number",
        "default": 3500,
        "min": 500,
        "max": 20000,
        "step": 100,
        "help_text": "Target video bitrate per station.",
    },
    {
        "id": "data_interval_min",
        "label": "Data Refresh Interval (minutes)",
        "type": "number",
        "default": 10,
        "min": 5,
        "max": 60,
        "step": 5,
        "help_text": (
            "How often each station re-polls Pirate Weather for a forecast. "
            "Automatically multiplied by the number of enabled stations (2 "
            "stations = 2x this interval, 3 = 3x, ...) so the total monthly "
            "call count stays the same no matter how many stations run. The "
            "default of 10 minutes keeps even 3 stations comfortably under "
            "the free tier's 10,000 calls/month; the 5-minute floor is the "
            "lowest value that still holds true at 3 stations."
        ),
    },
    {
        "id": "radar_source",
        "label": "Radar Source",
        "type": "select",
        "default": "noaa",
        "options": _RADAR_SOURCES,
        "help_text": (
            "Pirate Weather serves no radar imagery, so radar comes from a "
            "separate provider. NOAA covers the US only; RainViewer is "
            "worldwide. The on-screen credit follows whichever is used."
        ),
    },
    {
        "id": "music_volume",
        "label": "Background Music Volume",
        "type": "number",
        "default": 50,
        "min": 0,
        "max": 100,
        "step": 5,
        "help_text": (
            "0 disables music. Example tracks are included in the plugin's "
            "assets/music/generic folder; add your own .mp3/.m4a/.aac/.flac/"
            ".ogg/.wav files there (or remove the examples). Every track in "
            "the folder plays in shuffled order, and the whole list repeats "
            "(reshuffled) when it finishes. Files added or removed are picked "
            "up on the next pass. The station's log records each track."
        ),
    },
    {
        "id": "weather_music",
        "label": "WeatherAware Music",
        "type": "boolean",
        "default": False,
        "help_text": (
            "Match the music to the current weather. Off plays the generic "
            "folder. On plays the assets/music folder for the conditions "
            "right now: clear, cloudy, rain, thunderstorm, snow, fog or wind, "
            "each with an example track to add to or replace. An empty folder "
            "falls back to generic. A shared channel follows its first station."
        ),
    },
    {
        "id": "alert_interrupt",
        "label": "Weather Alert Interruptions",
        "type": "select",
        "default": "all",
        "options": [
            {"value": "all", "label": "Every new alert"},
            {"value": "warnings", "label": "Warnings and emergencies only"},
            {"value": "off", "label": "Off"},
        ],
        "help_text": (
            "When a new weather alert is issued, stop the music, play an "
            "alert sound and show the alert full screen, then go back to the "
            "channel. Updates to an alert already shown don't interrupt "
            "again. The sound plays even with the music volume at 0."
        ),
    },
    {
        "id": "alert_seconds",
        "label": "Alert Page Seconds",
        "type": "number",
        "default": 30,
        "help_text": "How long each new alert stays full screen, 10 to 120 seconds.",
    },
    {
        "id": "space_weather",
        "label": "Space Weather / Ham Conditions Pages",
        "type": "boolean",
        "default": False,
        "help_text": (
            "Adds three pages for radio operators. Conditions: solar flux, A and K index, X-ray "
            "flux, solar wind, NOAA R/S/G scales and estimated HF band "
            "conditions. Maps: aurora forecast with the Sun in ultraviolet, then "
            "HF absorption with the space weather overview. Geomagnetic "
            "storm and radio blackout alerts join the "
            "ticker. Data from NOAA SWPC; uses no Pirate Weather calls."
        ),
    },
    {
        "id": "night_sky",
        "label": "Night Sky Pages (Astronomy)",
        "type": "boolean",
        "default": False,
        "help_text": (
            "Adds a stargazing page for each location: tonight's rating, dark "
            "hours, seeing, moon, visible planets, aurora chance and the next "
            "meteor shower. An animated satellite cloud map follows it. Uses no extra Pirate Weather calls."
        ),
    },
    {
        "id": "page_order",
        "label": "Pages and Order",
        "type": "string",
        "default": "current, hourly, daily, radar, regional, forecast_map, forecast_text, surf, almanac",
        "help_text": (
            "Pages to show, in order. Remove a name to hide that page; reorder "
            "names to reorder pages. Names: current, hourly, daily, radar, "
            "regional, forecast_map, forecast_text, surf, almanac. Radar needs "
            "a radar source and Surf a surf spot. Blank shows every page. "
            "space_weather and night_sky go last when switched on; add their "
            "names here to place them elsewhere."
        ),
    },
    {
        "id": "page_seconds",
        "label": "Seconds Per Page",
        "type": "number",
        "default": 14,
        "min": 6,
        "max": 120,
        "step": 1,
        "help_text": "How long each page stays on screen before the next one.",
    },
    {
        "id": "rss_urls",
        "label": "News Ticker Feeds",
        "type": "string",
        "default": "",
        "help_text": (
            "Optional RSS/Atom URLs, comma separated, shared by every station. "
            "Weather alerts always appear in the ticker regardless."
        ),
    },
    {
        "id": "auto_start",
        "label": "Auto-start Stations",
        "type": "boolean",
        "default": True,
        "help_text": (
            "Bring stations back automatically after Dispatcharr restarts or "
            "the plugin is updated, if they were running. Pressing Stop "
            "turns this off until the next Start."
        ),
    },
]


#: Channels stations can be put on. Stations on the same letter share one
#: Dispatcharr channel that takes turns between their locations.
_CHANNEL_LETTERS = ("A", "B", "C")


def _build_fields() -> list[dict[str, Any]]:
    """Shared settings, then one configuration block per station."""
    fields: list[dict[str, Any]] = [deepcopy(f) for f in _SHARED_FIELDS]
    fields.append({
        "id": "channels_info",
        "label": "Stations and Channels",
        "type": "info",
        "description": (
            "Each station is one location. Pick which channel it appears on: "
            "stations set to the same channel share it, showing each location "
            "in turn (all three on Channel A = one channel; Stations 1 and 2 on "
            "A with Station 3 on B = two channels). By default every station "
            "has its own channel. A shared channel uses the channel number of "
            "its lowest-numbered station."
        ),
    })
    for idx in range(1, _STATION_COUNT + 1):
        fields.append({
            "id": f"station_{idx}_info",
            "label": f"Station {idx}",
            "type": "info",
            "description": (
                "The primary location." if idx == 1
                else "Optional additional location - on its own channel or "
                     "sharing one (see Station Channel)."
            ),
        })
        fields.append({
            "id": _station_field_id(idx, "enabled"),
            "label": f"Enable Station {idx}",
            "type": "boolean",
            "default": idx == 1,
            "help_text": (
                "Each enabled station is one location. Refresh intervals are "
                "shared out between locations so the monthly API quota stays "
                "the same no matter how many you run."
            ),
        })
        fields.append({
            "id": _station_field_id(idx, "channel"),
            "label": f"Station {idx} Channel",
            "type": "select",
            "default": _CHANNEL_LETTERS[idx - 1],
            "options": [
                {"value": letter,
                 "label": f"Channel {letter}" + (" (its own channel)" if i == idx - 1 else "")}
                for i, letter in enumerate(_CHANNEL_LETTERS)
            ],
            "help_text": (
                "Stations on the same channel share it, taking turns. Leave on "
                f"Channel {_CHANNEL_LETTERS[idx - 1]} for a channel of its own."
            ),
        })
        fields.append({
            "id": _station_field_id(idx, "zip_code"),
            "label": f"Station {idx} ZIP Code",
            "type": "string",
            "default": "",
            "help_text": (
                "5-digit US ZIP used to locate the forecast. Leave blank and set "
                "Latitude/Longitude instead for locations outside the US."
            ),
        })
        fields.append({
            "id": _station_field_id(idx, "lat"),
            "label": f"Station {idx} Latitude",
            "type": "string",
            "default": "",
            "help_text": (
                "Decimal degrees (e.g. 51.5074). Used instead of ZIP Code for "
                "locations outside the US; ignored when a ZIP Code is set."
            ),
        })
        fields.append({
            "id": _station_field_id(idx, "lon"),
            "label": f"Station {idx} Longitude",
            "type": "string",
            "default": "",
            "help_text": "Decimal degrees, negative for west (e.g. -0.1278).",
        })
        fields.append({
            "id": _station_field_id(idx, "location_name"),
            "label": f"Station {idx} Location Name",
            "type": "string",
            "default": "",
            "help_text": (
                "Optional on-screen name. Resolved automatically from the ZIP "
                "or Latitude/Longitude if blank."
            ),
        })
        fields.append({
            "id": _station_field_id(idx, "surf_spot"),
            "label": f"Station {idx} Surf Spot Coordinates",
            "type": "string",
            "default": "",
            "help_text": (
                "Optional. Latitude, longitude of a surf break (e.g. "
                "33.6553, -118.0029), separate from the forecast location. "
                "Adds a Surf Report page with waves, swell, wind, water "
                "temperature and tides (tides: US coasts only). Leave blank "
                "to hide the page."
            ),
        })
        fields.append({
            "id": _station_field_id(idx, "surf_name"),
            "label": f"Station {idx} Surf Spot Name",
            "type": "string",
            "default": "",
            "help_text": "Optional on-screen name for the surf spot (e.g. Huntington Pier).",
        })
        fields.append({
            "id": _station_field_id(idx, "channel_number"),
            "label": f"Station {idx} Channel Number",
            "type": "number",
            "default": "",
            "help_text": (
                "Optional channel number. Auto-assigned when blank. On a shared "
                "channel, the lowest-numbered station's number is used."
            ),
        })
    return fields


class Plugin:
    name = "PWS - Pirate Weather Station"
    version = "1.8.2"
    description = (
        "TV-style weather channels powered by the Pirate Weather API. Runs up "
        "to three stations, each with its own location and Dispatcharr channel."
    )
    author = "dexdeadly"
    help_url = "https://github.com/dexdeadly/pirate-weatharr-station/issues"

    # -- settings ---------------------------------------------------------
    # Shared settings first, then one block per station. Station 1 uses the
    # unsuffixed keys so existing single-station installs upgrade cleanly.
    fields = _build_fields()

    actions = [
        {
            "id": "start",
            "label": "Start",
            "description": "Launch the PWS renderer and publish the channel.",
            "button_label": "Start",
            "button_color": "green",
        },
        {
            "id": "restart",
            "label": "Restart",
            "description": "Stop and relaunch every enabled station with the current settings.",
            "button_label": "Restart",
            "button_color": "blue",
        },
        {
            "id": "stop",
            "label": "Stop",
            "description": "Terminate the PWS renderer.",
            "button_label": "Stop",
            "button_color": "yellow",
            "confirm": {
                "required": True,
                "title": "Stop PWS?",
                "message": "This will terminate the running PWS feed.",
            },
        },
        {
            "id": "reset_defaults",
            "label": "Reset to Defaults",
            "description": "Stop the renderer and restore default settings.",
            "button_label": "Reset",
            "button_color": "red",
            "confirm": {
                "required": True,
                "title": "Reset PWS settings?",
                "message": (
                    "This stops the renderer and restores every setting to its "
                    "default, including the API key."
                ),
            },
        },
    ]

    # -- construction -----------------------------------------------------

    def __init__(self) -> None:
        self._base_dir = Path(__file__).resolve().parent
        self._plugin_key = self._base_dir.name.replace(" ", "_").lower()
        # Each station logs to its own file (pws_station1.log, ...); the
        # renderer rotates it by size while running (pws/logrotate.py).
        self._log_max_bytes = 5 * 1024 * 1024
        self._start_lock_path = self._base_dir / ".start.lock"

        # Station N listens on _BASE_PORT + (N - 1); distinct from other
        # weather plugins, which commonly sit at 5950+.
        self._station_count = _STATION_COUNT
        # Channel/stream artwork. Hosted on GitHub rather than served by
        # Dispatcharr's own plugin-logo route, so it stays correct regardless
        # of what key the plugin happens to be installed under (raw. not
        # blob. - blob:// is GitHub's HTML viewer page, not the image bytes).
        self._logo_url = (
            "https://raw.githubusercontent.com/dexdeadly/"
            "pirate-weatharr-station/main/logo.png"
        )

        self._channel_group_name = "Weather"
        self._channel_title = "PWS"
        self._stream_title = "PWS Feed"
        self._stream_profile_id: Optional[int] = None

        self._output_defaults = {"fps": 30, "width": 1920, "height": 1080,
                                 "video_kbps": 3500}
        self._field_defaults = {f["id"]: f.get("default") for f in self.fields}

        self._schedule_autostart()

    # -- entry point ------------------------------------------------------

    def run(self, action: str, params: Dict[str, Any],
            context: Dict[str, Any]) -> Dict[str, Any]:
        action = (action or "").lower()
        try:
            migrated = self._migrate_legacy_install()
        except TimeoutError:
            migrated = False
        if migrated:
            # Settings changed underneath the caller; act on the adopted ones.
            context = dict(context or {})
            context["settings"] = self._fresh_settings(context.get("settings") or {})
        context = self._context_with_params(context, params)

        if action in {"", "status"}:
            response = self._handle_status(context)
        elif action == "start":
            response = self._handle_start(context)
        elif action == "restart":
            response = self._handle_restart(context)
        elif action == "stop":
            response = self._handle_stop(context, user_stop=True)
        elif action == "reset_defaults":
            response = self._handle_reset_defaults(context)
        else:
            response = {"status": "error", "message": f"Unknown action '{action}'"}

        return self._finalize_response(response, context)

    def stop(self, context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Called by Dispatcharr when the plugin is disabled, deleted or reloaded.

        A reload (e.g. installing a new version) keeps ``desired_running`` so
        the fresh plugin instance auto-starts the stations again; disabling or
        deleting clears it.
        """
        reason = (context or {}).get("reason")
        if not context or "settings" not in context:
            try:
                cfg = PluginConfig.objects.get(key=self._plugin_key)
                settings = dict(cfg.settings or {})
            except PluginConfig.DoesNotExist:
                settings = {}
            context = {"settings": settings, "logger": None}
        return self._handle_stop(context, user_stop=reason != "reload",
                                 lock_timeout=_HOST_LOCK_TIMEOUT_SEC)

    # -- auto-start -------------------------------------------------------

    def _schedule_autostart(self) -> None:
        """Queue one delayed auto-start check for this process."""
        global _AUTOSTART_SCHEDULED
        if _AUTOSTART_SCHEDULED:
            return
        # Renderer processes import Django to watch for the plugin being
        # disabled; they must never launch stations themselves.
        if os.environ.get("PWS_RUN_TOKEN"):
            return
        # Dispatcharr 0.34+: on_leader_acquired() runs auto-start in exactly
        # one process. Never start our own thread there: in a uWSGI worker it
        # is a greenlet on the request loop, and doing lock and DB work in
        # every process at once is what froze Dispatcharr after a restart.
        if _host_has_leader_election() or _gevent_patched():
            return
        _AUTOSTART_SCHEDULED = True
        threading.Thread(target=self._autostart_after_delay,
                         name="pws-autostart", daemon=True).start()

    def on_leader_acquired(self, context: Dict[str, Any]) -> None:
        """Dispatcharr 0.34+: this process alone owns auto-start.

        Runs on a native thread supplied by Dispatcharr, so it never blocks a
        gevent worker. After the start-up delay it restores the stations, then
        keeps checking once a minute so a crashed station comes back too.
        """
        start_service = (context or {}).get("start_service")
        if not callable(start_service):
            return

        def service(stop_event: Any) -> None:
            _log.info("PWS: auto-start owner is this process (pid %s)", os.getpid())
            if stop_event.wait(_AUTOSTART_DELAY_SEC):
                return
            while not stop_event.is_set():
                # A busy lock is not worth waiting for: the next pass retries.
                self._autostart_pass(lock_timeout=_HOST_LOCK_TIMEOUT_SEC)
                if stop_event.wait(_AUTOSTART_RECHECK_SEC):
                    return

        start_service(service, name="autostart")

    def _autostart_after_delay(self) -> None:
        time.sleep(_AUTOSTART_DELAY_SEC)
        self._autostart_pass()

    def _autostart_pass(self, lock_timeout: float = _START_LOCK_TIMEOUT_SEC) -> None:
        try:
            self._migrate_legacy_install(lock_timeout)
        except Exception:
            _log.exception("PWS: migrating the previous install failed")
        try:
            self._autostart(lock_timeout)
        except Exception:
            _log.exception("PWS auto-start failed")
        finally:
            try:
                from django.db import close_old_connections
                close_old_connections()
            except Exception:
                pass

    def _autostart(self, lock_timeout: float = _START_LOCK_TIMEOUT_SEC) -> None:
        """Relaunch stations that should be running but aren't."""
        cfg = PluginConfig.objects.filter(key=self._plugin_key).first()
        if not cfg or not cfg.enabled:
            return
        settings = dict(cfg.settings or {})
        if not settings.get("desired_running"):
            return
        if not self._truthy(settings.get("auto_start", True)):
            return
        # Only the lead station of a shared channel has a process of its own.
        wanted = [group[0] for group in self._channel_groups(settings)]
        if not wanted or all(
            self._is_process_running(self._station_runtime(settings, idx, "pid"),
                                     self._station_runtime(settings, idx, "run_token"))
            for idx in wanted
        ):
            return
        _log.info("PWS auto-start: relaunching stations %s", wanted)
        result = self._handle_start({"settings": settings, "logger": _log},
                                    only_if_desired=True, lock_timeout=lock_timeout)
        _log.info("PWS auto-start: %s", result.get("message"))

    # -- one-time migration from the old 'pws' plugin key ------------------

    def _migrate_legacy_install(
            self, lock_timeout: float = _START_LOCK_TIMEOUT_SEC) -> bool:
        """
        Adopt a previous install's settings, channels and running state.

        Runs at most once per install (marked by ``migrated_from``), only when
        this install has no API key of its own yet, under the start lock so
        concurrent Dispatcharr processes can't both do it. Returns True if it
        changed this install's settings.
        """
        if self._plugin_key in _LEGACY_PLUGIN_KEYS:
            return False
        # Nearly every call has nothing to migrate; find that out without the
        # lock, so Status never waits for a start in progress.
        cfg = PluginConfig.objects.filter(key=self._plugin_key).first()
        if cfg is None or (cfg.settings or {}).get("migrated_from") or not any(
                PluginConfig.objects.filter(key=key).first()
                for key in _LEGACY_PLUGIN_KEYS):
            return False
        with self._start_guard(lock_timeout):
            cfg = PluginConfig.objects.filter(key=self._plugin_key).first()
            if cfg is None:
                return False
            mine = dict(cfg.settings or {})
            if mine.get("migrated_from"):
                return False
            for old_key in _LEGACY_PLUGIN_KEYS:
                old_cfg = PluginConfig.objects.filter(key=old_key).first()
                if old_cfg is None:
                    continue
                old = dict(old_cfg.settings or {})
                if not old or mine.get("api_key"):
                    # Nothing to adopt, or this install was set up by hand
                    # already: leave both alone, just don't ask again.
                    self._persist_settings({"migrated_from": f"{old_key} (skipped)"})
                    return False
                return self._adopt_legacy(old_cfg, old_key, old)
            return False

    def _adopt_legacy(self, old_cfg: Any, old_key: str, old: Dict[str, Any]) -> bool:
        was_running = False
        old_updates: Dict[str, Any] = {}
        old_clears: list[str] = []
        for idx in self._station_indices():
            pid = self._station_runtime(old, idx, "pid")
            token = self._station_runtime(old, idx, "run_token")
            if pid and self._is_process_running(pid, token):
                was_running = True
                try:
                    self._terminate_process(pid, _log, expected_token=token)
                except Exception:
                    _log.exception("PWS migration: could not stop old station %s", idx)
            for name in _PROCESS_RUNTIME_FIELDS:
                old_clears.append(_station_runtime_key(idx, name))
            old_updates[_station_runtime_key(idx, "running")] = False

        allowed = self._allowed_setting_keys()
        skip = {_station_runtime_key(idx, name)
                for idx in self._station_indices() for name in _PROCESS_RUNTIME_FIELDS}
        adopted = {k: v for k, v in old.items() if k in allowed and k not in skip}
        adopted["desired_running"] = bool(was_running or old.get("desired_running"))
        adopted["migrated_from"] = old_key
        self._persist_settings(adopted)

        # Retire the old install: stopped, disabled, and its record no longer
        # pointing at processes this install now owns. Its folder is left for
        # the user to delete from Dispatcharr's plugin list.
        try:
            stored = dict(old_cfg.settings or {})
            stored.update(old_updates)
            for key in old_clears:
                if key not in old_updates:
                    stored.pop(key, None)
            old_cfg.settings = stored
            old_cfg.enabled = False
            old_cfg.save(update_fields=["settings", "enabled", "updated_at"])
        except Exception:
            _log.exception("PWS migration: could not disable the old '%s' install", old_key)

        _log.info("PWS: adopted settings and channels from the previous '%s' install "
                  "(stations were %s); the old entry is disabled and can be deleted.",
                  old_key, "running" if was_running else "stopped")
        return True

    @staticmethod
    def _truthy(raw: Any) -> bool:
        if isinstance(raw, str):
            return raw.strip().lower() in ("1", "true", "yes", "on")
        return bool(raw)

    # -- actions ----------------------------------------------------------

    def _handle_start(self, context: Dict[str, Any], *,
                      only_if_desired: bool = False,
                      lock_timeout: float = _START_LOCK_TIMEOUT_SEC) -> Dict[str, Any]:
        # Hold the cross-process start lock for the whole decision. Several
        # processes can ask for a start at once; re-reading settings under
        # the lock means a later process sees the PIDs an earlier one just
        # launched instead of a stale snapshot, so stations never start twice.
        try:
            with self._start_guard(lock_timeout):
                if only_if_desired and not self._fresh_settings(
                        context.get("settings") or {}).get("desired_running"):
                    # The user pressed Stop while auto-start waited its turn.
                    return {"status": "stopped", "message": "stop requested; not starting"}
                return self._handle_start_locked(context)
        except TimeoutError as exc:
            return {"status": "error", "message": f"{exc}. Try again in a minute."}

    def _fresh_settings(self, fallback: Dict[str, Any]) -> Dict[str, Any]:
        try:
            cfg = PluginConfig.objects.get(key=self._plugin_key)
            return dict(cfg.settings or {})
        except Exception:
            return dict(fallback or {})

    def _handle_start_locked(self, context: Dict[str, Any]) -> Dict[str, Any]:
        logger = context.get("logger")
        settings = self._fresh_settings(context.get("settings") or {})

        api_key = (settings.get("api_key") or "").strip()
        if not api_key:
            return {
                "status": "error",
                "message": "A Pirate Weather API key is required. Get one free at "
                           "pirateweather.net and subscribe to the Forecast API.",
                "settings": settings,
            }

        groups = self._channel_groups(settings)
        wanted = [group[0] for group in groups]
        if not wanted:
            enabled = [i for i in self._station_indices()
                       if self._station_enabled(settings, i)]
            msg = ("Enter a valid 5-digit ZIP code, or a Latitude/Longitude, for "
                   "at least one station."
                   if enabled else
                   "Enable at least one station and give it a ZIP code or "
                   "Latitude/Longitude.")
            return {"status": "error", "message": msg, "settings": settings}

        desired = self._resolve_output_settings(settings)
        # Quota scales with locations, not channels: a shared channel still
        # polls the forecast once per location.
        locations = sum(len(group) for group in groups)
        data_interval, regional_interval = self._refresh_intervals(settings, locations)

        updates: Dict[str, Any] = {}
        clears: list[str] = []
        started: list[str] = []
        errors: list[str] = []
        notes: list[str] = []
        lead_of = {idx: group[0] for group in groups for idx in group}

        # Stop any channel that is running but no longer led by this station
        # (disabled, or merged into another station's channel).
        for idx in self._station_indices():
            if idx in wanted:
                continue
            pid = self._station_runtime(settings, idx, "pid")
            token = self._station_runtime(settings, idx, "run_token")
            if pid and self._is_process_running(pid, token):
                self._terminate_process(pid, logger, expected_token=token)
                if logger:
                    logger.info("PWS station %s stopped (no longer its own channel)", idx)
                old_number = self._station_runtime(settings, idx, "resolved_channel_number")
                if idx in lead_of and old_number:
                    notes.append(
                        f"Station {idx} now shares Channel "
                        f"{self._station_channel(settings, idx)} with Station "
                        f"{lead_of[idx]}; its old channel {old_number} is no longer "
                        f"used and can be deleted from Channels")
            if pid:
                clears.extend([_station_runtime_key(idx, "pid"),
                               _station_runtime_key(idx, "run_token")])
            updates[_station_runtime_key(idx, "running")] = False

        for group in groups:
            idx = group[0]
            result = self._start_station(
                idx, settings, api_key, desired,
                data_interval, regional_interval, logger, members=group,
            )
            if result.get("error"):
                errors.append(f"Station {idx}: {result['error']}")
                continue
            if result.get("updates"):
                updates.update(result["updates"])
            if result.get("clears"):
                clears.extend(result["clears"])
            if result.get("label"):
                started.append(result["label"])

        if started:
            updates["desired_running"] = True
        persisted = self._persist_settings(updates, clear=clears)

        if not started:
            return {
                "status": "error",
                "message": "; ".join(errors) or "No stations could be started.",
                "settings": persisted,
            }

        message = f"PWS started {len(started)} channel(s): " + "; ".join(started)
        if locations > 1:
            message += (f". Forecast refresh is every {data_interval // 60} min per "
                        f"location to stay inside the API quota.")
        if notes:
            message += ". " + ". ".join(notes)
        if errors:
            message += " Problems: " + "; ".join(errors)
        return {"status": "running", "message": message, "settings": persisted}

    def _start_station(self, idx: int, settings: Dict[str, Any], api_key: str,
                       desired: Dict[str, Any], data_interval: int,
                       regional_interval: int, logger: Any,
                       members: Optional[list[int]] = None) -> Dict[str, Any]:
        """
        Start one channel, led by station ``idx`` and showing every station
        in ``members`` in turn. Returns updates/clears, or an error string.
        """
        updates: Dict[str, Any] = {}
        clears: list[str] = []
        rk = lambda name: _station_runtime_key(idx, name)
        members = members or [idx]
        locations = [self._station_location(settings, m) for m in members]

        zip_code = self._station_zip(settings, idx)
        coords = None if zip_code else self._station_coords(settings, idx)
        fallback_label = zip_code or (
            f"{coords[0]:.3f},{coords[1]:.3f}" if coords else f"Station {idx}"
        )
        stream_url = self._station_stream_url(idx)
        port = self._station_port(idx)

        # The surf spot is per station; carry it in this station's copy of the
        # launch spec so editing it restarts a running renderer like an
        # encoding change does.
        desired = {**desired, "surf": self._station_surf(settings, idx)}
        spec = self._launch_spec(idx, settings, api_key, desired,
                                 data_interval, regional_interval, locations)

        pid = self._station_runtime(settings, idx, "pid")
        run_token = self._station_runtime(settings, idx, "run_token")

        if pid and self._is_process_running(pid, run_token):
            stored_spec = self._station_runtime(settings, idx, "launch_spec")
            if stored_spec is not None:
                # Anything that reaches the renderer's command line or
                # environment: location, units, radar, music, feeds, refresh
                # cadence, output, surf spot, API key.
                changed = stored_spec != spec
            else:
                # Station launched by an older version: fall back to the
                # encoding comparison it recorded.
                current = self._station_runtime(settings, idx, "encoding") or {}
                changed = any(current.get(k) != desired.get(k)
                              for k in ("fps", "width", "height", "video_kbps", "surf"))
            if not changed:
                updates[rk("output_url")] = stream_url
                updates[rk("running")] = True
                # Record the spec for stations launched before it existed, so
                # the next settings change is detected.
                updates[rk("launch_spec")] = spec
                label = (self._station_runtime(settings, idx, "location_label")
                         or fallback_label)
                return {"updates": updates, "clears": clears,
                        "label": f"{label} (already running)"}
            if logger:
                logger.info("Station %s settings changed; restarting", idx)
            self._terminate_process(pid, logger, expected_token=run_token)
            clears.extend([rk("pid"), rk("run_token")])
            pid = None

        if pid and not self._is_process_running(pid, run_token):
            clears.extend([rk("pid"), rk("run_token")])

        if not self._wait_for_port(port):
            return {"error": f"port {port} is already in use"}

        # A shared channel is named after all of its locations.
        location_label = " · ".join(loc["name"] for loc in locations)

        try:
            stream, channel = self._ensure_stream_and_channel(
                settings, idx, location_label, stream_url, fallback_label
            )
        except Exception as exc:
            if logger:
                logger.exception("Station %s: channel setup failed", idx)
            return {"error": f"channel setup failed ({exc})"}

        token = uuid.uuid4().hex
        try:
            pid = self._launch_process(
                idx, api_key, zip_code, coords, location_label, desired, settings,
                token, stream_url, data_interval, regional_interval, logger,
                locations=locations,
            )
        except Exception as exc:
            if logger:
                logger.exception("Station %s: launch failed", idx)
            return {"error": f"launch failed ({exc})"}

        updates.update({
            rk("pid"): pid,
            rk("run_token"): token,
            rk("pid_started_at"): time.time(),
            rk("running"): True,
            rk("last_started_at"): timezone.now().isoformat(),
            rk("stream_id"): stream.id,
            rk("channel_id"): channel.id,
            rk("resolved_channel_number"): channel.channel_number,
            rk("location_label"): location_label,
            rk("output_url"): stream_url,
            rk("encoding"): desired,
            rk("launch_spec"): spec,
        })
        label = location_label or fallback_label
        return {"updates": updates, "clears": clears,
                "label": f"{label} on ch {channel.channel_number}"}

    def _handle_stop(self, context: Dict[str, Any], *,
                     user_stop: bool = False,
                     lock_timeout: float = _START_LOCK_TIMEOUT_SEC) -> Dict[str, Any]:
        if user_stop:
            # An explicit Stop (or disabling the plugin) means "stay off":
            # auto-start must not bring the stations back. Saved before
            # anything is terminated, so a check running meanwhile sees it.
            try:
                self._persist_settings({"desired_running": False})
            except Exception:
                # Never let a failed save (e.g. the plugin's record is already
                # deleted) keep the renderers from being stopped below.
                _log.exception("PWS: could not record the stop request")
        try:
            # Same lock as starting: otherwise auto-start could relaunch a
            # station between its termination here and its PID being cleared,
            # leaving a renderer nobody tracks.
            with self._start_guard(lock_timeout):
                return self._handle_stop_locked(context, user_stop=user_stop)
        except TimeoutError as exc:
            return {"status": "error", "message": f"{exc}. Try again in a minute.",
                    "settings": self._fresh_settings(context.get("settings") or {})}

    def _handle_stop_locked(self, context: Dict[str, Any], *,
                            user_stop: bool) -> Dict[str, Any]:
        logger = context.get("logger")
        # Re-read under the lock: a start that just finished may have recorded
        # PIDs the caller's snapshot doesn't have.
        settings = self._fresh_settings(context.get("settings") or {})

        updates: Dict[str, Any] = {}
        if user_stop:
            updates["desired_running"] = False
        clears: list[str] = []
        stopped = 0

        for idx in self._station_indices():
            rk = lambda name: _station_runtime_key(idx, name)
            pid = self._station_runtime(settings, idx, "pid")
            token = self._station_runtime(settings, idx, "run_token")
            if pid and self._terminate_process(pid, logger, expected_token=token):
                stopped += 1
                updates[rk("last_stopped_at")] = timezone.now().isoformat()
            if pid:
                clears.append(rk("pid"))
            if token:
                clears.append(rk("run_token"))
            updates[rk("running")] = False

        persisted = self._persist_settings(updates, clear=clears)
        return {
            "status": "stopped",
            "message": (f"PWS stopped {stopped} station(s)." if stopped
                        else "PWS is not running."),
            "settings": persisted,
        }

    def _handle_status(self, context: Dict[str, Any]) -> Dict[str, Any]:
        settings = dict(context.get("settings") or {})
        running, settings = self._refresh_running_state(settings)
        if not running:
            return {"status": "stopped", "message": "PWS is stopped.",
                    "settings": settings}

        parts = []
        for idx in self._station_indices():
            if not self._is_process_running(
                self._station_runtime(settings, idx, "pid"),
                self._station_runtime(settings, idx, "run_token"),
            ):
                continue
            zip_code = self._station_zip(settings, idx)
            coords = None if zip_code else self._station_coords(settings, idx)
            fallback = zip_code or (
                f"{coords[0]:.3f},{coords[1]:.3f}" if coords else f"station {idx}"
            )
            label = (self._station_runtime(settings, idx, "location_label")
                     or fallback)
            number = self._station_runtime(settings, idx, "resolved_channel_number")
            part = f"{label} (ch {number})" if number else str(label)
            health = self._station_health(idx)
            parts.append(f"{part}: {health}" if health else part)
        return {
            "status": "running",
            "message": "PWS is running. " + "; ".join(parts),
            "settings": settings,
        }

    def _station_health(self, idx: int) -> str:
        """
        One line from the station's status file (written by its renderer each
        refresh): forecast age or the current error, plus API quota.
        """
        if station_status is None:
            return ""
        info = station_status.read(station_status.status_path(self._base_dir, idx))
        if not info:
            return "starting up"
        entries = info.get("locations")
        if isinstance(entries, list) and entries:
            # A shared channel: one line per location, quota once at the end.
            parts = [f"{e.get('location')}: {self._health_line(e, quota=False)}"
                     for e in entries]
            quota = self._health_line(entries[0], quota=True, only_quota=True)
            return " | ".join(parts) + (f" ({quota})" if quota else "")
        return self._health_line(info, quota=True)

    def _health_line(self, info: Dict[str, Any], *, quota: bool,
                     only_quota: bool = False) -> str:
        bits = []
        if only_quota:
            remaining, limit = info.get("quota_remaining"), info.get("quota_limit")
            if remaining is None:
                return ""
            return (f"{remaining:,}/{limit:,} API calls left this month" if limit
                    else f"{remaining:,} API calls left this month")
        updated = info.get("updated_at")
        if updated:
            age = max(0, int(time.time() - float(updated)))
            bits.append("forecast updated " + (
                "just now" if age < 90 else
                f"{age // 60} min ago" if age < 5400 else
                f"{age // 3600} h ago"))
        error = info.get("error")
        if error:
            bits.append(f"problem: {error}")
        elif not updated:
            bits.append("waiting for first forecast")
        remaining, limit = info.get("quota_remaining"), info.get("quota_limit")
        if quota and remaining is not None:
            bits.append(f"{remaining:,}/{limit:,} API calls left this month" if limit
                        else f"{remaining:,} API calls left this month")
        return ", ".join(bits)

    def _handle_restart(self, context: Dict[str, Any]) -> Dict[str, Any]:
        """Stop every station, then start the enabled ones with current settings."""
        stopped = self._handle_stop(context)
        start_context = dict(context)
        start_context["settings"] = dict(stopped.get("settings") or {})
        result = self._handle_start(start_context)
        if result.get("status") == "running":
            result["message"] = "Restarted. " + str(result.get("message") or "")
        return result

    def _handle_reset_defaults(self, context: Dict[str, Any]) -> Dict[str, Any]:
        logger = context.get("logger")
        settings = dict(context.get("settings") or {})
        running, settings = self._refresh_running_state(settings)
        if running:
            stop_context = dict(context)
            stop_context["settings"] = settings
            settings = dict(self._handle_stop(stop_context, user_stop=True)
                            .get("settings") or {})

        defaults = {f["id"]: f.get("default") for f in self.fields}
        clears = []
        for idx in self._station_indices():
            for name in _RUNTIME_FIELDS:
                key = _station_runtime_key(idx, name)
                if key not in defaults:
                    clears.append(key)
            defaults[_station_runtime_key(idx, "running")] = False
        defaults["desired_running"] = False
        persisted = self._persist_settings(defaults, clear=clears)
        if logger:
            logger.info("PWS settings reset to defaults.")
        return {
            "status": "stopped",
            "message": "PWS settings restored to defaults.",
            "settings": persisted,
        }

    # -- response shaping -------------------------------------------------

    def _finalize_response(self, response: Dict[str, Any],
                           context: Dict[str, Any]) -> Dict[str, Any]:
        response = dict(response or {})
        response_settings = response.get("settings")
        base = dict(response_settings) if isinstance(response_settings, dict) \
            else dict(context.get("settings") or {})
        running, latest = self._refresh_running_state(base)

        response["actions"] = [
            {
                "id": a.get("id"),
                "label": a.get("label"),
                "description": a.get("description"),
                **({"confirm": a["confirm"]} if a.get("confirm") else {}),
            }
            for a in self.actions
        ]
        response["settings"] = latest
        if response.get("status") not in {"running", "stopped", "error"}:
            response["status"] = "running" if running else "stopped"
        return response

    def _refresh_running_state(
        self, settings: Dict[str, Any]
    ) -> tuple[bool, Dict[str, Any]]:
        """True if any station is alive; prunes stale PIDs for all of them."""
        current = dict(settings or {})
        updates: Dict[str, Any] = {}
        clears: list[str] = []
        any_running = False

        for idx in self._station_indices():
            rk = lambda name: _station_runtime_key(idx, name)
            pid = current.get(rk("pid"))
            token = current.get(rk("run_token"))
            alive = self._is_process_running(pid, token)
            if alive:
                any_running = True
                if not current.get(rk("running")):
                    updates[rk("running")] = True
                expected = self._station_stream_url(idx)
                if current.get(rk("output_url")) != expected:
                    updates[rk("output_url")] = expected
            else:
                if current.get(rk("running")):
                    updates[rk("running")] = False
                if pid:
                    clears.append(rk("pid"))
                if token:
                    clears.append(rk("run_token"))

        if updates or clears:
            current = self._persist_settings(updates, clear=clears)
        return any_running, current

    # -- settings plumbing ------------------------------------------------

    def _context_with_params(self, context: Dict[str, Any],
                             params: Dict[str, Any]) -> Dict[str, Any]:
        base = dict(context or {})
        stored = dict(base.get("settings") or {})
        updates: Dict[str, Any] = {}
        if params:
            for field in self.fields:
                fid = field["id"]
                if fid in params:
                    stored[fid] = params[fid]
                    updates[fid] = params[fid]
        if updates:
            stored = dict(self._persist_settings(updates))
        base["settings"] = stored
        return base

    # -- station helpers ---------------------------------------------------

    def _station_indices(self) -> list[int]:
        return list(range(1, self._station_count + 1))

    def _station_port(self, idx: int) -> int:
        return _BASE_PORT + (idx - 1)

    def _station_stream_url(self, idx: int) -> str:
        suffix = "" if idx == 1 else f"_{idx}"
        return f"http://127.0.0.1:{self._station_port(idx)}/pws{suffix}.ts"

    def _station_setting(self, settings: Dict[str, Any], idx: int,
                         field: str) -> Any:
        key = _station_field_id(idx, field)
        if key in settings:
            return settings.get(key)
        return self._field_defaults.get(key)

    def _station_enabled(self, settings: Dict[str, Any], idx: int) -> bool:
        return self._truthy(self._station_setting(settings, idx, "enabled"))

    def _launch_spec(self, idx: int, settings: Dict[str, Any], api_key: str,
                     desired: Dict[str, Any], data_interval: int,
                     regional_interval: int,
                     locations: Optional[list[Dict[str, Any]]] = None) -> Dict[str, Any]:
        """
        Everything a station's renderer is launched with, for change detection.

        Compared against the spec recorded at launch, so editing any setting
        and pressing Start relaunches that station instead of reporting
        "already running" with the old configuration. The API key is stored
        only as a short hash.
        """
        return {
            # Every location on the channel (names, places, surf spots), so
            # regrouping stations or editing any of them relaunches it.
            "locations": locations or [self._station_location(settings, idx)],
            "units": settings.get("units") or "us",
            "lang": settings.get("language") or "en",
            "clock": self._clock_format(settings),
            "pages": self._page_order(settings),
            "page_seconds": self._page_seconds(settings),
            "radar_source": settings.get("radar_source") or "noaa",
            "music_volume": round(self._music_volume(settings), 2),
            "weather_music": self._truthy(settings.get("weather_music")),
            "alert_interrupt": self._alert_interrupt(settings),
            "alert_seconds": self._alert_seconds(settings),
            "data_interval": int(data_interval),
            "regional_interval": int(regional_interval),
            "rss": self._sanitize_rss_urls(settings.get("rss_urls") or ""),
            "encoding": {k: desired.get(k) for k in ("fps", "width", "height", "video_kbps")},
            "surf": desired.get("surf"),
            "key": hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:12],
        }

    def _station_zip(self, settings: Dict[str, Any], idx: int) -> str:
        return str(self._station_setting(settings, idx, "zip_code") or "").strip()

    def _station_coords(self, settings: Dict[str, Any],
                        idx: int) -> Optional[tuple[float, float]]:
        """Explicit lat/lon for stations outside the US ZIP database."""
        lat_raw = self._station_setting(settings, idx, "lat")
        lon_raw = self._station_setting(settings, idx, "lon")
        if str(lat_raw or "").strip() == "" or str(lon_raw or "").strip() == "":
            return None
        try:
            lat = float(lat_raw)
            lon = float(lon_raw)
        except (TypeError, ValueError):
            return None
        if not (-90.0 <= lat <= 90.0) or not (-180.0 <= lon <= 180.0):
            return None
        return lat, lon

    @staticmethod
    def _parse_surf_spot(raw: Any) -> Optional[tuple[float, float]]:
        """``"lat, lon"`` (comma and/or whitespace separated) -> floats, or None."""
        parts = str(raw or "").replace(",", " ").split()
        if len(parts) != 2:
            return None
        try:
            lat, lon = float(parts[0]), float(parts[1])
        except ValueError:
            return None
        if not (-90.0 <= lat <= 90.0) or not (-180.0 <= lon <= 180.0):
            return None
        return lat, lon

    def _station_surf(self, settings: Dict[str, Any], idx: int) -> Optional[Dict[str, Any]]:
        """The station's surf spot, or None when unset or unparseable."""
        coords = self._parse_surf_spot(self._station_setting(settings, idx, "surf_spot"))
        if coords is None:
            return None
        name = str(self._station_setting(settings, idx, "surf_name") or "").strip()
        return {"lat": round(coords[0], 6), "lon": round(coords[1], 6), "name": name}

    def _configured_stations(self, settings: Dict[str, Any]) -> list[int]:
        """Enabled stations that also have a usable ZIP or lat/lon."""
        out = []
        for idx in self._station_indices():
            if not self._station_enabled(settings, idx):
                continue
            zip_code = self._station_zip(settings, idx)
            has_zip = zip_code.isdigit() and len(zip_code) == 5
            if has_zip or self._station_coords(settings, idx):
                out.append(idx)
        return out

    def _station_channel(self, settings: Dict[str, Any], idx: int) -> str:
        raw = str(self._station_setting(settings, idx, "channel") or "").strip().upper()
        return raw if raw in _CHANNEL_LETTERS else _CHANNEL_LETTERS[idx - 1]

    def _channel_groups(self, settings: Dict[str, Any]) -> list[list[int]]:
        """
        Configured stations grouped by channel letter, e.g. [[1, 2], [3]].
        Each group becomes one Dispatcharr channel and one renderer; its first
        (lowest-numbered) station leads: its channel number, port, log and
        runtime state are the channel's.
        """
        groups: Dict[str, list[int]] = {}
        for idx in self._configured_stations(settings):
            groups.setdefault(self._station_channel(settings, idx), []).append(idx)
        return sorted(groups.values(), key=lambda g: g[0])

    def _station_label(self, settings: Dict[str, Any], idx: int) -> str:
        zip_code = self._station_zip(settings, idx)
        coords = None if zip_code else self._station_coords(settings, idx)
        return (
            str(self._station_setting(settings, idx, "location_name") or "").strip()
            or (self._resolve_location(zip_code) if zip_code else "")
            or (self._resolve_coords_location(coords) if coords else "")
            or zip_code
            or (f"{coords[0]:.3f},{coords[1]:.3f}" if coords else f"Station {idx}")
        )

    def _station_location(self, settings: Dict[str, Any], idx: int) -> Dict[str, Any]:
        """One entry of the renderer's --locations-json."""
        zip_code = self._station_zip(settings, idx)
        coords = None if zip_code else self._station_coords(settings, idx)
        surf = self._station_surf(settings, idx) or {}
        return {
            "name": self._station_label(settings, idx),
            "zip": zip_code or None,
            "lat": coords[0] if coords else None,
            "lon": coords[1] if coords else None,
            "surf_lat": surf.get("lat"),
            "surf_lon": surf.get("lon"),
            "surf_name": surf.get("name") or "",
        }

    def _station_runtime(self, settings: Dict[str, Any], idx: int,
                         field: str) -> Any:
        return settings.get(_station_runtime_key(idx, field))

    def _data_interval_minutes(self, settings: Dict[str, Any]) -> int:
        """User-configured per-station baseline for _refresh_intervals, clamped
        to the field's own [5, 60] bounds so a bad/missing value can't defeat
        the 3-station free-tier guarantee those bounds exist to protect."""
        try:
            value = settings.get("data_interval_min")
            minutes = 10 if value in (None, "") else int(float(value))
        except (TypeError, ValueError):
            minutes = 10
        return max(5, min(60, minutes))

    def _refresh_intervals(self, settings: Dict[str, Any],
                           station_count: int) -> tuple[int, int]:
        """
        Per-station refresh intervals, scaled by how many stations are running.

        Every station polls Pirate Weather independently, so running three at
        the single-station cadence would triple the monthly call count and blow
        straight through the free tier. Spreading the intervals by station
        count holds the *total* flat regardless of how many stations are
        enabled; "Data Refresh Interval" sets that per-station baseline for
        one station, and regional (map) refreshes stay at 9x it, matching the
        original 10min/90min ratio.
        """
        n = max(1, int(station_count))
        base_sec = self._data_interval_minutes(settings) * 60
        return base_sec * n, base_sec * 9 * n

    def _allowed_setting_keys(self) -> set[str]:
        keys = {f["id"] for f in self.fields} | set(_GLOBAL_RUNTIME_FIELDS)
        for idx in self._station_indices():
            for name in _RUNTIME_FIELDS:
                keys.add(_station_runtime_key(idx, name))
        return keys

    def _persist_settings(self, updates: Dict[str, Any],
                          clear: Optional[list[str]] = None) -> Dict[str, Any]:
        clear = clear or []
        allowed = self._allowed_setting_keys()
        with transaction.atomic():
            cfg = PluginConfig.objects.select_for_update().get(key=self._plugin_key)
            stored = dict(cfg.settings or {})
            stored.update(updates)
            for key in clear:
                # A key that is both cleared and updated was replaced: a
                # restart clears the old pid/run_token and records the new
                # ones in the same call. Popping it here used to erase the new
                # PID, orphaning the renderer so the next Start launched a
                # duplicate or failed on "port in use".
                if key not in updates:
                    stored.pop(key, None)
            stored = {k: v for k, v in stored.items() if k in allowed}
            cfg.settings = stored
            cfg.save(update_fields=["settings", "updated_at"])
            return stored

    # -- helpers ----------------------------------------------------------

    @contextmanager
    def _start_guard(self, timeout: float = _START_LOCK_TIMEOUT_SEC):
        """Serialise starts across threads and Dispatcharr processes.

        Both locks are polled with short sleeps rather than taken with a
        blocking call: under gevent, time.sleep() yields to the hub, while a
        blocking flock() would stall the whole uWSGI worker.
        """
        deadline = time.monotonic() + timeout
        while not _START_LOCK.acquire(blocking=False):
            if time.monotonic() >= deadline:
                raise TimeoutError("PWS: another start/stop is still in progress")
            time.sleep(_START_LOCK_POLL_SEC)
        lock_file = None
        try:
            if fcntl:
                lock_file = open(self._start_lock_path, "a+b")
                while True:
                    try:
                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(
                                "PWS: another Dispatcharr process is still starting "
                                "or stopping the stations")
                        time.sleep(_START_LOCK_POLL_SEC)
            yield
        finally:
            if lock_file is not None:
                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
                lock_file.close()
            _START_LOCK.release()

    def _wait_for_port(self, port: int, timeout: float = 5.0) -> bool:
        """
        True once ``port`` is free. A station that was just stopped for a
        restart can hold its port for a moment while ffmpeg exits.
        """
        deadline = time.time() + timeout
        while True:
            if self._is_port_available(port):
                return True
            if time.time() >= deadline:
                return False
            time.sleep(0.25)

    def _is_port_available(self, port: int, host: str = "127.0.0.1") -> bool:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind((host, int(port)))
            return True
        except OSError:
            return False
        finally:
            try:
                sock.close()
            except Exception:
                pass

    def _resolve_location(self, zip_code: str) -> Optional[str]:
        if resolve_zip is None:
            return None
        try:
            data = resolve_zip(zip_code)
        except Exception:
            return None
        if not data:
            return None
        city = (data.get("city") or "").strip()
        state = (data.get("state") or "").strip()
        if city and state:
            return f"{city}, {state}"
        return city or state or None

    def _resolve_coords_location(self, coords: tuple[float, float]) -> Optional[str]:
        if nearest_city is None:
            return None
        try:
            match = nearest_city(coords[0], coords[1])
        except Exception:
            return None
        return (match or {}).get("label") or None

    def _resolve_output_settings(self, settings: Dict[str, Any]) -> Dict[str, Any]:
        width = self._output_defaults["width"]
        height = self._output_defaults["height"]
        raw = (settings.get("resolution") or "").strip().lower()
        if raw:
            try:
                parts = raw.split("x", 1)
                if len(parts) == 2:
                    w, h = int(parts[0]), int(parts[1])
                    if w > 0 and h > 0:
                        width, height = w, h
            except (TypeError, ValueError):
                pass

        video_kbps = self._output_defaults["video_kbps"]
        try:
            value = settings.get("video_kbps")
            if value not in (None, ""):
                video_kbps = max(500, min(20000, int(value)))
        except (TypeError, ValueError):
            pass

        return {
            "fps": self._output_defaults["fps"],
            "width": width,
            "height": height,
            "video_kbps": video_kbps,
        }

    @staticmethod
    def _page_order(settings: Dict[str, Any]) -> str:
        """
        Normalised page list for --pages (unknown names dropped). The optional
        pages follow their own switches: off hides them even if listed here,
        on adds them at the end unless listed.
        """
        known = ("current", "hourly", "daily", "radar", "regional",
                 "forecast_map", "forecast_text", "surf", "almanac")
        optional = [name for name in ("space_weather", "night_sky")
                    if Plugin._truthy(settings.get(name))]
        seen: list[str] = []
        for token in str(settings.get("page_order") or "").replace(",", " ").split():
            name = token.strip().lower().replace("-", "_")
            if name in (*known, *optional) and name not in seen:
                seen.append(name)
        order = seen if set(seen) & set(known) else [*known, *seen]
        order += [name for name in optional if name not in order]
        return ",".join(order)

    @staticmethod
    def _page_seconds(settings: Dict[str, Any]) -> int:
        try:
            value = settings.get("page_seconds")
            return 14 if value in (None, "") else max(6, min(120, int(float(value))))
        except (TypeError, ValueError):
            return 14

    @staticmethod
    def _clock_format(settings: Dict[str, Any]) -> str:
        value = str(settings.get("clock_format") or "auto").strip().lower()
        return value if value in ("auto", "12", "24") else "auto"

    @staticmethod
    def _alert_interrupt(settings: Dict[str, Any]) -> str:
        value = str(settings.get("alert_interrupt") or "all").strip().lower()
        return value if value in ("all", "warnings", "off") else "all"

    @staticmethod
    def _alert_seconds(settings: Dict[str, Any]) -> int:
        try:
            value = settings.get("alert_seconds")
            return 30 if value in (None, "") else max(10, min(120, int(float(value))))
        except (TypeError, ValueError, OverflowError):
            return 30

    @staticmethod
    def _music_volume(settings: Dict[str, Any]) -> float:
        """UI percentage (0-100) to an ffmpeg gain (0.0-1.0)."""
        try:
            value = settings.get("music_volume")
            if value in (None, ""):
                return 0.5
            return max(0.0, min(1.0, float(value) / 100.0))
        except (TypeError, ValueError):
            return 0.5

    def _sanitize_rss_urls(self, raw: str) -> list[str]:
        if not raw:
            return []
        normalized = raw.replace("\r", "\n").replace(";", ",").replace("\n", ",")
        urls: list[str] = []
        for item in normalized.split(","):
            candidate = item.strip()
            if not candidate or len(candidate) > 500:
                continue
            if urlparse(candidate).scheme not in {"http", "https"}:
                continue
            urls.append(candidate)
            if len(urls) >= 10:
                break
        return urls

    # -- channel / stream -------------------------------------------------

    def _get_stream_profile_id(self) -> int:
        if self._stream_profile_id is not None:
            return self._stream_profile_id
        profile = (
            StreamProfile.objects.filter(name__iexact="proxy").first()
            or StreamProfile.objects.filter(name__icontains="proxy").first()
            or StreamProfile.objects.first()
        )
        if not profile:
            raise RuntimeError(
                "No stream profiles found. Create one (recommended name: 'proxy')."
            )
        self._stream_profile_id = profile.id
        return self._stream_profile_id

    def _ensure_stream_and_channel(self, settings: Dict[str, Any], idx: int,
                                   location_label: str, stream_url: str,
                                   fallback_label: str) -> tuple[Stream, Channel]:
        suffix = location_label or fallback_label
        stream_name = f"{self._stream_title} ({suffix})"
        channel_name = f"{suffix} - {self._channel_title}"

        stream = self._get_or_create_stream(
            stream_name, self._station_runtime(settings, idx, "stream_id"), stream_url
        )
        channel = self._get_or_create_channel(
            channel_name, self._station_runtime(settings, idx, "channel_id"),
            self._preferred_channel_number(settings, idx),
        )
        ChannelStream.objects.get_or_create(channel=channel, stream=stream,
                                            defaults={"order": 0})
        return stream, channel

    def _preferred_channel_number(self, settings: Dict[str, Any],
                                  idx: int) -> Optional[int]:
        raw = self._station_setting(settings, idx, "channel_number")
        if raw in (None, ""):
            return None
        try:
            number = int(raw)
        except (TypeError, ValueError):
            return None
        return number if number > 0 else None

    def _get_logo(self) -> Optional[Logo]:
        """The plugin's bundled icon as a Dispatcharr Logo row, shared by every station."""
        if not self._logo_url:
            return None
        logo, _ = Logo.objects.get_or_create(
            url=self._logo_url, defaults={"name": self._channel_title}
        )
        if logo.name != self._channel_title:
            logo.name = self._channel_title
            logo.save(update_fields=["name"])
        return logo

    def _get_or_create_stream(self, name: str, stream_id: Optional[int],
                              stream_url: str) -> Stream:
        if stream_id:
            try:
                return Stream.objects.get(id=stream_id)
            except Stream.DoesNotExist:
                pass
        existing = Stream.objects.filter(name=name, url=stream_url).first()
        if existing:
            return existing
        return Stream.objects.create(
            name=name,
            url=stream_url,
            logo_url=self._logo_url,
            tvg_id=None,
            stream_profile_id=self._get_stream_profile_id(),
        )

    def _get_or_create_channel(self, name: str, channel_id: Optional[int],
                               preferred_number: Optional[int]) -> Channel:
        logo = self._get_logo()

        if channel_id:
            try:
                channel = Channel.objects.get(id=channel_id)
            except Channel.DoesNotExist:
                channel = None
            if channel is not None:
                update_fields = []
                if name and channel.name != name:
                    channel.name = name
                    update_fields.append("name")
                if preferred_number and channel.channel_number != preferred_number:
                    conflict = Channel.objects.filter(
                        channel_number=preferred_number,
                        channel_group__name=self._channel_group_name,
                    ).exclude(id=channel.id).first()
                    if conflict:
                        raise RuntimeError(
                            f"Channel number {preferred_number} is already used by "
                            f"'{conflict.name}' in the {self._channel_group_name} group."
                        )
                    channel.channel_number = preferred_number
                    update_fields.append("channel_number")
                if logo is not None and channel.logo_id != logo.id:
                    channel.logo = logo
                    update_fields.append("logo")
                if update_fields:
                    channel.save(update_fields=update_fields)
                return channel

        if preferred_number:
            match = Channel.objects.filter(
                channel_number=preferred_number,
                channel_group__name=self._channel_group_name,
            ).first()
            if match:
                if match.name.endswith(f" - {self._channel_title}"):
                    if logo is not None and match.logo_id != logo.id:
                        match.logo = logo
                        match.save(update_fields=["logo"])
                    return match
                raise RuntimeError(
                    f"Channel number {preferred_number} is already used by "
                    f"'{match.name}' in the {self._channel_group_name} group."
                )

        group, _ = ChannelGroup.objects.get_or_create(name=self._channel_group_name)
        number = preferred_number or Channel.get_next_available_channel_number(
            starting_from=1000
        )
        return Channel.objects.create(
            name=name,
            channel_number=number,
            channel_group=group,
            stream_profile_id=self._get_stream_profile_id(),
            logo=logo,
        )

    # -- process management -----------------------------------------------

    def _python_interpreter(self) -> str:
        """Find a real interpreter even when Dispatcharr runs under uWSGI."""
        exe = Path(sys.executable or "")
        candidates: list[Path] = []
        if exe.name and exe.name.lower().startswith("uwsgi"):
            candidates.extend([exe.with_name("python"), exe.with_name("python3")])
        venv = os.environ.get("VIRTUAL_ENV")
        if venv:
            candidates.extend([Path(venv) / "bin" / "python",
                               Path(venv) / "bin" / "python3"])
        candidates.extend([exe, Path("python3"), Path("python")])

        for candidate in candidates:
            if not candidate:
                continue
            if candidate.is_absolute() and candidate.exists():
                return str(candidate)
            resolved = shutil.which(str(candidate))
            if resolved:
                return resolved
        raise RuntimeError("Unable to locate a Python interpreter for PWS")

    def _station_log_path(self, idx: int) -> Path:
        return self._base_dir / f"pws_station{idx}.log"

    def _rotate_log_if_needed(self, path: Path) -> None:
        try:
            if path.exists() and path.stat().st_size > self._log_max_bytes:
                os.replace(path, path.with_name(path.name + ".1"))
        except Exception:
            pass

    def _launch_process(self, idx: int, api_key: str, zip_code: str,
                        coords: Optional[tuple[float, float]],
                        location_label: str, encoding: Dict[str, Any],
                        settings: Dict[str, Any], run_token: str,
                        stream_url: str, data_interval: int,
                        regional_interval: int, logger: Any,
                        locations: Optional[list[Dict[str, Any]]] = None) -> int:
        cmd = [self._python_interpreter(), "-m", "pws.main"]
        if locations:
            # Every location this channel shows, in order (one for a normal
            # station); the renderer takes turns between them.
            cmd += ["--locations-json", json.dumps(locations)]
        elif zip_code:
            cmd += ["--zip", zip_code]
        elif coords:
            cmd += ["--lat", f"{coords[0]:.6f}", "--lon", f"{coords[1]:.6f}"]
        cmd += [
            "--units", (settings.get("units") or "us"),
            "--lang", (settings.get("language") or "en"),
            "--clock", self._clock_format(settings),
            "--pages", self._page_order(settings),
            "--page-seconds", str(self._page_seconds(settings)),
            "--radar-source", (settings.get("radar_source") or "noaa"),
            "--music-volume", f"{self._music_volume(settings):.2f}",
            "--alert-interrupt", self._alert_interrupt(settings),
            "--alert-seconds", str(self._alert_seconds(settings)),
            "--data-interval-sec", str(int(data_interval)),
            "--regional-interval-sec", str(int(regional_interval)),
            "--output-fps", str(encoding["fps"]),
            "--w", str(encoding["width"]),
            "--h", str(encoding["height"]),
            "--video-kbps", str(encoding["video_kbps"]),
            "--out", stream_url,
        ]
        if self._truthy(settings.get("weather_music")):
            cmd.append("--weather-music")
        surf = encoding.get("surf")
        if not locations:
            if location_label:
                cmd += ["--location-name", location_label]
            if surf:
                cmd += ["--surf-lat", f"{surf['lat']:.6f}", "--surf-lon", f"{surf['lon']:.6f}"]
                if surf.get("name"):
                    cmd += ["--surf-name", surf["name"]]
        for url in self._sanitize_rss_urls(settings.get("rss_urls") or ""):
            cmd += ["--rss-url", url]

        env = os.environ.copy()
        base = str(self._base_dir)
        existing = env.get("PYTHONPATH")
        env["PYTHONPATH"] = (
            os.pathsep.join([base, existing]) if existing and base not in
            existing.split(os.pathsep) else (existing or base)
        )
        # The key travels through the environment, never argv, so it cannot leak
        # into `ps` output or the plugin log header.
        env["PIRATE_WEATHER_API_KEY"] = api_key
        env["PWS_PLUGIN_KEY"] = self._plugin_key
        env["PWS_RUN_TOKEN"] = run_token
        env["PWS_STATION_INDEX"] = str(idx)
        env.setdefault("DJANGO_SETTINGS_MODULE", "dispatcharr.settings")
        # The renderer only calls django.setup() to watch for the plugin being
        # disabled. Without this, that runs Dispatcharr's plugin discovery and
        # imports every installed plugin inside every renderer process.
        env["DISPATCHARR_SKIP_PLUGIN_AUTODISCOVERY"] = "1"
        # Never write .pyc caches into the plugin directory: it's shared by
        # every station process, and a cache file created under one identity
        # (container user, host user, whatever) blocks every other process
        # from ever writing that path again.
        env["PYTHONDONTWRITEBYTECODE"] = "1"

        location_desc = (
            " · ".join(loc["name"] for loc in locations) if locations
            else f"ZIP {zip_code}" if zip_code
            else f"{coords[0]:.4f},{coords[1]:.4f}" if coords
            else "unknown location"
        )
        log_path = self._station_log_path(idx)
        env["PWS_LOG_PATH"] = str(log_path)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        self._rotate_log_if_needed(log_path)
        header = (f"\n--- [{datetime.now().isoformat()}] Starting PWS station "
                  f"{idx} for {location_desc} ---\n")
        with open(log_path, "ab") as fh:
            fh.write(header.encode("utf-8"))

        log_handle = open(log_path, "ab", buffering=0)
        popen_kwargs: Dict[str, Any] = {
            "cwd": str(self._base_dir),
            "stdout": log_handle,
            "stderr": subprocess.STDOUT,
            "env": env,
        }
        if os.name != "nt":
            popen_kwargs["preexec_fn"] = os.setsid
        else:  # pragma: no cover - Windows
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP

        try:
            proc = subprocess.Popen(cmd, **popen_kwargs)
        finally:
            log_handle.close()

        if logger:
            logger.info("PWS station %s started with PID %s", idx, proc.pid)
        return proc.pid

    def _terminate_process(self, pid: int, logger: Any,
                           expected_token: Optional[str] = None) -> bool:
        if not self._is_process_running(pid, expected_token):
            return False

        def kill(target: int, sig: int) -> None:
            if os.name != "nt" and hasattr(os, "killpg"):
                os.killpg(target, sig)
            else:
                os.kill(target, sig)

        try:
            kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            return False
        except Exception:
            if logger:
                logger.exception("Failed to terminate PWS PID %s", pid)
            raise

        deadline = time.time() + 10
        while time.time() < deadline:
            if not self._is_process_running(pid):
                break
            time.sleep(0.1)
        else:
            try:
                kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

        self._reap_process(pid)
        if logger:
            logger.info("PWS PID %s terminated", pid)
        return True

    def _is_process_running(self, pid: Optional[int],
                            expected_token: Optional[str] = None) -> bool:
        if not pid:
            return False
        try:
            pid_int = int(pid)
        except (TypeError, ValueError):
            return False

        if expected_token and not self._pid_matches_token(pid_int, expected_token):
            return False

        try:
            finished, _ = os.waitpid(pid_int, os.WNOHANG)
            if finished == pid_int:
                return False
        except ChildProcessError:
            pass
        except OSError:
            return False

        try:
            os.kill(pid_int, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
        return not self._is_zombie(pid_int)

    @staticmethod
    def _is_zombie(pid: int) -> bool:
        """True for a process that has exited but whose parent has not reaped it.

        Only the Dispatcharr process that launched a renderer can reap it, and
        os.kill(pid, 0) still succeeds until then. Counting that as running
        made every stop from another process wait its full timeout.
        """
        try:
            with open(f"/proc/{pid}/stat", "rb") as fh:
                return fh.read().rpartition(b")")[2].split()[0] == b"Z"
        except (OSError, IndexError):
            return False

    def _reap_process(self, pid: int) -> None:
        try:
            while True:
                finished, _ = os.waitpid(pid, os.WNOHANG)
                if finished in (0, pid):
                    break
        except (ChildProcessError, OSError):
            pass

    def _pid_matches_token(self, pid: int, expected_token: str) -> bool:
        """Guard against acting on a recycled PID."""
        # Right after launch the renderer can still be between fork and exec:
        # for that instant /proc/<pid> shows *this* process's environ and
        # cmdline (no run token, not pws.main), or nothing at all. Start's own
        # status check can land there; reading it as "someone else's process"
        # used to drop the PID of a renderer that was in fact starting,
        # orphaning it. While it still looks like our own fork, retry briefly.
        own_cmdline = self._read_proc_cmdline(os.getpid())
        for _attempt in range(50):
            token = self._read_proc_env_token(pid)
            if token:
                return token == expected_token
            cmdline = self._read_proc_cmdline(pid)
            if cmdline and cmdline != own_cmdline:
                # Fall back to a shape check when /proc/<pid>/environ is unreadable.
                return "pws.main" in cmdline and "--out" in cmdline
            if not os.path.exists(f"/proc/{pid}"):
                return False
            time.sleep(0.01)
        return False

    def _read_proc_env_token(self, pid: int) -> Optional[str]:
        try:
            with open(f"/proc/{pid}/environ", "rb") as fh:
                entries = fh.read().split(b"\0")
        except Exception:
            return None
        for entry in entries:
            if entry.startswith(b"PWS_RUN_TOKEN="):
                return entry.split(b"=", 1)[1].decode("utf-8", "ignore")
        return None

    def _read_proc_cmdline(self, pid: int) -> Optional[str]:
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                raw = fh.read().replace(b"\0", b" ").decode("utf-8", "ignore")
        except Exception:
            return None
        return raw.strip() or None
