"""Bugs found reviewing v1.6.3: broken merge, key leak, stalls, stop/auto-start races."""
import os
import shutil
import socket
import threading
import time

import pytest
from PIL import Image, ImageDraw

from pws import lang, main, music, normalize, theme
from pws.pirate import PirateWeatherClient, PirateWeatherError
from test_channel_groups import THREE, start


@pytest.fixture
def spanish():
    lang.set_language("es")
    yield
    lang.set_language("en")


def test_music_input_is_wired_up(tmp_path, monkeypatch):
    (tmp_path / "a.mp3").write_bytes(b"x")
    monkeypatch.setattr(main, "start_music", lambda directory, get_icon=None, volume=1.0: ("feeder", volume))
    cfg = type("Cfg", (), {"music_volume": 0.5, "music_dir": str(tmp_path),
                         "weather_music": False, "alert_interrupt": "all"})
    assert main._build_music_input(cfg) == (("feeder", cfg.music_volume), None)


def test_network_errors_never_contain_the_api_key(monkeypatch):
    def no_dns(*_a, **_k):
        raise socket.gaierror(-2, "Name or service not known")

    monkeypatch.setattr(socket, "getaddrinfo", no_dns)
    client = PirateWeatherClient(api_key="SECRETKEY", lat=1, lon=2)
    with pytest.raises(PirateWeatherError) as err:
        client._request(1, 2)
    assert "SECRETKEY" not in str(err.value) and "/forecast/***/" in str(err.value)


@pytest.mark.parametrize("bad_file", [False, True])
def test_unplayable_music_folder_feeds_silence(tmp_path, bad_file):
    if bad_file:
        if not shutil.which("ffmpeg"):
            pytest.skip("needs ffmpeg")
        (tmp_path / "bad.mp3").write_bytes(b"not audio")
    feeder = music.MusicFeeder(tmp_path, tmp_path / "pipe")
    feeder.start()
    fd = os.open(tmp_path / "pipe", os.O_RDONLY | os.O_NONBLOCK)
    try:
        got, deadline = b"", time.monotonic() + 5
        while len(got) < 48000 and time.monotonic() < deadline:
            try:
                got += os.read(fd, 65536)
            except BlockingIOError:
                pass
            time.sleep(0.01)
        assert len(got) >= 48000 and not any(got)
    finally:
        feeder.stop()
        os.close(fd)


def test_autostart_leaves_a_running_shared_channel_alone(plugin_env, monkeypatch):
    p = plugin_env.make({**THREE, "channel": "A", "station_2_channel": "A",
                         "station_3_channel": "A"})
    start(p, plugin_env)
    monkeypatch.setattr(p, "_handle_start", lambda *a, **k: pytest.fail("needless start"))
    p._autostart()


def test_autostart_cannot_relaunch_during_stop(plugin_env, monkeypatch):
    p = plugin_env.make({**THREE, "station_2_enabled": False, "station_3_enabled": False})
    start(p, plugin_env)
    cfg = plugin_env.db["pirate_weatharr_station"]
    launched, killed, resume = len(plugin_env.launches), threading.Event(), threading.Event()
    real = p._terminate_process

    def slow_terminate(*a, **k):
        result = real(*a, **k)
        killed.set()
        resume.wait(5)
        return result

    monkeypatch.setattr(p, "_terminate_process", slow_terminate)
    stopper = threading.Thread(target=p._handle_stop, args=({"settings": dict(cfg.settings)},),
                               kwargs={"user_stop": True})
    stopper.start()
    assert killed.wait(5)
    # As if auto-start had read its settings just before Stop was pressed.
    auto = threading.Thread(target=p._handle_start, args=({"settings": {}},),
                            kwargs={"only_if_desired": True})
    auto.start()
    time.sleep(0.3)
    resume.set()
    stopper.join(10)
    auto.join(10)
    assert len(plugin_env.launches) == launched
    assert cfg.settings["desired_running"] is False and "pid" not in cfg.settings


def test_unknown_severity_stays_out_of_spanish_ticker(spanish):
    alerts = normalize.build_alerts({"alerts": [{"title": "Flood Watch"}]})
    assert "DESCONOCIDO" not in normalize.alerts_ticker_text(alerts)


def test_fit_tracked_shrinks_then_truncates():
    draw = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    styles = [(theme.font(20, "medium"), 1), (theme.font(14, "medium"), 1)]
    wide = theme.tracked_width(draw, "PARCIALMENTE NUBLADO", *styles[0])
    assert theme.fit_tracked(draw, "PARCIALMENTE NUBLADO", wide, styles)[1] is styles[0][0]
    assert theme.fit_tracked(draw, "PARCIALMENTE NUBLADO", wide - 1, styles)[1] is styles[1][0]
    text, font, tracking = theme.fit_tracked(draw, "PARCIALMENTE NUBLADO", 60, styles)
    assert text.endswith("…") and theme.tracked_width(draw, text, font, tracking) <= 60
