"""
audio_announcer.py
--------------------
Plays short, pre-recorded WAV audio clips for specific app events (the
initial "OCR in Progress" / "Please wait" sequence, and on-demand
"Document processed, N percent" progress check-ins) as an ADDITIONAL,
optional layer of feedback alongside NVDA's own speech (see
nvda_speech.py / MainFrame.announce()).

Uses the standard library's `winsound` module (Windows-only, no extra
dependency to install) - clips must be standard PCM .wav files;
winsound cannot play mp3 or other compressed formats.

Clips are looked for directly next to this file (or next to main.exe
once built - PyInstaller's main.spec bundles this same relative
layout) - NOT inside a separate "audio" subfolder. An earlier version
of this file expected clips inside such a subfolder, with plain names
like "ocr_in_progress.wav" - but a Windows filename can never contain
a "/" (it's a path separator, not a legal filename character), so
there was never a way to create a single file literally named
"audio/ocr_in_progress.wav" as such - only a real "audio" folder
containing a file named "ocr_in_progress.wav" inside it, which is
extra setup (create a folder, then a file inside it) that turned out
to be more friction than it's worth. Every clip's filename is instead
prefixed with "audio-" (e.g. "audio-ocr_in_progress.wav") and lives
right alongside this script/exe - one flat folder, no subfolder to
create. A missing clip is NOT an error: playing an event that hasn't
been recorded/placed yet is simply a silent no-op (or, in gui.py's
callers, a fallback to a spoken NVDA announcement instead) - see
EVENT_FILENAMES below for exactly which filename each event expects,
so new clips can be dropped in later, one at a time, without any code
change.

As a convenience fallback, a real "audio" subfolder placed next to
this script/exe (containing the same hyphen-prefixed filenames) is
ALSO checked if a clip isn't found in the flat location - see
AUDIO_SUBDIR / _path_for below. The flat layout is still the primary,
recommended one; the subfolder is only there so a clip dropped into an
"audio" folder by habit isn't silently ignored.
"""

import os
import threading
import time

import integrity

try:
    import winsound
    _WINSOUND_AVAILABLE = True
except ImportError:
    # winsound is Windows-only (stdlib) - on any other OS this feature
    # is simply unavailable; the rest of the app is otherwise unaffected,
    # and every function below degrades to a harmless no-op.
    _WINSOUND_AVAILABLE = False

AUDIO_DIR = os.path.dirname(os.path.abspath(__file__))

# Secondary, fallback location: a real "audio" subfolder next to this
# script/exe. The flat AUDIO_DIR layout above (see the module
# docstring) is the documented/primary one, but it's a very natural
# mistake to instead create an "audio" folder and drop clips in there
# - so rather than silently failing in that case, _path_for below also
# checks here (with the SAME filenames, e.g. "audio-ocr_in_progress.wav")
# before giving up. Whichever location actually has the file wins; no
# error either way if a clip is missing from both.
AUDIO_SUBDIR = os.path.join(AUDIO_DIR, "audio")

# Maps a short, stable event key (used throughout gui.py) to the exact
# .wav filename expected in AUDIO_DIR (see the module docstring above
# for why these are flat, hyphen-prefixed filenames rather than living
# in a subfolder). Keeping this table in one place means gui.py never
# needs to know the actual filenames, and a clip can be renamed/
# relocated by editing only this dict.
#
# The progress_N entries are milestone check-ins for the "hear the
# current percentage" shortcut (Ctrl+P) - N is the percentage ROUNDED
# DOWN to the nearest 10 (see gui.py's _progress_audio_key), so
# progress_30.wav covers anything from 30% up to (but not including)
# 40%. Record and drop in whichever of these you have ready; any not
# yet present are simply skipped in favour of gui.py's spoken fallback.
EVENT_FILENAMES = {
    "ocr_in_progress": "audio-ocr_in_progress.wav",
    "please_wait": "audio-please_wait.wav",
    "progress_0": "audio-progress_0.wav",
    "progress_10": "audio-progress_10.wav",
    "progress_20": "audio-progress_20.wav",
    "progress_30": "audio-progress_30.wav",
    "progress_40": "audio-progress_40.wav",
    "progress_50": "audio-progress_50.wav",
    "progress_60": "audio-progress_60.wav",
    "progress_70": "audio-progress_70.wav",
    "progress_80": "audio-progress_80.wav",
    "progress_90": "audio-progress_90.wav",
    "progress_100": "audio-progress_100.wav",
}

# Guards _generation below, which lets stop() (or a new
# play_once_then_repeat call) cancel a background thread that's still
# partway through its clip sequence - see play_once_then_repeat's own
# docstring for exactly why this is needed.
_lock = threading.Lock()
_generation = 0


def _path_for(event_key: str) -> str:
    """Resolves an event key to an actual file on disk, checking the
    primary flat AUDIO_DIR location first and the AUDIO_SUBDIR ("audio"
    subfolder) fallback second. Returns "" if the event key is unknown,
    or the flat-location path (even if it doesn't exist) if neither
    location has the file yet - is_available() is what actually checks
    existence; this just picks which path to report/use."""
    filename = EVENT_FILENAMES.get(event_key)
    if not filename:
        return ""
    flat_path = os.path.join(AUDIO_DIR, filename)
    if os.path.isfile(flat_path):
        return flat_path
    fallback_path = os.path.join(AUDIO_SUBDIR, filename)
    if os.path.isfile(fallback_path):
        return fallback_path
    return flat_path  # doesn't exist yet in either location


