# pws/music.py
"""
Background music bed: plays every track in the music folder, in shuffled
order, as one continuous stream.

A feeder thread decodes each track in turn with its own short-lived ffmpeg
(to raw 16-bit stereo PCM at the stream's sample rate) and writes the samples
into a named pipe that the main streaming ffmpeg reads as a single, endless
``s16le`` input. Because every track is normalised to the same format before
it reaches the stream, folders with mixed formats / sample rates play
back-to-back without the glitches the concat demuxer has at boundaries.

After every pass the folder is rescanned and reshuffled, so tracks added or
removed while the station runs are picked up without a restart.

Generic music is whatever sits in the music folder itself or its ``generic``
subfolder. With WeatherAware Music on, tracks come from the subfolder for the
current conditions instead (``rain``, ``snow``, ...), falling back to the
generic ones when that has none, and a change in the weather fades the current
track out.

The same pipe carries the weather alert sound: ``interrupt()`` stops the music
mid-track, plays the sound, stays silent, then picks the track up again. So
the feeder runs, silently, even on a channel with no music.
"""
from __future__ import annotations

import atexit
import errno
import os
import random
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Optional

import numpy as np

AUDIO_EXTS = {".mp3", ".m4a", ".aac", ".wav", ".flac", ".ogg", ".oga"}

# Writes of <= PIPE_BUF (4096 on Linux) to a pipe are atomic, and 4096 is a
# multiple of one stereo s16 frame (4 bytes), so a reader that disappears
# mid-stream never leaves the next reader starting half-way through a sample.
_CHUNK = 4096
_LEAD = 2.0

#: A new condition must last this long before the music follows it, so a
#: passing shower or a forecast wavering between two states doesn't cut tracks.
_SETTLE_SEC = 300.0
_FADE_SEC = 3.0
#: Fade-in when the music returns after an alert.
_RESUME_SEC = 1.5

#: normalize.icon_key() value -> music subfolder.
CONDITION_FOLDERS = {
    "clear-day": "clear", "clear-night": "clear",
    "partly-cloudy-day": "cloudy", "partly-cloudy-night": "cloudy", "cloudy": "cloudy",
    "rain": "rain", "thunderstorm": "thunderstorm", "snow": "snow",
    "fog": "fog", "wind": "wind",
}


def alert_sound(sample_rate: int = 48000) -> bytes:
    """
    The alert chime as stereo s16le: three quick rising pairs of bell notes.
    Deliberately nothing like the EAS, NOAA Weather Radio or phone alert
    tones, which are illegal to use for anything but a real activation.
    """
    out = np.zeros(int(sample_rate * 3.4))
    for i in range(3):
        for offset, pitch in ((0.0, 587.33), (0.22, 783.99)):
            t = np.arange(int(sample_rate * 1.1)) / sample_rate
            note = sum(level * np.sin(2 * np.pi * pitch * n * t) * np.exp(-t * decay)
                       for n, level, decay in ((1, 1.0, 4.0), (2, 0.45, 6.0), (3, 0.2, 9.0)))
            note *= np.minimum(1.0, t / 0.005)      # no click at the start
            at = int(sample_rate * (i * 0.85 + offset))
            out[at:at + len(note)] += note[:len(out) - at]
    out *= np.minimum(1.0, np.arange(len(out))[::-1] / (sample_rate * 0.05))
    mono = (out / np.abs(out).max() * 0.6 * 32767).astype("<i2")
    return np.repeat(mono, 2).tobytes()


def _audio_files(directory: Path) -> list[Path]:
    try:
        return [
            p for p in sorted(directory.iterdir())
            if p.is_file() and p.suffix.lower() in AUDIO_EXTS
        ]
    except OSError:
        return []


