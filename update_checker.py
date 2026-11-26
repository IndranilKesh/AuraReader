"""
update_checker.py
-------------------
Checks GitHub for a newer AuraReader release than the one currently
running, and - if one exists - shows an accessible dialog with the
new version number and a Download button that opens the release page
in the user's default browser (see gui.py's on_check_for_updates and
the "Automatically Check for Updates on Startup" checkable menu item,
backed by config_manager.get_auto_check_updates/set_auto_check_updates).

Reads a small public version.json file straight from the AuraReader
GitHub repo's main branch - no login, no API key, no rate-limited
GitHub REST API call, just a plain public raw-file URL:

    https://raw.githubusercontent.com/IndranilKesh/AuraReader/main/version.json

That file's expected shape:

    {
      "latest_version": "1.0.0.0",
      "download_url": "https://github.com/IndranilKesh/AuraReader/releases/latest",
      "release_notes": "What's new in this release."
    }

To publish an update: build the new installer, draft a new GitHub
Release with it attached, then update latest_version (and
release_notes) in version.json on the main branch. That's the ONLY
thing that needs to change on GitHub for existing installs to notice -
nothing about this module itself changes release to release.
"""

import json
import re
import threading
import time
import urllib.request
import webbrowser

import wx

VERSION_URL = "https://raw.githubusercontent.com/IndranilKesh/AuraReader/main/version.json"
_REQUEST_TIMEOUT_SECONDS = 8


def _parse_version(text: str) -> tuple:
    """Turns "1.10.2" into (1, 10, 2) for a real numeric comparison -
    plain string comparison would wrongly decide "1.9" > "1.10". Any
    piece that isn't a plain number is ignored; a completely
    unparseable string comes back as (0,)."""
    if not text:
        return (0,)
    parts = re.findall(r"\d+", str(text))
    if not parts:
        return (0,)
    numbers = [int(p) for p in parts]
    # "1.1" and "1.1.0.0" are the same version. Without dropping trailing
    # zeros, Python decides (1, 1, 0, 0) > (1, 1) and would tell a user who
    # is already up to date that an update exists.
    while len(numbers) > 1 and numbers[-1] == 0:
        numbers.pop()
    return tuple(numbers)


def _fetch_version_info() -> dict:
    """Blocking network call - only ever run from the background thread
    check_for_updates() starts, never directly on the GUI thread."""
    # raw.githubusercontent.com caches files for several minutes. A throwaway
    # query value plus no-cache headers makes a freshly published
    # version.json visible to users right away instead of after the cache
    # expires.
    request = urllib.request.Request(
        f"{VERSION_URL}?t={int(time.time())}",
        headers={"Cache-Control": "no-cache", "User-Agent": "AuraReader-UpdateCheck"},
    )
    with urllib.request.urlopen(request, timeout=_REQUEST_TIMEOUT_SECONDS) as resp:
        raw = resp.read().decode("utf-8")
    return json.loads(raw)


def check_for_updates(parent, current_version: str, silent: bool = True) -> None:
    """Kicks off a background version check and shows the result once
    it's back - the network call itself never touches the GUI thread,
    so this is safe to call right at startup without freezing the
    window while the request is in flight.

    current_version should be the same APP_VERSION string gui.py
    already tracks by hand (see that module's own comment on why
    there's no single shared source of truth for it across gui.py,
    AuraReader.iss, and version_info.txt).

    silent=True (the automatic startup check - see
    config_manager.get_auto_check_updates): stays completely quiet if
    already up to date, or if the check itself fails for any reason
    (no internet, GitHub unreachable, malformed version.json) - a
    background check silently finding nothing new is not something
    that needs to interrupt startup with a dialog, especially not for
    something as unremarkable as "no internet connection right now".

    silent=False (the manual "Check for Updates..." menu item): always
    shows a result - either the update dialog, an explicit "you're up
    to date" dialog, or a plain-language error dialog - since the user
    explicitly asked to know."""

    def worker():
        try:
            info = _fetch_version_info()
        except Exception as ex:
            if not silent:
                wx.CallAfter(_show_check_failed_dialog, parent, ex)
            return

        latest_version = (info or {}).get("latest_version", "")
        if _parse_version(latest_version) > _parse_version(current_version):
            wx.CallAfter(_show_update_available_dialog, parent, info)
        elif not silent:
            wx.CallAfter(_show_up_to_date_dialog, parent)

    threading.Thread(target=worker, daemon=True).start()


def _show_update_available_dialog(parent, info: dict):
    # A plain wx.MessageBox is used deliberately: it's a native Win32
    # dialog, so screen readers get full support (focus moves to it
    # automatically, the title and message are announced, Tab/Enter/
    # Esc all just work) with no extra accessibility wiring needed -
    # exactly the same reasoning the rest of this app's own dialogs
    # (see gui.py) already follow throughout.
    latest_version = info.get("latest_version", "?")
    download_url = (info.get("download_url") or "").strip()
    release_notes = (info.get("release_notes") or "").strip()

    message = f"AuraReader version {latest_version} is available."
    if release_notes:
        message += f"\n\nWhat's new:\n{release_notes}"
    message += "\n\nWould you like to open the download page now?"

    # The reading pane (an embedded browser) usually holds keyboard focus, and
    # a dialog opened while it does can go unannounced by NVDA. gui.py's own
    # dialogs bring the window to the real foreground first; do the same.
    try:
        parent._force_real_foreground()
    except Exception:
        pass

    result = wx.MessageBox(
        message, "Update Available for AuraReader",
        wx.YES_NO | wx.ICON_INFORMATION, parent,
    )
    # Only ever open a web link, whatever version.json contains.
    if result == wx.YES and download_url.lower().startswith(("https://", "http://")):
        try:
            webbrowser.open(download_url)
        except Exception:
            wx.MessageBox(
                f"Could not open the download page automatically. Please visit:\n\n{download_url}",
                "Couldn't Open Browser", wx.OK | wx.ICON_WARNING, parent,
            )


def _show_up_to_date_dialog(parent):
    wx.MessageBox(
        "You're running the latest version of AuraReader.",
        "No Updates Available", wx.OK | wx.ICON_INFORMATION, parent,
    )


def _show_check_failed_dialog(parent, ex: Exception):
    wx.MessageBox(
        "Could not check for updates. Please check your internet connection and try again "
        f"later.\n\n({ex})",
        "Update Check Failed", wx.OK | wx.ICON_WARNING, parent,
    )
