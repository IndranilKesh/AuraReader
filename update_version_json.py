"""
update_version_json.py
----------------------
Run this on your build machine AFTER building the installer and BEFORE
publishing the GitHub release. It writes version.json for you:

    python update_version_json.py "What is new in this version"

It reads the version from gui.py (APP_VERSION), the SHA-256 of
Output\\AuraReader-Setup.exe, and fills in the download links the in-app
updater needs. The notes are optional; without them the notes already in
version.json are kept.
"""
import hashlib
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
INSTALLER = os.path.join(HERE, "Output", "AuraReader-Setup.exe")
INSTALLER_URL = "https://github.com/IndranilKesh/AuraReader/releases/latest/download/AuraReader-Setup.exe"


def main():
    with open(os.path.join(HERE, "gui.py"), encoding="utf-8") as f:
        version = re.search(r'^APP_VERSION\s*=\s*"([^"]+)"', f.read(), re.M).group(1)

    iss = open(os.path.join(HERE, "AuraReader.iss"), encoding="utf-8").read()
    iss_version = re.search(r'#define MyAppVersion "([^"]+)"', iss).group(1)
    if iss_version != version:
        sys.exit(f"STOP: gui.py says {version} but AuraReader.iss says {iss_version}. Make them the same, rebuild, and run this again.")

    if not os.path.isfile(INSTALLER):
        sys.exit(f"STOP: {INSTALLER} was not found. Build the installer first.")
    sha = hashlib.sha256()
    with open(INSTALLER, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            sha.update(chunk)

    path = os.path.join(HERE, "version.json")
    try:
        data = json.load(open(path, encoding="utf-8"))
    except Exception:
        data = {}
    notes = sys.argv[1].strip() if len(sys.argv) > 1 and sys.argv[1].strip() else data.get("release_notes", "")
    data = {
        "latest_version": version,
        "download_url": INSTALLER_URL,       # older copies simply open this link
        "installer_url": INSTALLER_URL,
        "installer_sha256": sha.hexdigest(),
        "installer_size": os.path.getsize(INSTALLER),   # bytes; lets the progress window show a percentage
        "release_notes": notes,
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    print(f"version.json written: version {version}, sha256 {sha.hexdigest()}")


if __name__ == "__main__":
    main()
