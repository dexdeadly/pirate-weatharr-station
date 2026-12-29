"""Cloud map, NOAA picture feeds, and where the map pages sit in the rotation."""
from datetime import datetime, timezone
from io import BytesIO
from types import SimpleNamespace

import pytest
import requests
from PIL import Image

from pws import cloud_map, main, space_weather as sw
from pws.layers.space_images import SpaceImagesLayer

CAPS = ('<Dimension name="time" default="x" units="ISO8601">'
        "2026-12-29T05:00:00.000Z,2026-12-29T04:00:00.000Z,junk</Dimension>")


def png(size=(8, 8), color=(255, 255), mode="LA"):
    out = BytesIO()
    Image.new(mode, size, color).save(out, "PNG")
    return out.getvalue()


def test_parse_times():
    assert cloud_map.parse_times(CAPS) == [datetime(2026, 12, 29, h, tzinfo=timezone.utc) for h in (4, 5)]
    assert cloud_map.parse_times("") == cloud_map.parse_times("<html>") == []


def test_only_cold_cloud_is_drawn():
    strip = Image.new("LA", (3, 1))
    strip.putdata([(60, 255), (250, 255), (250, 0)])      # warm ground, cloud, no data
    assert cloud_map.cloud_overlay(strip).getchannel("A").tobytes() == bytes([0, 235, 0])


@pytest.fixture
def clouds(monkeypatch):
    base = SimpleNamespace(image=Image.new("RGB", (400, 160)), bounds=(26.0, -104.0, 33.0, -87.0))
    monkeypatch.setattr(cloud_map.map_tiles, "compose_base_map", lambda *a, **k: base)
    calls = []

    def get(url, params, **kwargs):
        calls.append(params)
        caps = params["request"] == "GetCapabilities"
        return SimpleNamespace(raise_for_status=lambda: None, text=CAPS if caps else "",
                               content=b"" if caps else png((400, 160)))

    monkeypatch.setattr(cloud_map.requests, "get", get)
    client = cloud_map.CloudMap(29.8, -95.4, 400, 160, 1.0, "test", timezone.utc)
    client.calls = calls
    return client


def test_frames_are_fetched_and_served_once(clouds):
    clouds.refresh()
    frames = clouds.new_frames()
    assert len(frames) == 2 and frames[0][0].size == (400, 160) and "4:00" in frames[0][1]
    assert clouds.new_frames() == []
    clouds.refresh()        # nothing newer on offer: only the time list is read
    assert clouds.new_frames() == [] and len(clouds.calls) == 4


def test_cloud_outage_is_quiet_and_retried(clouds, monkeypatch):
    monkeypatch.setattr(cloud_map.requests, "get",
                        lambda *a, **k: (_ for _ in ()).throw(requests.ConnectionError()))
    clouds.refresh()
    assert clouds.new_frames() == [] and 0 < clouds._due - cloud_map.time.time() <= 600


def test_pictures(monkeypatch):
    client = sw.SpaceWeatherClient("test", southern=True)
    asked = []

    def get(url, **kwargs):
        asked.append(url)
        body = b"not an image" if "suvi" in url else png(mode="RGBA", color=(255, 0, 0, 0))
        return SimpleNamespace(raise_for_status=lambda: None, content=body, text="", json=dict)

    monkeypatch.setattr(client._session, "get", get)
    client.poll_once()
    assert any("ovation/south" in url for url in asked)
    report = client.pictures(("aurora", "A"), ("sun", "S"))
    (_, aurora), (_, sun) = report["images"]
    assert report["available"] and sun is None
    assert aurora.mode == "RGB" and aurora.getpixel((0, 0)) == (0, 0, 0)     # transparent -> black
    assert not client.pictures(("sun", "S"))["available"]


@pytest.mark.parametrize("size", [(1824, 708), (810, 314), (3648, 1416)])
def test_picture_page_paints_with_one_missing(size):
    report = {"available": True, "updated_at": [1, 0],
              "images": [("AURORA FORECAST", Image.new("RGB", (80, 80), (0, 255, 0))), ("X", None)]}
    layer = SpaceImagesLayer(0, 0, *size, get_report=lambda: report, scale=size[0] / 1824)
    layer.tick(0)
    assert layer.surface.getpixel((size[0] // 4, size[1] // 2))[:3] == (0, 255, 0)


def test_map_pages_follow_their_parent(monkeypatch):
    from pws.config import parse_args
    cfg = parse_args(["--lat", "29.8", "--lon", "-95.4", "--pages", "night_sky,space_weather,current"])
    store = SimpleNamespace(get=lambda key, default=None: default)
    contexts = [SimpleNamespace(loc=SimpleNamespace(name=n, lat=lat, lon=0.0, has_surf=False), tz=timezone.utc,
                                store=store, poller=None) for n, lat in (("A", 29.8), ("B", 78.2))]
    _, cycler = main._build_layers(cfg, contexts, 1280, 720, 2 / 3, sw.SpaceWeatherClient("test"))
    assert [(p["name"], p["loc"]) for p in cycler.pages] == [
        ("night_sky", 0), ("cloud_map", 0), ("space_weather", 0), ("space_images", 0),
        ("space_charts", 0), ("current", 0), ("night_sky", 1), ("current", 1)]
