"""
verify_release.py
-----------------
Run this LAST, after version.json has been pushed to GitHub:

    python verify_release.py

It does what a real user's AuraReader does, from the outside, and tells you in
plain words whether an update will work for people on EVERY older version:

  1. reads version.json from the same address the program reads (and the
     second address it falls back to),
  2. checks it says the version you just built, and has every field,
  3. downloads the installer from installer_url (exactly as the program does),
     checks it is a Windows program of a sensible size and that its SHA-256
     equals installer_sha256,
  4. checks that every older release (1.0, 1.0.1, 1.0.2, 1.0.3 and anything
     in OLDER_VERSIONS below) will be offered this update, and this version
     will not be offered it again.

Standard library only. Exit code 0 = everything fine.
"""
import hashlib
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
VERSION_URLS = (
    "https://raw.githubusercontent.com/IndranilKesh/AuraReader/main/version.json",
    "https://github.com/IndranilKesh/AuraReader/raw/main/version.json",
)
OLDER_VERSIONS = ["1.0", "1.0.1", "1.0.2", "1.0.3"]
TRUSTED = ("github.com", "githubusercontent.com")


def parse_version(text) -> tuple:
    """The same rule the program uses (update_checker._parse_version)."""
    parts = [int(p) for p in re.findall(r"\d+", str(text or ""))] or [0]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def fetch(url: str, timeout: int = 30):
    req = urllib.request.Request(f"{url}?t={int(time.time())}" if "version.json" in url else url,
                                 headers={"Cache-Control": "no-cache", "User-Agent": "AuraReader-Verify"})
    return urllib.request.urlopen(req, timeout=timeout)


def main() -> int:
    problems, notes = [], []

    def ok(msg): print("  OK    " + msg)
    def bad(msg): print("  FAIL  " + msg); problems.append(msg)

    with open(os.path.join(HERE, "gui.py"), encoding="utf-8") as f:
        built = re.search(r'^APP_VERSION\s*=\s*"([^"]+)"', f.read(), re.M).group(1)
    print(f"Checking the published update for version {built}\n")

    info = None
    for url in VERSION_URLS:
        try:
            with fetch(url) as resp:
                data = json.loads(resp.read().decode("utf-8-sig"))
            ok(f"version.json can be read from {url}")
            info = info or data
        except Exception as ex:
            bad(f"version.json could NOT be read from {url} ({ex})")
    if info is None:
        print("\nNothing more can be checked. Is version.json pushed to the main branch of IndranilKesh/AuraReader?")
        return 1

    for key in ("latest_version", "download_url", "installer_url", "installer_sha256", "release_notes"):
        if info.get(key):
            ok(f"field {key} is present")
        else:
            bad(f"field {key} is missing or empty")
    if parse_version(info.get("latest_version")) == parse_version(built):
        ok(f"latest_version ({info.get('latest_version')}) is the version you built")
    else:
        bad(f"latest_version is {info.get('latest_version')} but you built {built} - did you push the new version.json?")

    sha = (info.get("installer_sha256") or "").lower()
    if not re.fullmatch(r"[0-9a-f]{64}", sha):
        bad("installer_sha256 is not 64 hexadecimal characters")
    url = info.get("installer_url") or ""
    host = re.sub(r"^https://([^/]+)/.*$", r"\1", url).lower() if url.startswith("https://") else ""
    if not any(host == h or host.endswith("." + h) for h in TRUSTED):
        bad(f"installer_url is not an https GitHub address: {url}")
    else:
        print("\n  Downloading the installer the way the program does (this can take a minute)...")
        dest = os.path.join(tempfile.gettempdir(), "AuraReader-verify.exe")
        try:
            h = hashlib.sha256()
            size = 0
            with fetch(url, timeout=60) as resp, open(dest, "wb") as out:
                final = resp.geturl()
                if not any(re.match(rf"https://([^/]*\.)?{re.escape(t)}/", final) for t in TRUSTED):
                    bad(f"the download was redirected to an untrusted address: {final}")
                head = b""
                while True:
                    chunk = resp.read(1024 * 1024)
                    if not chunk:
                        break
                    if not head:
                        head = chunk[:2]
                    out.write(chunk); h.update(chunk); size += len(chunk)
            ok(f"installer downloaded ({size / 1048576:.1f} MB)")
            if head == b"MZ":
                ok("it is a Windows program")
            else:
                bad("the downloaded file is not a Windows program (is the release asset really AuraReader-Setup.exe?)")
            if size < 20 * 1024 * 1024:
                bad("the installer is smaller than 20 MB - the build is probably broken")
            if h.hexdigest() == sha:
                ok("SHA-256 matches installer_sha256 - the automatic update will accept it")
            else:
                bad(f"SHA-256 DOES NOT MATCH. version.json says {sha}, the download is {h.hexdigest()}. "
                    "Rebuild the installer and upload it again (--clobber), run update_version_json.py again and push.")
            try:
                os.remove(dest)
            except OSError:
                pass
        except urllib.error.HTTPError as ex:
            bad(f"installer could not be downloaded: HTTP {ex.code}. Does the release tag exist and have AuraReader-Setup.exe attached?")
        except Exception as ex:
            bad(f"installer could not be downloaded: {ex}")

    print()
    latest = parse_version(info.get("latest_version"))
    for old in OLDER_VERSIONS:
        if parse_version(old) < latest:
            ok(f"people on {old} will be offered the update")
        else:
            bad(f"people on {old} would NOT be offered the update")
    if parse_version(built) > latest:
        bad("the version you built is newer than latest_version in version.json")
    elif not parse_version(built) < latest:
        ok(f"people on {built} will not be offered the same update again")

    print()
    if problems:
        print(f"{len(problems)} problem(s) found - fix them before telling anyone to update.")
        return 1
    print("Everything checks out. People on any older version can update.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
