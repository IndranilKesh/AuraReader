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
      "latest_version": "1.0.1",
      "download_url": "https://github.com/IndranilKesh/AuraReader/releases/latest/download/AuraReader-Setup.exe",
      "installer_url": "https://github.com/IndranilKesh/AuraReader/releases/latest/download/AuraReader-Setup.exe",
      "installer_sha256": "<64 hex characters: the SHA-256 of that installer>",
      "release_notes": "What's new in this release."
    }

When the person answers Yes, the installer is downloaded (with a progress
window), checked against installer_sha256, started silently, and AuraReader
closes and is started again by the installer. If installer_url or
installer_sha256 is missing, or the check fails for any reason, nothing is
run: the person is offered the download link in the browser instead.

To publish an update (order matters - see RELEASE_COMMANDS.html): push the
code, create the GitHub Release with AuraReader-Setup.exe attached, THEN run
update_version_json.py (it fills in the version, the link and the SHA-256) and
push version.json, and finally run verify_release.py. version.json is the last
thing published, so nobody is ever offered an update whose installer is not
online yet. installer_url names the exact release (releases/download/vX.Y.Z/),
so the SHA-256 always belongs to the file the link points at.

Keep latest_version, download_url and release_notes in version.json forever:
copies of AuraReader older than 1.0.2 only read those three.
"""

import ctypes
import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from urllib.parse import urlparse

import wx

import beep_player
import config_manager

VERSION_URL = "https://raw.githubusercontent.com/IndranilKesh/AuraReader/main/version.json"
# Tried in this order. Some networks (schools, offices, security software)
# block raw.githubusercontent.com but allow github.com, which redirects the
# same file to the same place.
VERSION_URLS = (
    VERSION_URL,
    "https://github.com/IndranilKesh/AuraReader/raw/main/version.json",
)
_REQUEST_TIMEOUT_SECONDS = 12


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
    last_error = None
    for base in VERSION_URLS:
        try:
            request = urllib.request.Request(
                f"{base}?t={int(time.time())}",
                headers={"Cache-Control": "no-cache", "User-Agent": "AuraReader-UpdateCheck"},
            )
            with urllib.request.urlopen(request, timeout=_REQUEST_TIMEOUT_SECONDS) as resp:
                raw = resp.read().decode("utf-8-sig")      # utf-8-sig: a file saved with a BOM still reads
            data = json.loads(raw)
            if isinstance(data, dict) and data.get("latest_version"):
                return data
            last_error = ValueError("version.json has no latest_version")
        except Exception as ex:
            last_error = ex
    raise last_error if last_error else RuntimeError("version.json could not be read")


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


# The installer may only come from GitHub (github.com redirects release
# downloads to githubusercontent.com). Anything else is refused.
_TRUSTED_HOSTS = ("github.com", "githubusercontent.com")


def _is_trusted_https(url: str) -> bool:
    try:
        parts = urlparse(url)
        host = (parts.hostname or "").lower()
    except Exception:
        return False
    return parts.scheme == "https" and any(
        host == h or host.endswith("." + h) for h in _TRUSTED_HOSTS
    )


class _Cancelled(Exception):
    pass


def _can_auto_install(info: dict) -> bool:
    """Automatic install needs: the installed (built) program, a trusted
    https link to the installer, and the installer's SHA-256 to check it by."""
    if not getattr(sys, "frozen", False) or sys.platform != "win32":
        return False
    sha = (info.get("installer_sha256") or "").strip().lower()
    return (
        _is_trusted_https((info.get("installer_url") or "").strip())
        and re.fullmatch(r"[0-9a-f]{64}", sha) is not None
    )


def _download_installer(url: str, dest: str, on_progress, cancel_event, attempts: int = 3) -> str:
    """Blocking download (run from a worker thread). Returns the SHA-256 of
    what was saved. Raises _Cancelled if cancel_event is set. A dropped
    connection is retried (twice more, from the start); a missing file
    (HTTP 404/403) is not, because trying again cannot help."""
    last = None
    for attempt in range(1, attempts + 1):
        try:
            return _download_once(url, dest, on_progress, cancel_event)
        except _Cancelled:
            raise
        except urllib.error.HTTPError as ex:
            if ex.code in (400, 401, 403, 404, 410):
                raise
            last = ex
        except Exception as ex:
            last = ex
        if attempt < attempts:
            if cancel_event.wait(2.0 * attempt):
                raise _Cancelled()
    raise last


