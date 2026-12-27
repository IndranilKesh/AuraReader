"""
beep_player.py
--------------
The "Beep Mode" progress report (AuraReader 1.2): a soft, short beep that
repeats while AuraReader is waiting for the FIRST page of a document to be
processed. It stops the moment the first page appears.

Design notes
- Standard library only (winsound, wave, math, struct, threading), so nothing
  new has to be installed or bundled.
- The beep is generated in memory as a small WAV: a pure sine tone with a
  gentle fade-in and fade-out and a low volume, so it is soft and has no
  clicks. No sound file is needed.
- winsound cannot play a memory sound asynchronously, so the beep is played
  from AuraReader's OWN background thread (never the window thread). Each
  beep lasts about a tenth of a second, so stopping is practically instant.
- On a system without winsound (not Windows) every call is a harmless no-op.
- start() and stop() can be called any number of times, from any thread.
"""

import io
import math
import struct
import threading
import wave

try:
    import winsound
except ImportError:  # not Windows
    winsound = None

SAMPLE_RATE = 22050
BEEP_FREQUENCY_HZ = 660      # a calm, mid-low tone (not shrill)
BEEP_SECONDS = 0.14          # short
FADE_SECONDS = 0.035         # soft start and end, no clicks
BEEP_VOLUME = 0.22           # 0.0 - 1.0 of full scale: deliberately quiet
BEEP_INTERVAL_SECONDS = 2.0  # time from the start of one beep to the next

# The short "cue" beep that confirms the Grab Action Key was pressed (1.2):
# higher and shorter than the progress beep, so the two cannot be confused.
CUE_FREQUENCY_HZ = 1046
CUE_SECONDS = 0.08
CUE_FADE_SECONDS = 0.02
CUE_VOLUME = 0.25


def make_beep_wav(frequency=BEEP_FREQUENCY_HZ, seconds=BEEP_SECONDS,
                  fade=FADE_SECONDS, volume=BEEP_VOLUME, rate=SAMPLE_RATE) -> bytes:
    """Returns a complete mono 16-bit WAV file (as bytes) holding one soft beep."""
    total = int(rate * seconds)
    fade_n = max(1, int(rate * fade))
    peak = int(32767 * max(0.0, min(1.0, volume)))
    frames = bytearray()
    for i in range(total):
        # raised-cosine fade in and out
        if i < fade_n:
            env = 0.5 - 0.5 * math.cos(math.pi * i / fade_n)
        elif i >= total - fade_n:
            env = 0.5 - 0.5 * math.cos(math.pi * (total - 1 - i) / fade_n)
        else:
            env = 1.0
        sample = int(peak * env * math.sin(2 * math.pi * frequency * i / rate))
        frames += struct.pack("<h", sample)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))
    return buf.getvalue()


def _play_with_winsound(data: bytes) -> None:
    if winsound is None:
        return
    # Synchronous play from memory (async from memory is not supported by
    # winsound). This runs on our own thread and lasts ~0.14 s.
    winsound.PlaySound(data, winsound.SND_MEMORY)


class BeepPlayer:
    """Repeats one soft beep every `interval` seconds until stop() is called.

    `play` is the function that actually makes the sound (it receives the WAV
    bytes). It defaults to winsound; the tests give it a fake."""

    def __init__(self, play=None, interval=BEEP_INTERVAL_SECONDS):
        self._play = play or _play_with_winsound
        self._interval = interval
        self._wav = None
        self._cue_wav = None
        self._lock = threading.Lock()
        self._stop_event = None
        self._thread = None

    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        """Starts the repeating beep (the first beep sounds at once). Does
        nothing if it is already running."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            if self._wav is None:
                self._wav = make_beep_wav()
            stop_event = threading.Event()
            self._stop_event = stop_event
            self._thread = threading.Thread(
                target=self._run, args=(stop_event, self._wav),
                name="AuraReaderBeep", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        """Stops the repeating beep. Safe to call when it is not running."""
        with self._lock:
            if self._stop_event is not None:
                self._stop_event.set()
            self._stop_event = None
            self._thread = None

    def cue(self) -> None:
        """Plays ONE short confirmation beep (does not touch the repeating
        beep's state). Returns at once; the sound plays on its own thread."""
        with self._lock:
            if self._cue_wav is None:
                self._cue_wav = make_beep_wav(CUE_FREQUENCY_HZ, CUE_SECONDS, CUE_FADE_SECONDS, CUE_VOLUME)
            wav = self._cue_wav
        def _play_once():
            try:
                self._play(wav)
            except Exception:
                pass
        threading.Thread(target=_play_once, name="AuraReaderCue", daemon=True).start()

    def _run(self, stop_event, wav) -> None:
        while not stop_event.is_set():
            try:
                self._play(wav)
            except Exception:
                return  # sound not available - stay silent, never crash
            # wait for the next beep, but wake up at once if stopped
            if stop_event.wait(self._interval):
                return


# One shared player for the whole program, used by gui.py
_player = BeepPlayer()


def start() -> None:
    _player.start()


def stop() -> None:
    _player.stop()


def is_running() -> bool:
    return _player.is_running()


def cue() -> None:
    _player.cue()
