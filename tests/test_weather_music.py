"""WeatherAware Music: folder choice, settling, switching mid-track; page switches."""
import os
import shutil
import time
import wave

import numpy as np
import pytest

from pws import config, music, normalize


def touch(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    return path


def names(tracks):
    return sorted(p.name for p in tracks)


def test_every_icon_has_a_folder_and_example_track():
    from conftest import REPO
    assert set(music.CONDITION_FOLDERS) == set(normalize._ICON_ASSETS)
    for folder in {"generic", *music.CONDITION_FOLDERS.values()}:
        assert music.scan_tracks(REPO / "assets" / "music" / folder), folder


def test_generic_includes_loose_files_once(tmp_path):
    touch(tmp_path / "mine.mp3"), touch(tmp_path / "same.mp3")
    touch(tmp_path / "generic" / "same.mp3"), touch(tmp_path / "rain" / "wet.mp3")
    assert names(music.scan_tracks(tmp_path)) == ["mine.mp3", "same.mp3"]
    assert names(music.scan_tracks(tmp_path, "rain")) == ["wet.mp3"]
    assert names(music.scan_tracks(tmp_path, "snow")) == ["mine.mp3", "same.mp3"]


def test_change_must_settle_and_same_tracks_never_cut(tmp_path):
    touch(tmp_path / "generic" / "g.mp3"), touch(tmp_path / "rain" / "r.mp3")
    icon = ["clear-day"]
    feeder = music.MusicFeeder(tmp_path, tmp_path / "p", get_icon=lambda: icon[0])
    assert names(feeder._next_pass()) == ["g.mp3"]
    now = time.monotonic()
    icon[0] = "rain"
    assert not feeder._follow_weather(now)
    icon[0] = "clear-day"
    assert not feeder._follow_weather(now + 200)        # it passed: start over
    icon[0] = "rain"
    assert not feeder._follow_weather(now + 310)
    assert feeder._follow_weather(now + 611)
    assert names(feeder._next_pass()) == ["r.mp3"]
    icon[0] = None                                      # forecast unavailable
    assert not feeder._follow_weather(now + 5000) and feeder._condition == "rain"


def test_switch_between_folders_that_both_fall_back_is_silent(tmp_path):
    touch(tmp_path / "generic" / "g.mp3")
    icon = ["fog"]
    feeder = music.MusicFeeder(tmp_path, tmp_path / "p", get_icon=lambda: icon[0])
    feeder._next_pass()
    icon[0] = "wind"
    feeder._follow_weather(0.0)
    assert feeder._follow_weather(1000.0) is False and feeder._condition == "wind"


def test_off_ignores_condition_folders(tmp_path):
    touch(tmp_path / "generic" / "g.mp3"), touch(tmp_path / "rain" / "r.mp3")
    assert names(music.MusicFeeder(tmp_path, tmp_path / "p")._next_pass()) == ["g.mp3"]


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_playing_track_fades_into_the_new_weather(tmp_path, monkeypatch):
    def tone(path, level):
        path.parent.mkdir(parents=True)
        with wave.open(str(path), "wb") as fh:
            fh.setnchannels(2), fh.setsampwidth(2), fh.setframerate(48000)
            fh.writeframes(np.full(48000 * 2 * 30, level, "<i2").tobytes())

    tone(tmp_path / "clear" / "c.wav", 1000)
    tone(tmp_path / "rain" / "r.wav", 2000)
    monkeypatch.setattr(music, "_SETTLE_SEC", 0.0)
    monkeypatch.setattr(music, "_FADE_SEC", 0.5)
    monkeypatch.setattr(music.MusicFeeder, "_pace", lambda self: None)
    icon = ["clear-day"]
    feeder = music.MusicFeeder(tmp_path, tmp_path / "pipe", get_icon=lambda: icon[0])
    follow = feeder._follow_weather
    # Turn to rain on the first check made while the track is playing.
    monkeypatch.setattr(feeder, "_follow_weather", lambda now=None: (
        icon.__setitem__(0, "rain") if feeder._bytes_sent else None) or follow(now))
    checks = iter(range(0, 10**9, 10))
    monkeypatch.setattr(music.time, "monotonic", lambda: float(next(checks)))
    feeder.start()
    got = bytearray()
    with open(tmp_path / "pipe", "rb") as fh:
        while len(got) < 48000 * 4 * 2:
            got += fh.read(65536)
    feeder.stop()
    samples = np.frombuffer(bytes(got), "<i2")[::2]
    assert samples[0] == 1000
    switch = int(np.argmax(samples == 2000))
    fade = samples[:switch]
    assert switch and (np.diff(fade.astype(int)) <= 0).all() and fade[-1] < 50
    assert (samples[switch:] == 2000).all()


def test_optional_pages_follow_their_switches(plugin_env):
    order = plugin_env.module.Plugin._page_order
    default = order({})
    assert default.split(",") == list(config.PAGE_NAMES)
    assert order({"night_sky": True}) == default + ",night_sky"
    assert order({"page_order": "space_weather, current", "space_weather": True}) == "space_weather,current"
    assert order({"page_order": "space_weather, current"}) == "current"
    assert order({"page_order": "night_sky", "night_sky": True}) == default + ",night_sky"
    assert config.parse_pages("current,night_sky,space_weather") == ["current", "night_sky", "space_weather"]
    assert config.parse_pages("") == list(config.PAGE_NAMES)
