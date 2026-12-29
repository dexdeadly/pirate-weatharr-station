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

AUDIO_EXTS = {".mp3", ".m4a", ".aac", ".wav", ".flac", ".ogg", ".oga"}

# Writes of <= PIPE_BUF (4096 on Linux) to a pipe are atomic, and 4096 is a
# multiple of one stereo s16 frame (4 bytes), so a reader that disappears
# mid-stream never leaves the next reader starting half-way through a sample.
_CHUNK = 4096
_LEAD = 2.0


def scan_tracks(directory: Path) -> list[Path]:
    try:
        return [
            p for p in sorted(directory.iterdir())
            if p.is_file() and p.suffix.lower() in AUDIO_EXTS
        ]
    except OSError:
        return []


class MusicFeeder:
    def __init__(self, directory: Path, fifo_path: Path, sample_rate: int = 48000):
        self.directory = directory
        self.fifo_path = fifo_path
        self.sample_rate = int(sample_rate)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._decoder: subprocess.Popen | None = None
        self._last_track: Path | None = None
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

    # --------------------------------------------------------------- playback

    def _next_pass(self) -> list[Path]:
        tracks = scan_tracks(self.directory)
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
            tracks = self._next_pass()
            if not tracks:
                print(f"[music] no audio files left in {self.directory}; "
                      f"checking again in 30s", flush=True)
                fd = self._silence(30, fd)
                continue
            played_any = False
            for track in tracks:
                if self._stop.is_set():
                    break
                if fd is None:
                    fd = self._open_writer()
                    if fd is None:
                        return
                ok, fd = self._play(track, fd)
                played_any = played_any or ok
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
                while len(pending) >= _CHUNK:
                    self._pace()
                    os.write(fd, pending[:_CHUNK])
                    self._bytes_sent += _CHUNK
                    pending = pending[_CHUNK:]
                    wrote += _CHUNK
            # Flush the tail, trimmed to whole stereo frames.
            tail = len(pending) - (len(pending) % 4)
            if tail:
                self._pace()
                os.write(fd, pending[:tail])
                self._bytes_sent += tail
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
                self._pace()
                os.write(fd, chunk)
                self._bytes_sent += _CHUNK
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


def start_music(directory: Path, sample_rate: int = 48000) -> str | None:
    """Create the pipe, start the feeder and return the pipe path (or None)."""
    if not hasattr(os, "mkfifo"):
        return None
    key = os.environ.get("PWS_PLUGIN_KEY", "pws")
    station = os.environ.get("PWS_STATION_INDEX", "1")
    fifo = Path(tempfile.gettempdir()) / f"{key}_station{station}_{os.getpid()}_music.pcm"
    feeder = MusicFeeder(directory, fifo, sample_rate)
    try:
        feeder.start()
    except OSError as exc:
        print(f"[music] could not create music pipe {fifo}: {exc}", flush=True)
        return None
    return str(fifo)