def is_available(event_key: str) -> bool:
    """Whether a specific event's audio clip is both playable at all
    (winsound present - i.e. this is Windows) and actually recorded/
    placed on disk yet, in either the flat AUDIO_DIR location or the
    AUDIO_SUBDIR fallback - AND passes integrity.verify() against the
    hash this build actually shipped with (see integrity.py's module
    docstring). A clip that fails verification is treated exactly like
    a missing one: is_available() returns False, and every playback
    function below (which all funnel through this one check) silently
    does nothing, same as if the clip had never been recorded at all -
    this is deliberate, so a tampered/corrupted clip degrades to
    AuraReader's existing, well-tested "clip not present yet" fallback
    behaviour (silence, or gui.py's spoken NVDA announcement instead)
    rather than needing any special-cased handling of its own.

    IMPORTANT for anyone building this app from source: a clip you've
    just recorded and placed will report as unavailable until you run
    generate_integrity_manifest.py (see that script) and rebuild - see
    integrity.py's own docstring for why this fails closed rather than
    trusting an unlisted file by default."""
    path = _path_for(event_key)
    filename = EVENT_FILENAMES.get(event_key, "")
    return (
        _WINSOUND_AVAILABLE
        and bool(path)
        and os.path.isfile(path)
        and integrity.verify(path, filename)
    )


def play_once(event_key: str) -> bool:
    """Plays a clip once, asynchronously (returns immediately, does
    not block the caller). Returns False - doing nothing further -
    if winsound isn't available on this OS, the event key is unknown,
    or that clip hasn't been recorded/placed yet; callers should have
    their own fallback (e.g. NVDA speech) ready regardless, never
    assume this succeeded."""
    if not is_available(event_key):
        return False
    with _lock:
        global _generation
        _generation += 1
    try:
        winsound.PlaySound(
            _path_for(event_key), winsound.SND_FILENAME | winsound.SND_ASYNC
        )
        return True
    except Exception:
        return False


def play_loop(event_key: str) -> bool:
    """Starts a clip looping continuously and asynchronously, until
    stop() is called (or another clip is played, which replaces it -
    winsound only ever plays one sound at a time per process). Same
    silent-no-op behaviour as play_once for any reason the clip can't
    be played."""
    if not is_available(event_key):
        return False
    with _lock:
        global _generation
        _generation += 1
    try:
        winsound.PlaySound(
            _path_for(event_key), winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_LOOP
        )
        return True
    except Exception:
        return False


def play_once_then_repeat(once_key: str, repeat_key: str, interval_seconds: float = 3.0) -> None:
    """Plays `once_key` to completion, THEN plays `repeat_key` once
    every `interval_seconds` (default 3 seconds) - e.g. "OCR in
    Progress" one time, followed by "Please wait" replayed every 3
    seconds - repeating until stop() is called (see gui.py's
    start_ocr/go_to_page: stop() is called the moment the first page
    of the document is actually displayed, which is what ends the
    automatic repeating).

    This deliberately plays `repeat_key` as a series of separate,
    spaced-out replays rather than one continuous winsound SND_LOOP -
    a continuous loop repeats back-to-back with no gap the instant one
    playthrough ends, which is a much more relentless, harder-to-tune-
    out experience than a clip that plays, then goes quiet for a few
    seconds, then plays again.

    Runs on a background thread throughout (both the initial blocking
    "once" clip AND the periodic "repeat" clip use BLOCKING
    winsound.PlaySound calls, not SND_ASYNC/SND_LOOP) - calling
    PlaySound again immediately, async, would replace whatever's
    currently playing in this process rather than queuing after it, so
    this way each clip is heard in full before the next wait begins.

    Cancellable at any point - during the initial "once" clip, during
    a "repeat" clip itself, or during the quiet interval between
    repeats - via the same generation-counter mechanism used
    throughout this module: stop() (or a newer play_once_then_repeat/
    play_once/play_loop call) bumps _generation, which this worker
    notices at the next check and exits without playing anything
    further. The interval wait is done in small increments (not one
    long time.sleep) specifically so a stop() call takes effect
    within a fraction of a second rather than up to the full
    interval_seconds."""
    if not _WINSOUND_AVAILABLE:
        return

    with _lock:
        global _generation
        _generation += 1
        my_generation = _generation

    def _still_current() -> bool:
        with _lock:
            return my_generation == _generation

    def _play_blocking(event_key: str) -> None:
        if not is_available(event_key):
            return
        path = _path_for(event_key)
        try:
            winsound.PlaySound(path, winsound.SND_FILENAME)
        except Exception:
            pass

    def worker():
        _play_blocking(once_key)
        if not _still_current():
            return  # stopped, or superseded, while the "once" clip was playing

        while _still_current():
            _play_blocking(repeat_key)
            # Wait interval_seconds in short increments, checking for
            # cancellation throughout, so stop() takes effect promptly
            # instead of only being noticed at the top of the next
            # full interval.
            waited = 0.0
            step = 0.1
            while waited < interval_seconds:
                if not _still_current():
                    return
                time.sleep(step)
                waited += step

    threading.Thread(target=worker, daemon=True).start()


def stop() -> None:
    """Stops whatever is currently playing (a loop, a one-shot, or a
    pending play_once_then_repeat sequence at any point in its
    once-clip / repeat-clip / wait-interval cycle) via this module.
    Always safe to call even if nothing is playing."""
    if not _WINSOUND_AVAILABLE:
        return
    with _lock:
        global _generation
        _generation += 1
    try:
        winsound.PlaySound(None, winsound.SND_PURGE)
    except Exception:
        pass
