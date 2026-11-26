"""
diagnose_audio.py
-------------------
Dev-only diagnostic tool - NOT part of the shipped app, not bundled by
main.spec, not something an end user ever needs. Run this directly
from whichever folder you're troubleshooting (either your SOURCE
folder, or copied into dist\\main\\_internal alongside the built
audio_announcer.py/integrity.py, to test the actual built/bundled
files) to find out EXACTLY why a given audio clip isn't playing -
"the audio doesn't play" can mean several different, very different
underlying problems, and this checks each one explicitly instead of
you having to guess:

    1. Is the file present on disk at all, at the path
       audio_announcer.py actually looks in?
    2. Does integrity.py's MANIFEST have an entry for it at all? (If
       not, generate_integrity_manifest.py hasn't been run against
       this exact file yet - see that script.)
    3. Does the file's CURRENT hash match what's in MANIFEST? (If not,
       the file has changed since the manifest was last generated -
       usually means the WAV file was re-recorded/replaced without
       re-running generate_integrity_manifest.py afterward.)
    4. Does audio_announcer.is_available() agree with all of the
       above? (Should always match 1-3 combined - if this DISAGREES
       with them, that's itself informative.)
    5. Does winsound actually accept and play the file without
       raising an exception? (Catches the "file exists, hash matches,
       but it's not a format winsound can play" case - winsound only
       plays standard PCM .wav; a compressed/ADPCM/MP3-renamed-to-.wav
       file will fail here specifically, silently, in the real app,
       since every real playback call wraps winsound in a bare
       try/except Exception.)

Usage (from this folder):
    python diagnose_audio.py
"""

import os
import sys

import audio_announcer
import integrity

try:
    import winsound
    _WINSOUND_OK = True
except ImportError:
    _WINSOUND_OK = False


def check_one(event_key: str) -> None:
    filename = audio_announcer.EVENT_FILENAMES.get(event_key, "<unknown event key>")
    path = audio_announcer._path_for(event_key)

    print(f"--- {event_key} ({filename}) ---")
    print(f"  Resolved path: {path}")

    exists = os.path.isfile(path)
    print(f"  1. File exists on disk:        {'YES' if exists else 'NO'}")
    if not exists:
        print("     -> Not recorded/placed yet, or in the wrong folder.")
        print()
        return

    in_manifest = filename in integrity.MANIFEST
    print(f"  2. Has a MANIFEST entry:       {'YES' if in_manifest else 'NO'}")
    if not in_manifest:
        print("     -> Run generate_integrity_manifest.py in the folder")
        print("        this file actually lives in, then rebuild.")
        print()
        return

    hash_ok = integrity.verify(path, filename)
    print(f"  3. Hash matches MANIFEST:      {'YES' if hash_ok else 'NO'}")
    if not hash_ok:
        print("     -> The file changed since the manifest was generated -")
        print("        re-run generate_integrity_manifest.py, then rebuild.")
        print()
        return

    available = audio_announcer.is_available(event_key)
    print(f"  4. is_available() agrees:      {'YES' if available else 'NO (unexpected!)'}")

    if not _WINSOUND_OK:
        print("  5. winsound module:            NOT AVAILABLE (not Windows)")
        print()
        return

    print("  5. Attempting an actual test playback (should audibly play now)...")
    try:
        winsound.PlaySound(path, winsound.SND_FILENAME)
        print("     -> Played with no error. If you did NOT hear anything,")
        print("        the file is likely silent, corrupted, or an")
        print("        unsupported WAV variant winsound accepted without")
        print("        erroring but couldn't actually render.")
    except Exception as ex:
        print(f"     -> FAILED: {ex}")
        print("        winsound can only play standard PCM .wav files -")
        print("        this is almost always a compressed/non-PCM WAV,")
        print("        or an MP3 that was simply renamed to .wav.")
    print()


def main():
    print(f"winsound available on this system: {'YES' if _WINSOUND_OK else 'NO (not Windows)'}")
    print()
    for event_key in ("ocr_in_progress", "please_wait"):
        check_one(event_key)


if __name__ == "__main__":
    main()
