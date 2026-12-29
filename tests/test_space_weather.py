"""NOAA SWPC parsing, alert expiry, HF band estimate and the client's fallbacks."""
from datetime import datetime, timedelta, timezone

import pytest
import requests

from pws import main, space_weather as sw

NOW = datetime(2026, 12, 24, 21, 0, tzinfo=timezone.utc)


def message(code, issued, body):
    return {"issue_datetime": issued,
            "message": f"Space Weather Message Code: {code}\r\nSerial Number: 1\r\n\r\n{body}"}


ALERT = message("ALTK06", "2026-12-24 20:46:40.557", "ALERT: Geomagnetic K-index of 6 \n")
WARNING = message("WARK05", "2026-12-24 17:46:12.210",
                  "EXTENDED WARNING: Geomagnetic K-index of 5 expected\n"
                  "Now Valid Until: 2026 Dec 24 2359 UTC\n")
WATCH = message("WATA20", "2026-12-24 17:35:16.893",
                "WATCH: Geomagnetic Storm Category G1 Predicted \nHighest Storm Level Predicted by Day:\n"
                "Dec 25:  G1 (Minor)   Dec 26:  None (Below G1)   Dec 27:  None (Below G1)\n")


@pytest.mark.parametrize("flux,label", [
    (5.77e-7, "B5.7"), (1e-6, "C1.0"), (9.99e-6, "C9.9"), (5e-5, "M5.0"),
    (1.2e-3, "X12.0"), (3e-8, "A3.0"), (None, "--"), (0, "--")])
def test_xray_class(flux, label):
    assert sw.xray_class(flux) == label


def test_wwv():
    text = ("Solar flux 105 and estimated planetary A-index 6.\n"
            "The estimated planetary K-index at 0300 UTC on 29 December was 2.00.\n")
    assert sw.parse_wwv(text) == {"sfi": 105, "a": 6, "k": 2}
    assert sw.parse_wwv("") == {"sfi": None, "a": None, "k": None}


def test_alerts_in_force_and_their_expiry():
    rows = [ALERT, WARNING, WATCH]
    assert [(a["kind"], a["level"]) for a in sw.parse_alerts(rows, NOW)] == [
        ("alert", 2), ("warning", 1), ("watch", 1)]
    assert [a["kind"] for a in sw.parse_alerts(rows, NOW + timedelta(hours=4))] == ["watch"]
    assert sw.parse_alerts(rows, NOW + timedelta(days=2)) == []


def test_cancelled_and_minor_messages_are_ignored():
    cancel = message("WARK05", "2026-12-24 19:00:00.000", "CANCEL WARNING: Geomagnetic K-index of 5 expected\n")
    minor = message("ALTK04", "2026-12-24 20:50:00.000", "ALERT: Geomagnetic K-index of 4 \n")
    electrons = message("ALTEF3", "2026-12-24 20:50:00.000", "ALERT: Electron 2MeV Integral Flux exceeded 1,000pfu\n")
    assert sw.parse_alerts([WARNING, cancel, minor, electrons], NOW) == []


def test_watch_spanning_new_year():
    watch = message("WATA50", "2026-12-31 12:00:00.000", "WATCH: x\nDec 31:  None (Below G1)   Jan 01:  G3 (Strong)\n")
    active, = sw.parse_alerts([watch], datetime(2027, 1, 1, 5, tzinfo=timezone.utc))
    assert active["level"] == 3 and active["until"] == datetime(2027, 1, 2, tzinfo=timezone.utc)


@pytest.mark.parametrize("rows", [None, {}, [None, 3, {}], [{"message": None}], "nonsense"])
def test_malformed_feeds_are_harmless(rows):
    assert sw.parse_alerts(rows, NOW) == []
    assert sw.parse_kp(rows) == []
    assert sw.latest_xray(rows) is None
    assert sw.parse_scales(rows)["R"] is None


def test_band_estimate_follows_flux_storms_and_blackouts():
    def day(*args):
        return [b["day"] for b in sw.band_conditions(*args)]

    assert day(160, 1, 0) == ["FAIR", "GOOD", "GOOD", "GOOD"]
    assert day(70, 1, 0) == ["FAIR", "FAIR", "POOR", "POOR"]
    assert set(day(160, 7, 0)) == {"POOR"}
    calm, flare = sw.band_conditions(160, 1, 0), sw.band_conditions(160, 1, 3)
    assert [b["night"] for b in calm] == [b["night"] for b in flare]    # night side unaffected
    assert set(b["day"] for b in flare) == {"POOR"}
    assert sw.band_conditions(None, 1, 0) == []


def test_client_survives_outage_and_drops_old_data(monkeypatch):
    client = sw.SpaceWeatherClient("test")
    monkeypatch.setattr(client._session, "get",
                        lambda *a, **k: (_ for _ in ()).throw(requests.ConnectionError()))
    client.poll_once()
    assert client.report()["available"] is False and client.alerts() == []

    client._data["wind"] = (sw.time.time(), [{"proton_speed": 370}])
    assert client.report()["wind"] == 370
    client._data["wind"] = (sw.time.time() - 3 * 3600, [{"proton_speed": 370}])
    assert client.report()["wind"] is None


def test_ticker_puts_weather_alerts_first():
    assert main._ticker_parts([], ["News"], ["Storm watch"]) == ("Storm watch  •  News", "SPACE WEATHER")
    alert = {"title": "Tornado Warning", "severity": "Extreme"}
    text, label = main._ticker_parts([alert], ["News"], ["Storm watch"])
    assert label == "ALERTS" and text.index("Tornado") < text.index("Storm watch") < text.index("News")
