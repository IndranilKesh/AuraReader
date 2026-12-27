"""
update_version_json.py
----------------------
Writes version.json - the small file every copy of AuraReader reads to learn
that a newer version exists. Run it AFTER the GitHub Release exists (see
RELEASE_COMMANDS.html for the exact order) and BEFORE pushing version.json:

    python update_version_json.py "What is new in this version"

It reads the version from gui.py (APP_VERSION) and refuses to continue unless
EVERYTHING that carries a version number agrees (gui.py, AuraReader.iss,
version_info.txt), the help/licence/audio checksums in integrity.py match the
files, and the installer in Output\\ is really the one built from the current
program (newer than dist\\main\\main.exe). Then it records the SHA-256 of
Output\\AuraReader-Setup.exe and the link to THAT release's installer.

The release notes are required: they are shown to every person in the
"Update Available" window, so old notes must never be reused by accident.
"""
import hashlib
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
INSTALLER = os.path.join(HERE, "Output", "AuraReader-Setup.exe")
MAIN_EXE = os.path.join(HERE, "dist", "main", "main.exe")
REPO = "IndranilKesh/AuraReader"
MIN_INSTALLER_BYTES = 20 * 1024 * 1024      # a real installer is far bigger; a tiny file is a broken build


def release_tag(version: str) -> str:
    return f"v{version}"


def installer_url(version: str) -> str:
    # The link names this exact release, so the checksum below always belongs
    # to the file the link points at, even after newer releases exist.
    return f"https://github.com/{REPO}/releases/download/{release_tag(version)}/AuraReader-Setup.exe"


def build_info(version: str, sha256: str, notes: str) -> dict:
    url = installer_url(version)
    return {
        "latest_version": version,       # read by EVERY version of AuraReader
        "download_url": url,             # read by every version; older copies simply open this link
        "installer_url": url,            # read by 1.0.2 and newer (automatic update)
        "installer_sha256": sha256,
        "release_notes": notes,          # read by every version
    }


def read_versions() -> dict:
    found = {}
    text = open(os.path.join(HERE, "gui.py"), encoding="utf-8").read()
    found["gui.py APP_VERSION"] = re.search(r'^APP_VERSION\s*=\s*"([^"]+)"', text, re.M).group(1)
    iss = open(os.path.join(HERE, "AuraReader.iss"), encoding="utf-8").read()
    found["AuraReader.iss MyAppVersion"] = re.search(r'#define MyAppVersion "([^"]+)"', iss).group(1)
    vi = open(os.path.join(HERE, "version_info.txt"), encoding="utf-8").read()
    tuples = re.findall(r"(?:filevers|prodvers)=\((\d+), (\d+), (\d+), (\d+)\)", vi)
    for i, t in enumerate(tuples):
        found[f"version_info.txt tuple {i + 1}"] = ".".join(t[:3]) if t[3] == "0" else ".".join(t)
    for key in ("FileVersion", "ProductVersion"):
        m = re.search(rf"StringStruct\(u'{key}', u'([^']+)'\)", vi)
        if m:
            v = m.group(1)
            found[f"version_info.txt {key}"] = v[:-2] if v.endswith(".0") and v.count(".") == 3 else v
    return found


def check_versions_agree() -> str:
    found = read_versions()
    version = found["gui.py APP_VERSION"]
    bad = {k: v for k, v in found.items() if v != version}
    if bad:
        lines = "\n".join(f"    {k}: {v}" for k, v in bad.items())
        sys.exit(f"STOP: these do not say {version} (gui.py APP_VERSION):\n{lines}\n"
                 "Make them the same, rebuild, and run this again.")
    return version


def check_integrity_manifest() -> None:
    sys.path.insert(0, HERE)
    import integrity
    problems = []
    for name, expected in integrity.MANIFEST.items():
        path = os.path.join(HERE, name)
        if not os.path.isfile(path):
            continue                    # a clip that is not in this folder is checked at build time
        if integrity._sha256_of(path) != expected:
            problems.append(name)
    if problems:
        sys.exit("STOP: integrity.py does not match " + ", ".join(problems) +
                 ". Run  python generate_integrity_manifest.py  then rebuild (PyInstaller and the installer).")


def sha256_of(path: str) -> str:
    sha = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            sha.update(chunk)
    return sha.hexdigest()


def main():
    notes = sys.argv[1].strip() if len(sys.argv) > 1 else ""
    if not notes:
        sys.exit('STOP: give the release notes in quotes, for example:\n'
                 '    python update_version_json.py "Beep Mode, bookmarks and a safer updater."')
    version = check_versions_agree()
    check_integrity_manifest()
    if not os.path.isfile(INSTALLER):
        sys.exit(f"STOP: {INSTALLER} was not found. Build the installer first.")
    if os.path.getsize(INSTALLER) < MIN_INSTALLER_BYTES:
        sys.exit(f"STOP: {INSTALLER} is only {os.path.getsize(INSTALLER)} bytes - the installer build failed. Build it again.")
    if os.path.isfile(MAIN_EXE) and os.path.getmtime(INSTALLER) < os.path.getmtime(MAIN_EXE):
        sys.exit("STOP: Output\\AuraReader-Setup.exe is OLDER than dist\\main\\main.exe. "
                 "The installer does not contain your latest build. Run the Inno Setup step again.")

    digest = sha256_of(INSTALLER)
    path = os.path.join(HERE, "version.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(build_info(version, digest, notes), f, indent=2, ensure_ascii=False)
        f.write("\n")
    print(f"version.json written: version {version}")
    print(f"  installer link : {installer_url(version)}")
    print(f"  installer sha256: {digest}")
    print(f"  release tag     : {release_tag(version)}  (the GitHub release must have exactly this tag)")


if __name__ == "__main__":
    main()
