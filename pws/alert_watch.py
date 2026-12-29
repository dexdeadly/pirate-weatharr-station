"""
Breaks into the channel when a new weather alert arrives.

Watches every location's alerts. A new one pauses the music, plays the alert
sound and puts up a full page about it, then the channel carries on where it
was. "New" means a different event: the NWS re-issues a warning every few
minutes as a storm moves, and those updates only refresh the alert bar.
"""
from __future__ import annotations

import threading
import time
from typing import Callable, Optional, Sequence

from pws import normalize

#: Interrupt settings: every alert, only warnings and emergencies, or none.
MODES = ("all", "warnings", "off")
#: An alert already in force when the channel starts only interrupts if it was
#: issued this recently; restarting the channel must not replay old ones.
_RECENT_SEC = 600
#: Forget an alert this long after it was last seen.
_FORGET_SEC = 24 * 3600
#: Names say less than ids: the next "Wind Warning" may well be another one.
_FORGET_NAME_SEC = 3600
#: Most alerts to show for one interruption; the alert bar has them all.
MAX_PAGES = 3


def _event(alert: dict) -> str:
    return str(alert.get("title") or "").split(" issued ")[0].strip().lower()


class NewAlerts:
    """Picks out the alerts one location has not shown before."""

    def __init__(self) -> None:
        self._seen: dict[str, float] = {}
        self._sources: set[str] = set()
        self._stand_ins: set[str] = set()

    def pick(self, source: str, alerts: Sequence[dict], now: Optional[float] = None) -> list[dict]:
        """
        ``source`` is where the list came from: "nws", or "forecast" when the
        NWS can't be reached. Forecast alerts have no ids, so those go by name.
        """
        now = time.time() if now is None else now
        self._seen = {key: at for key, at in self._seen.items() 
                      if now - at < (_FORGET_NAME_SEC if key.startswith(("name:", "event:")) else _FORGET_SEC)}
        starting = source not in self._sources
        self._sources.add(source)
        fresh = []
        for alert in alerts:
            name = _event(alert)
            keys = [str(k) for k in alert.get("keys") or ()] or [f"name:{name}"]
            known = any(key in self._seen for key in keys)
            for key in keys:
                self._seen[key] = now
            if source != "nws":
                # Already shown from the NWS, or shown now on its behalf.
                known = known or f"event:{name}" in self._seen
                self._stand_ins.add(name)
            elif name in self._stand_ins:
                known = True
            if source == "nws":
                self._seen[f"event:{name}"] = now
            if known:
                continue
            if starting and now - float(alert.get("sent") or 0) > _RECENT_SEC:
                continue
            fresh.append(alert)
        if source == "nws":
            self._stand_ins.clear()     # its list is complete: nothing left to match
        return fresh


class AlertInterrupter:
    """
    ``sources``: one callable per location returning (source, alerts), with
    alerts None while unknown. ``show(location, alert)`` puts the page up and
    ``release()`` returns to the rotation. ``sound(seconds)`` silences the
    music that long, plays the alert sound, and returns how many seconds until
    viewers hear it, so picture and sound arrive together.
    """

    def __init__(self, sources: Sequence[Callable[[], tuple[str, Optional[list[dict]]]]], *,
                 show: Callable[[int, dict], None], release: Callable[[], None],
                 sound: Optional[Callable[[float], float]] = None,
                 seconds: float = 30.0, mode: str = "all") -> None:
        self.sources = list(sources)
        self.show, self.release, self.sound = show, release, sound
        self.seconds = max(5.0, float(seconds))
        self.mode = mode
        self._new = [NewAlerts() for _ in self.sources]
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self.mode == "off" or self._thread is not None:
            return
        self._thread = threading.Thread(target=self._loop, name="alert-watch", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def collect(self) -> list[tuple[int, dict]]:
        """New alerts as (location index, alert), most serious first."""
        found = []
        for i, (read, new) in enumerate(zip(self.sources, self._new)):
            source, alerts = read()
            if alerts is None:
                continue
            found += [(i, alert) for alert in new.pick(source, alerts)
                      if self.mode == "all" or alert.get("level") == normalize.ALERT_LEVEL_ALERT]
        found.sort(key=lambda item: item[1].get("level") != normalize.ALERT_LEVEL_ALERT)
        return found[:MAX_PAGES]

    def _loop(self) -> None:
        showing = False
        while not self._stop.is_set():
            try:
                batch = self.collect()
                if batch:
                    showing = True
                    self._interrupt(batch)
                    continue        # anything new meanwhile follows directly
                if showing:
                    showing = False
                    self.release()
            except Exception as exc:
                print(f"[alerts] interruption failed: {exc!r}", flush=True)
            self._stop.wait(1.0)

    def _interrupt(self, batch: list[tuple[int, dict]]) -> None:
        print("[alerts] interrupting for: " + "; ".join(_event(a) for _, a in batch), flush=True)
        if self.sound is not None:
            self._stop.wait(self.sound(self.seconds * len(batch)))
        for location, alert in batch:
            if self._stop.is_set():
                return
            self.show(location, alert)
            self._stop.wait(self.seconds)
