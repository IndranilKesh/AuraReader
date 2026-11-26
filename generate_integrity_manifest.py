"""
generate_integrity_manifest.py
--------------------------------
Run this ONCE, by hand, after finalizing help.html and license.html,
and after recording/placing your audio-*.wav clips - and BEFORE
running PyInstaller - to (re)write integrity.py's MANIFEST with the
current, correct SHA-256 hash of each file.

If you edit help.html or license.html later, or record/replace any
audio-*.wav clip, re-run this script again before rebuilding -
otherwise AuraReader will treat your own legitimate updated file as
tampered and refuse to open/play it (see integrity.py's verify()).

Usage (from this folder):
    python generate_integrity_manifest.py

This only touches the MANIFEST = { ... } block inside integrity.py,
between the "BEGIN GENERATED MANIFEST" / "END GENERATED MANIFEST"
marker comments - everything else in that file (the docstrings,
verify(), _sha256_of()) is left completely untouched.
"""

import glob
import hashlib
import os
import re

_HERE = os.path.dirname(os.path.abspath(__file__))
_INTEGRITY_PY = os.path.join(_HERE, "integrity.py")

# help.html and license.html are always tracked (required - see
# main.spec, which fails the build outright if either is missing).
# Every audio-*.wav clip actually present gets tracked too, whichever
# ones you've recorded so far - same "include whatever exists" pattern
# main.spec itself already uses for these clips.
_ALWAYS_TRACKED = ["help.html", "license.html"]


def _sha256_of(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def main():
    filenames = list(_ALWAYS_TRACKED)
    wav_paths = sorted(glob.glob(os.path.join(_HERE, "audio-*.wav")))
    for wav_path in wav_paths:
        filenames.append(os.path.basename(wav_path))

    manifest_lines = ["MANIFEST = {"]
    missing = []
    for filename in filenames:
        full_path = os.path.join(_HERE, filename)
        if not os.path.isfile(full_path):
            missing.append(filename)
            continue
        digest = _sha256_of(full_path)
        manifest_lines.append(f'    "{filename}": "{digest}",')
    manifest_lines.append("}")
    new_manifest_block = "\n".join(manifest_lines)

    if missing:
        print("WARNING: these tracked files are missing and were skipped:")
        for filename in missing:
            print(f"  - {filename}")
        print()

    if not wav_paths:
        # NOT an error - a build with no recorded clips yet is a valid
        # state (Voice Mode's spoken NVDA percentage announcements
        # still work fine without any clips - see gui.py's start_ocr).
        # But integrity.verify() fails CLOSED for any filename with no
        # MANIFEST entry (see that module's own docstring on why), so
        # every audio-*.wav clip AuraReader might otherwise find at
        # runtime will be silently treated as untrusted/unavailable
        # until it's actually been through this script once - printed
        # loudly here specifically because that failure mode is
        # otherwise completely silent (no error dialog, the clips just
        # never play), which is exactly what happened before this
        # warning existed.
        print(
            "NOTE: no audio-*.wav files were found in this folder, so none "
            "were added to the manifest. If you HAVE recorded clips and "
            "expected them to be picked up here, double-check they're "
            "named exactly \"audio-<event>.wav\" (see audio_announcer.py's "
            "EVENT_FILENAMES) and sitting directly in this same folder, "
            "then re-run this script.\n"
        )

    with open(_INTEGRITY_PY, "r", encoding="utf-8") as f:
        content = f.read()

    pattern = re.compile(
        r"(# BEGIN GENERATED MANIFEST\n).*?(\n# END GENERATED MANIFEST)",
        re.DOTALL,
    )
    if not pattern.search(content):
        raise SystemExit(
            "Could not find the BEGIN/END GENERATED MANIFEST markers in "
            "integrity.py - has that file been edited/renamed? Restore "
            "those marker comments (see integrity.py) and try again."
        )

    new_content = pattern.sub(
        lambda m: m.group(1) + new_manifest_block + m.group(2), content
    )
    with open(_INTEGRITY_PY, "w", encoding="utf-8") as f:
        f.write(new_content)

    tracked = [f for f in filenames if f not in missing]
    print(f"Updated integrity.py with hashes for {len(tracked)} file(s):")
    for filename in tracked:
        print(f"  - {filename}")


if __name__ == "__main__":
    main()
