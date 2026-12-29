"""New weather alerts: which ones interrupt, the page, the sound, and going back."""
import threading
import time

import numpy as np
import pytest

from pws import alert_watch, music, normalize, nws_alerts
from pws.layers.alert_page import AlertPageLayer, alert_report, paragraphs
from pws.main import PageCycler

NOW = 1_800_000_000.0


def feature(event="Tornado Warning", etn="0012", action="NEW", ident="a", refs=(), **extra):
    return {"status": "Actual", "messageType": "Alert", "event": event, "severity": "Extreme",
            "headline": f"{event} issued December 29 at 1:00PM CST", "areaDesc": "Harris, TX", "id": ident,
            "sent": "2027-01-15T08:00:00+00:00", "references": [{"identifier": r} for r in refs],
            "parameters": {"VTEC": [f"/O.{action}.KHGX.TO.W.{etn}.270115T0800Z-270115T0900Z/"]} if etn else {},
            **extra}


def alert(**kwargs):
    return nws_alerts.normalize_feature(feature(**kwargs))


def picks(watch, source, *alerts, at=NOW):
    return [a["id"] if "id" in a else a["title"] for a in watch.pick(source, alerts, at)]


def test_updates_do_not_interrupt_again():
    watch = alert_watch.NewAlerts()
    assert picks(watch, "nws") == []
    assert picks(watch, "nws", alert(), at=NOW + 30) == ["a"]
    assert picks(watch, "nws", alert(action="CON", ident="b"), at=NOW + 900) == []
    # A second tornado warning is news even while the first is in force.
    assert picks(watch, "nws", alert(ident="b"), alert(etn="0013", ident="c"), at=NOW + 930) == ["c"]


def test_statements_without_event_codes_follow_their_references():
    watch = alert_watch.NewAlerts()
    watch.pick("nws", [], NOW)
    first = alert(event="Special Weather Statement", etn=None, ident="s1")
    update = alert(event="Special Weather Statement", etn=None, ident="s2", refs=["s1"])
    assert picks(watch, "nws", first) == ["s1"] and picks(watch, "nws", update) == []


def test_restart_only_replays_what_was_just_issued():
    sent = alert()["sent"]
    assert picks(alert_watch.NewAlerts(), "nws", alert(), at=sent + 3600) == []
    assert picks(alert_watch.NewAlerts(), "nws", alert(), at=sent + 60) == ["a"]


def test_switching_sources_does_not_repeat_or_swallow_alerts():
    forecast = {"title": "Tornado Warning issued December 29", "level": "alert"}
    watch = alert_watch.NewAlerts()
    watch.pick("nws", [], NOW)
    watch.pick("forecast", [], NOW)
    assert len(watch.pick("forecast", [forecast], NOW + 400)) == 1      # NWS down
    assert picks(watch, "nws", alert(), at=NOW + 700) == []             # NWS back: same one
    assert picks(watch, "nws", alert(etn="0044", ident="z"), at=NOW + 760) == ["z"]
    assert watch.pick("forecast", [forecast], NOW + 800) == []          # NWS down again
    # A name left over from the forecast must not hide a later, real warning.
    watch = alert_watch.NewAlerts()
    watch.pick("forecast", [forecast], NOW)
    watch.pick("nws", [], NOW + 30)
    assert picks(watch, "nws", alert(), at=NOW + 7200) == ["a"]


def test_modes_order_and_limit():
    advisory = alert(event="Wind Advisory", etn=None, ident="w", severity="Moderate")
    tornado = alert()
    lists = [[]]

    def make(mode):
        lists[0] = []
        watch = alert_watch.AlertInterrupter([lambda: ("nws", lists[0])], show=None, release=None, mode=mode)
        watch.collect()
        lists[0] = [advisory, tornado]
        return watch

    assert [a["id"] for _, a in make("all").collect()] == ["a", "w"]
    watch = make("warnings")
    assert [a["id"] for _, a in watch.collect()] == ["a"] and watch.collect() == []


def test_sequence_sound_page_release(monkeypatch):
    log, done = [], threading.Event()
    lists = [[]]
    watch = alert_watch.AlertInterrupter(
        [lambda: ("nws", lists[0])], show=lambda i, a: log.append(("show", i, a["id"])),
        release=lambda: (log.append("release"), done.set()), sound=lambda s: log.append(("sound", s)) or 0.0)
    watch.seconds = 0.05
    watch.collect()
    lists[0] = [alert()]
    watch.start()
    assert done.wait(5)
    watch.stop()
    assert log == [("sound", 0.05), ("show", 0, "a"), "release"]