def _download_once(url: str, dest: str, on_progress, cancel_event) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": "AuraReader-Updater"})
    part = dest + ".part"
    sha = hashlib.sha256()
    with urllib.request.urlopen(request, timeout=30) as resp:
        if not _is_trusted_https(resp.geturl()):
            raise RuntimeError("The download was redirected to an address that is not trusted.")
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        with open(part, "wb") as out:
            while True:
                if cancel_event.is_set():
                    raise _Cancelled()
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                sha.update(chunk)
                done += len(chunk)
                on_progress(done, total)
    if os.path.exists(dest):
        os.remove(dest)
    os.replace(part, dest)
    return sha.hexdigest()


def _release_update_hold(parent):
    """The update did not go ahead: closing the program asks about unsaved work again."""
    try:
        parent.cancel_update_close()
    except Exception:
        pass


def _offer_browser_download(parent, download_url: str, reason: str):
    """Fallback: show why the automatic update did not happen and open the
    download link in the browser, so the person can still update."""
    _release_update_hold(parent)
    if download_url.lower().startswith(("https://", "http://")):
        answer = wx.MessageBox(
            f"{reason}\n\nWould you like to open the download link in your browser instead?",
            "Update Could Not Be Installed Automatically",
            wx.YES_NO | wx.ICON_WARNING, parent,
        )
        if answer == wx.YES:
            try:
                webbrowser.open(download_url)
            except Exception:
                pass
    else:
        wx.MessageBox(reason, "Update Could Not Be Installed", wx.OK | wx.ICON_WARNING, parent)


def _beep_wanted() -> bool:
    try:
        return config_manager.get_display_mode() == "beep"
    except Exception:
        return False


def _start_auto_update(parent, info: dict):
    """Yes was pressed: download the installer with a progress window, check
    it, run it silently, and let it restart AuraReader."""
    version = str(info.get("latest_version", "")).strip()
    url = info["installer_url"].strip()
    expected = info["installer_sha256"].strip().lower()
    fallback_url = (info.get("download_url") or url).strip()

    folder = os.path.join(tempfile.gettempdir(), "AuraReader-update")
    os.makedirs(folder, exist_ok=True)
    safe_version = re.sub(r"[^0-9A-Za-z.\-]", "_", version) or "new"
    dest = os.path.join(folder, f"AuraReader-Setup-{safe_version}.exe")

    cancel_event = threading.Event()
    dialog = wx.ProgressDialog(
        "Downloading AuraReader Update",
        f"Downloading AuraReader version {version}. Please wait.",
        maximum=100, parent=parent,
        style=wx.PD_APP_MODAL | wx.PD_CAN_ABORT | wx.PD_ELAPSED_TIME | wx.PD_AUTO_HIDE,
    )
    state = {"bucket": -1, "closed": False}
    # Beep Mode (the default progress report): a soft beep every couple of
    # seconds while the update downloads, the same sound as while a document
    # is being processed. Voice Mode / Text Mode people keep spoken updates only.
    beeping = _beep_wanted()
    if beeping:
        beep_player.start()

    def on_progress_ui(done, total):
        if state["closed"]:
            return
        if total > 0:
            percent = min(100, int(done * 100 / total))
            keep_going, _skip = dialog.Update(
                percent, f"Downloading AuraReader version {version}: {percent} percent.")
            bucket = percent // 25            # tell NVDA at 0, 25, 50, 75 and 100 percent
            if bucket != state["bucket"] and percent < 100:
                state["bucket"] = bucket
                try:
                    parent.announce(f"Downloading update, {percent} percent.", background=True)
                except Exception:
                    pass
        else:
            keep_going, _skip = dialog.Pulse("Downloading AuraReader update.")
        if not keep_going:
            cancel_event.set()

    def on_done_ui(error, digest, cancelled):
        state["closed"] = True
        if beeping:
            beep_player.stop()
        try:
            dialog.Destroy()
        except Exception:
            pass
        if cancelled:
            _release_update_hold(parent)
            try:
                parent.announce("Update download cancelled.")
            except Exception:
                pass
            return
        if error is not None:
            _offer_browser_download(
                parent, fallback_url,
                f"The update could not be downloaded.\n\n({error})")
            return
        if digest != expected:
            try:
                os.remove(dest)
            except Exception:
                pass
            _offer_browser_download(
                parent, fallback_url,
                "The downloaded file did not match the expected checksum, so it was "
                "deleted and NOT installed, for your safety.")
            return
        try:
            with open(dest, "rb") as f:
                if f.read(2) != b"MZ":
                    raise ValueError("not a Windows program")
        except Exception:
            _offer_browser_download(
                parent, fallback_url, "The downloaded file is not a valid installer.")
            return
        _run_installer_and_exit(parent, dest, fallback_url)

    def worker():
        try:
            digest = _download_installer(
                url, dest,
                lambda done, total: wx.CallAfter(on_progress_ui, done, total),
                cancel_event)
            wx.CallAfter(on_done_ui, None, digest, False)
        except _Cancelled:
            try:
                os.remove(dest + ".part")
            except Exception:
                pass
            wx.CallAfter(on_done_ui, None, None, True)
        except Exception as ex:
            wx.CallAfter(on_done_ui, ex, None, False)

    threading.Thread(target=worker, daemon=True).start()