def scan_tracks(directory: Path, condition: Optional[str] = None) -> list[Path]:
    """
    Tracks for a condition folder if it has any, else the generic ones. A file
    present both loose and in ``generic`` (left by an upgrade) counts once.
    """
    if condition:
        matched = _audio_files(directory / condition)
        if matched:
            return matched
    generic = {p.name: p for p in _audio_files(directory)}
    generic.update((p.name, p) for p in _audio_files(directory / "generic"))
    return list(generic.values())


class MusicFeeder:
    def __init__(self, directory: Path, fifo_path: Path, sample_rate: int = 48000,
                 get_icon: Optional[Callable[[], Optional[str]]] = None, volume: float = 1.0):
        self.directory = directory
        # Applied here rather than by the streaming ffmpeg, so the alert sound
        # is as loud on a quiet channel as on any other. 0 = no music at all.
        self.volume = max(0.0, min(1.0, float(volume)))
        self._sound = alert_sound(int(sample_rate))
        self._sound_due = threading.Event()
        self._quiet_until = 0.0     # monotonic time music may be heard again
        self._fade_in = 0           # bytes of fade-in left after an interruption
        self._reported_empty = False
        # WeatherAware Music: returns the current condition's icon key, or
        # None while unknown. Not given = generic music only.
        self.get_icon = get_icon
        self._condition: Optional[str] = None
        self._pending: tuple[Optional[str], float] = (None, 0.0)
        self._playlist: set[Path] = set()
        self.fifo_path = fifo_path
        self.sample_rate = int(sample_rate)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._decoder: subprocess.Popen | None = None
        self._last_track: Path | None = None
        self._changed = False       # the last track was cut for the weather
        # Real-time pacing: audio is written no further than _LEAD seconds
        # ahead of the wall clock, measured from when the current reader
        # connected. Without this ffmpeg slurps the pipe as fast as it can and
        # the audio timeline races ahead of the video; the small lead absorbs
        # the brief gap while the next track's decoder starts, so the music
        # never drifts behind either.
        self._bytes_per_sec = self.sample_rate * 4
        self._clock_start = 0.0
        self._bytes_sent = 0

    # ------------------------------------------------------------------ setup

    def start(self) -> None:
        if self.fifo_path.exists():
            self.fifo_path.unlink()
        os.mkfifo(self.fifo_path, 0o600)
        atexit.register(self.stop)
        self._thread = threading.Thread(target=self._run, name="music-feeder", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._kill_decoder()
        try:
            self.fifo_path.unlink()
        except OSError:
            pass

    # ----------------------------------------------------------- alert sound

    def interrupt(self, seconds: float) -> float:
        """
        Stop the music, play the alert sound, and keep quiet until ``seconds``
        after it starts. Returns how long until viewers hear it: the audio
        already in the pipe plays out first.
        """
        ahead = self._bytes_sent / self._bytes_per_sec - (time.monotonic() - self._clock_start)
        delay = max(0.0, min(_LEAD + 0.5, ahead))
        self._quiet_until = time.monotonic() + delay + float(seconds)
        self._sound_due.set()
        return delay

    def _interlude(self, fd: int) -> None:
        """If an alert is due, write its sound and the silence after it."""
        if not self._sound_due.is_set():
            return
        while not self._stop.is_set():
            if self._sound_due.is_set():
                self._sound_due.clear()
                sound = self._sound
                for at in range(0, len(sound), _CHUNK):
                    self._write(fd, sound[at:at + _CHUNK].ljust(_CHUNK, b"\0"))
            ahead = self._bytes_sent / self._bytes_per_sec - (time.monotonic() - self._clock_start)
            if time.monotonic() + ahead >= self._quiet_until:
                break
            self._write(fd, bytes(_CHUNK))
        self._fade_in = int(_RESUME_SEC * self._bytes_per_sec)

    def _write(self, fd: int, data: bytes) -> None:
        self._pace()
        os.write(fd, data)
        self._bytes_sent += len(data)

    def _music_gain(self) -> float:
        """Volume for the next chunk, rising again after an interruption."""
        if self._fade_in <= 0:
            return self.volume
        self._fade_in -= _CHUNK
        return self.volume * (1.0 - self._fade_in / (_RESUME_SEC * self._bytes_per_sec))

    # --------------------------------------------------------------- playback

    def _follow_weather(self, now: Optional[float] = None) -> bool:
        """Track the current condition; True when the music should change."""
        if self.get_icon is None:
            return False
        now = time.monotonic() if now is None else now
        try:
            wanted = CONDITION_FOLDERS.get(self.get_icon() or "")
        except Exception:
            wanted = None
        if wanted is None or wanted == self._condition:
            self._pending = (None, 0.0)     # unknown: stay with what's playing
            return False
        if self._condition is not None:
            if self._pending[0] != wanted:
                self._pending = (wanted, now)
            if now - self._pending[1] < _SETTLE_SEC:
                return False
        print(f"[music] weather is now '{wanted}'", flush=True)
        self._condition, self._pending = wanted, (None, 0.0)
        # Two conditions can share the generic tracks: nothing to change then.
        return set(scan_tracks(self.directory, wanted)) != self._playlist

    def _next_pass(self) -> list[Path]:
        self._follow_weather()
        tracks = scan_tracks(self.directory, self._condition)
        self._playlist = set(tracks)
        random.shuffle(tracks)
        # Don't play the same song twice in a row across a reshuffle.
        if len(tracks) > 1 and tracks[0] == self._last_track:
            tracks.append(tracks.pop(0))
        return tracks

    def _run(self) -> None:
        fd: int | None = None
        while not self._stop.is_set():
            if fd is None:
                fd = self._open_writer()
                if fd is None:
                    return
            tracks = self._next_pass() if self.volume > 0 else []
            if not tracks:
                if self.volume > 0 and not self._reported_empty:
                    self._reported_empty = True
                    print(f"[music] no audio files in {self.directory}; "
                          f"checking again every 30s", flush=True)
                fd = self._silence(30, fd)
                continue
            self._reported_empty = False
            played_any = False
            for track in tracks:
                if self._stop.is_set() or self._follow_weather():
                    played_any = True       # not a failure: start a new pass
                    break
                if fd is None:
                    fd = self._open_writer()
                    if fd is None:
                        return
                ok, fd = self._play(track, fd)
                played_any = played_any or ok
                if self._changed:
                    break
            if not played_any:
                # Every file failed to decode; don't spin.
                fd = self._silence(10, fd)
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    def _open_writer(self) -> int | None:
        # Blocks until the streaming ffmpeg opens the pipe for reading.
        while not self._stop.is_set():
            try:
                fd = os.open(self.fifo_path, os.O_WRONLY)
                self._clock_start = time.monotonic()
                self._bytes_sent = 0
                return fd
            except OSError as exc:
                if exc.errno == errno.EINTR:
                    continue
                print(f"[music] could not open {self.fifo_path}: {exc}", flush=True)
                return None
        return None

    def _play(self, track: Path, fd: int) -> tuple[bool, int | None]:
        """Decode one track into the pipe. Returns (played_ok, fd_to_keep_using)."""
        print(f"[music] now playing '{track.name}'", flush=True)
        self._last_track = track
        self._changed = False
        fade = 0        # bytes of fade-out written so far, once it has begun
        fade_len = int(_FADE_SEC * self._bytes_per_sec)
        next_check = 0.0
        cmd = [
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
            "-i", str(track), "-vn", "-sn", "-dn",
            "-f", "s16le", "-acodec", "pcm_s16le",
            "-ar", str(self.sample_rate), "-ac", "2", "pipe:1",
        ]
        try:
            self._decoder = subprocess.Popen(cmd, stdout=subprocess.PIPE)
        except OSError as exc:
            print(f"[music] could not start decoder for '{track.name}': {exc}", flush=True)
            return False, fd

        wrote = 0
        pending = b""
        try:
            assert self._decoder.stdout is not None
            while not self._stop.is_set():
                data = self._decoder.stdout.read(_CHUNK)
                if not data:
                    break
                pending += data
                while len(pending) >= _CHUNK and fade < fade_len:
                    self._interlude(fd)
                    chunk = pending[:_CHUNK]
                    if not self._changed and time.monotonic() >= next_check:
                        next_check = time.monotonic() + 5.0
                        self._changed = self._follow_weather()
                    gain = self._music_gain()
                    if self._changed:
                        gain *= 1.0 - fade / fade_len
                        fade += _CHUNK
                    if gain != 1.0:
                        chunk = (np.frombuffer(chunk, "<i2") * gain).astype("<i2").tobytes()
                    self._write(fd, chunk)
                    pending = pending[_CHUNK:]
                    wrote += _CHUNK
                if fade >= fade_len:
                    return True, fd
            # Flush the tail, trimmed to whole stereo frames.
            tail = 0 if self._changed else len(pending) - (len(pending) % 4)
            if tail:
                chunk = np.frombuffer(pending[:tail], "<i2") * self._music_gain()
                self._write(fd, chunk.astype("<i2").tobytes())
                wrote += tail
        except (BrokenPipeError, OSError) as exc:
            if isinstance(exc, BrokenPipeError) or getattr(exc, "errno", None) == errno.EPIPE:
                # The streaming ffmpeg went away (it restarts on output
                # errors). Reopen the pipe for its replacement and carry on
                # with the next track.
                print("[music] stream restarted; resuming with the next track", flush=True)
                self._kill_decoder()
                try:
                    os.close(fd)
                except OSError:
                    pass
                return wrote > 0, None
            raise
        finally:
            self._kill_decoder()

        if wrote == 0:
            print(f"[music] skipped '{track.name}' (could not be decoded)", flush=True)
            return False, fd
        return True, fd

    def _silence(self, seconds: float, fd: int | None) -> int | None:
        """
        Feed silence while there is nothing to play. The streaming ffmpeg waits
        for this input, so leaving the pipe idle would freeze the video too.
        Returns the fd to keep using, or None once the reader has gone.
        """
        if fd is None:
            return None
        chunk = bytes(_CHUNK)
        try:
            for _ in range(int(seconds * self._bytes_per_sec) // _CHUNK):
                if self._stop.is_set():
                    break
                self._interlude(fd)
                self._write(fd, chunk)
        except OSError:
            try:
                os.close(fd)
            except OSError:
                pass
            return None
        return fd

    def _pace(self) -> None:
        ahead = (self._bytes_sent / self._bytes_per_sec) - (time.monotonic() - self._clock_start)
        if ahead > _LEAD:
            self._stop.wait(ahead - _LEAD)

    def _kill_decoder(self) -> None:
        proc = self._decoder
        self._decoder = None
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=2)
        except Exception:
            pass
        try:
            if proc.stdout:
                proc.stdout.close()
        except Exception:
            pass


def start_music(directory: Path, sample_rate: int = 48000,
                get_icon: Optional[Callable[[], Optional[str]]] = None,
                volume: float = 1.0) -> MusicFeeder | None:
    """Create the pipe and start its feeder; None where pipes don't exist."""
    if not hasattr(os, "mkfifo"):
        return None
    key = os.environ.get("PWS_PLUGIN_KEY", "pws")
    station = os.environ.get("PWS_STATION_INDEX", "1")
    fifo = Path(tempfile.gettempdir()) / f"{key}_station{station}_{os.getpid()}_music.pcm"
    feeder = MusicFeeder(directory, fifo, sample_rate, get_icon, volume)
    try:
        feeder.start()
    except OSError as exc:
        print(f"[music] could not create music pipe {fifo}: {exc}", flush=True)
        return None
    return feeder
