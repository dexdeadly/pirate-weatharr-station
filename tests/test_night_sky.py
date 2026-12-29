"""Sun, moon and planet maths, the night window at every latitude, and the report."""
from datetime import date, datetime, timedelta, timezone

import pytest

from pws import night_sky as sky
from pws.utils import set_timezone

UTC = timezone.utc
HOUSTON = (29.8, -95.4)


@pytest.fixture(autouse=True)
def _tz():
    set_timezone("America/Chicago", *HOUSTON)


# Reference positions from PyEphem (geometric, no refraction).
@pytest.mark.parametrize("body,alt,az", [
    ("Sun", -81.59, 320.02), ("Moon", 12.2, 94.86), ("Mercury", -84.03, 325.13), ("Venus", -47.68, 78.79), ("Mars", 22.7, 90.14), ("Jupiter", 35.29, 94.33), ("Saturn", 5.89, 267.77)])
def test_positions_match_reference(body, alt, az):
    got = sky.alt_az(body, datetime(2026, 12, 29, 6, tzinfo=UTC), *HOUSTON)
    assert got[0] == pytest.approx(alt, abs=0.3) and got[1] == pytest.approx(az, abs=0.5)


def test_known_full_and_new_moons():
    assert sky.moon_phase(datetime(2026, 12, 24, 1, 28, tzinfo=UTC))[1] > 0.99
    assert sky.moon_phase(datetime(2026, 12, 9, 0, 52, tzinfo=UTC))[1] < 0.01


def test_night_window_ends_at_sunrise():
    before = sky.night_window(datetime(2026, 12, 29, 12, tzinfo=UTC), *HOUSTON)     # 6 am
    after = sky.night_window(datetime(2026, 12, 29, 14, tzinfo=UTC), *HOUSTON)      # 8 am
    assert before["sunrise"].day == 29 and after["sunrise"].day == 30
    assert before["sunset"] < before["dusk"] < before["dawn"] < before["sunrise"]


@pytest.mark.parametrize("lat,month,text", [
    (69.6, 6, "No darkness tonight"), (58.0, 6, "Twilight all night"), (89.0, 12, "Dark all day")])
def test_extreme_latitudes(lat, month, text):
    report = sky.build_report(lat, 18.9, now=datetime(2026, month, 21, 18, tzinfo=UTC))
    assert report["dark"] == text and report["rating"] in ("--", "POOR")


def test_every_latitude_and_season_builds():
    for lat in range(-90, 91, 30):
        for month in range(1, 13, 3):
            for hour in (0, 11, 23):
                assert sky.build_report(lat, 170.0, now=datetime(2026, month, 21, hour, tzinfo=UTC))["available"]


def test_report_uses_forecast_cloud_and_rates_it():
    now = datetime(2026, 12, 9, 2, tzinfo=UTC)      # new moon, early evening
    start = int(now.timestamp()) // 3600 * 3600

    def report(cover):
        hourly = [{"time": start + 3600 * i, "cloudCover": cover} for i in range(24)]
        return sky.build_report(*HOUSTON, {"hourly": {"data": hourly}}, now=now)

    assert (report(0.05)["rating"], report(0.05)["cloud"]) == ("EXCELLENT", 5)
    assert report(0.95)["rating"] == "POOR"
    assert sky.build_report(*HOUSTON, now=now)["rating"] == "--"        # nothing known


def test_seeing_rows_skip_missing_values():
    rows = sky.parse_seeing({"init": "2026122818", "dataseries": [
        {"timepoint": 3, "cloudcover": 1, "seeing": 6, "transparency": 2},
        {"timepoint": 6, "cloudcover": -9999, "seeing": -9999, "transparency": 9}, {"bad": 1}]})
    assert rows[0] == {"at": datetime(2026, 12, 28, 21, tzinfo=UTC), "cloud": 0, "seeing": 6, "transparency": 2}
    assert rows[1]["cloud"] is rows[1]["seeing"] is rows[1]["transparency"] is None and len(rows) == 2
    with pytest.raises(ValueError):
        sky.parse_seeing({})


def test_aurora_lookup_wraps_longitude(monkeypatch):
    class Resp:
        raise_for_status = staticmethod(lambda: None)
        json = staticmethod(lambda: {"coordinates": [[265, 30, 7], [0, 60, 40]]})

    calls = []
    monkeypatch.setattr(sky.requests, "get", lambda *a, **k: calls.append(1) or Resp)
    client = sky.AuroraClient("test")
    assert client.chance(29.8, -95.4) == 7 and client.chance(60.2, 359.8) == 40
    assert len(calls) == 1


def test_next_meteor_shower_rolls_into_next_year():
    shower = sky.next_meteor_shower(date(2026, 12, 29))
    assert (shower["name"], shower["days"]) == ("Quadrantids", 5)
    assert sky.next_meteor_shower(date(2026, 8, 12))["days"] == 0