def _end_program_now():
    os._exit(0)


def _run_installer_and_exit(parent, installer_path: str, fallback_url: str):
    """Starts the checked installer silently (Windows shows its normal
    administrator permission prompt, because the program is installed in
    Program Files) and closes AuraReader so the files can be replaced. The
    installer starts the new version again when it has finished."""
    # /LOG writes what the installer did to a file next to it, so a failed
    # update can be diagnosed afterwards (%TEMP%\AuraReader-update\setup.log).
    log_path = os.path.join(os.path.dirname(installer_path), "setup.log")
    params = (f'/SILENT /SUPPRESSMSGBOXES /NORESTART /CLOSEAPPLICATIONS /RELAUNCH=1 /LOG="{log_path}"')
    try:
        result = ctypes.windll.shell32.ShellExecuteW(
            None, "open", installer_path, params, os.path.dirname(installer_path), 1)
    except Exception:
        result = 0
    if result <= 32:
        _release_update_hold(parent)
        wx.MessageBox(
            "The update was downloaded but the installer did not start. If you cancelled "
            "the Windows permission prompt, you can try again from Menu, Help, Check for "
            "Updates.",
            "Update Not Started", wx.OK | wx.ICON_WARNING, parent)
        return
    try:
        parent.announce("Installing the update. AuraReader will close and start again.")
    except Exception:
        pass
    # Close quickly: the installer cannot replace the program's files until
    # AuraReader has gone. prepare_for_update() already dealt with unsaved
    # work, so closing does not ask anything. If something still keeps the
    # program open, it is ended after a few seconds so the installer is never
    # left waiting.
    wx.CallLater(600, parent.Close)
    wx.CallLater(12000, _end_program_now)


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
    auto = _can_auto_install(info)

    message = f"AuraReader version {latest_version} is available."
    if release_notes:
        message += f"\n\nWhat's new:\n{release_notes}"
    if auto:
        message += ("\n\nWould you like to download and install it now? AuraReader will "
                    "close, update itself and start again. You will be asked about any unsaved work first.")
    else:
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
    if result != wx.YES:
        return
    if auto:
        # Unsaved work (a document, bookmarks) is dealt with NOW, before the
        # download, so that nothing can stop the program from closing when the
        # installer needs it to - an unanswered "Save?" question at that point
        # left the installer waiting for a program that never closed.
        try:
            ready = parent.prepare_for_update()
        except AttributeError:
            ready = True
        if not ready:
            try:
                parent.announce("Update cancelled. Your document was not closed.")
            except Exception:
                pass
            return
        try:
            _start_auto_update(parent, info)
        except Exception as ex:
            _offer_browser_download(
                parent, download_url, f"The update could not be started.\n\n({ex})")
        return
    # Only ever open a web link, whatever version.json contains.
    if download_url.lower().startswith(("https://", "http://")):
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