def test_cycler_returns_to_the_interrupted_page():
    class Fake:
        visible = False

        def set_visible(self, on):
            self.visible = on

        def invalidate(self):
            pass

    one, two, page = Fake(), Fake(), Fake()
    where, on_air = [], []
    cycler = PageCycler([{"layers": [one], "loc": 0}, {"layers": [two], "loc": 0}], 1.0,
                        on_location=where.append, alert_layers=[page], set_alert=on_air.append)
    cycler.activate(1)
    cycler.start()
    cycler.show_alert(1, {"title": "x"})
    time.sleep(1.4)         # longer than a page's turn: the alert must stay
    assert (one.visible, two.visible, page.visible) == (False, False, True)
    cycler.release()
    assert (one.visible, two.visible, page.visible) == (False, True, False)
    assert where == [0, 1, 0] and on_air == [{"title": "x"}]
    time.sleep(1.4)
    cycler.stop()
    assert one.visible and not two.visible


def test_sound_is_not_an_emergency_broadcast_tone():
    rate = 48000
    samples = np.frombuffer(music.alert_sound(rate), "<i2")[::2] / 32767
    assert 3 < len(samples) / rate < 4 and 0.55 < abs(samples).max() < 0.65
    power = np.abs(np.fft.rfft(samples)) ** 2
    hz = np.fft.rfftfreq(len(samples), 1 / rate)
    for banned in (853, 960, 1050):
        assert power[abs(hz - banned) < 20].sum() < 0.01 * power.sum()


@pytest.mark.parametrize("volume,level", [(0.5, 5000), (0.0, 0)])
def test_music_pauses_for_the_sound_and_resumes(tmp_path, monkeypatch, volume, level):
    """Drive the feeder's writes directly: music, sound, silence, same track again."""
    out = bytearray()
    monkeypatch.setattr(music.os, "write", lambda fd, data: out.extend(data) or len(data))
    clock = [0.0]
    monkeypatch.setattr(music.time, "monotonic", lambda: clock[0])
    feeder = music.MusicFeeder(tmp_path, tmp_path / "p", volume=volume)

    def pace():
        clock[0] = max(clock[0], feeder._bytes_sent / feeder._bytes_per_sec - 2.0)

    monkeypatch.setattr(feeder, "_pace", pace)
    second = feeder._bytes_per_sec
    if volume:
        track = np.full(second * 20 // 2, 10000, "<i2").tobytes()

        class Decoder:
            stdout = __import__("io").BytesIO(track)
            poll = staticmethod(lambda: 0)
            wait = staticmethod(lambda timeout=None: 0)

        monkeypatch.setattr(music.subprocess, "Popen", lambda *a, **k: Decoder())
        play = lambda: feeder._play(tmp_path / "t.mp3", 1)
    else:
        play = lambda: feeder._silence(20, 1)
    fired = []
    real = feeder._interlude

    def interlude(fd):
        if len(out) >= 5 * second and not fired:
            fired.append(feeder.interrupt(10))
        real(fd)

    monkeypatch.setattr(feeder, "_interlude", interlude)
    play()
    got = np.frombuffer(bytes(out), "<i2")[::2]
    rate = second // 4
    assert fired[0] == pytest.approx(2.0, abs=0.1)
    assert abs(len(got) / rate - 30) < 0.2                  # nothing of the track is lost
    assert (got[:int(4.9 * rate)] == level).all()
    assert abs(got[int(5.1 * rate):int(8 * rate)]).max() > 15000        # full strength at any volume
    assert not got[int(8.6 * rate):int(14.9 * rate)].any()
    assert (got[int(17 * rate):] == level).all()


BULLETIN = ("The National Weather Service in Houston has issued a\n\n* Tornado Warning for...\n"
            "Harris County in southeast Texas...\n\n* Until 915 PM CST.\n\n* WHAT...A tornado was\nlocated near Katy.")


def test_bulletin_text_is_unwrapped():
    assert paragraphs(BULLETIN) == ["Tornado Warning for... Harris County in southeast Texas...",
                                    "WHAT: A tornado was located near Katy."]
    assert paragraphs(None) == []


def test_long_area_list_does_not_push_out_the_impacts(monkeypatch):
    shown = []
    monkeypatch.setattr(AlertPageLayer, "_column", lambda self, draw, box, title, blocks, color: shown.extend(blocks))
    data = alert(description="* WHAT...Flooding.\n\n* WHERE...Many counties.\n\n* IMPACTS...Rivers may rise.")
    AlertPageLayer(0, 0, 1824, 708, get_report=lambda: alert_report(data)).tick(0)
    assert shown == ["WHAT: Flooding.", "IMPACTS: Rivers may rise.", "WHERE: Many counties."]


@pytest.mark.parametrize("size", [(810, 314), (1824, 708), (3648, 1416)])
@pytest.mark.parametrize("text", ["", BULLETIN, BULLETIN * 30])
def test_alert_page_paints(size, text):
    data = alert(description=text, instruction=text)
    layer = AlertPageLayer(0, 0, *size, get_report=lambda: alert_report(data), scale=size[0] / 1824)
    layer.tick(0)
    from pws import theme
    assert layer.surface.getpixel((size[0] // 2, 8))[:3] == theme.alert_level_color(normalize.ALERT_LEVEL_ALERT)[:3]
